#!/bin/sh
set -eu
umask 077
. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/docker-packages.sh"

usage() {
    printf '%s\n' "Usage: $0 [--install-packages] [HOSTNAME [public|internal]]"
}
case ${1:-} in
    -h|--help) usage; exit 0 ;;
esac
install_packages=0
if [ "${1:-}" = --install-packages ]; then
    install_packages=1
    shift
fi
if [ "$#" -gt 2 ]; then usage >&2; exit 2; fi
if [ -d /etc/pve ] || command -v pveversion >/dev/null 2>&1; then
    fail "Run this installer inside the Sell Hub CT or VM."
fi

interactive=0
if [ -t 0 ]; then interactive=1; fi
ask() {
    printf '%s [%s] ' "$1" "$2" >&2
    IFS= read -r answer || fail "Installation input ended."
    printf '%s\n' "${answer:-$2}"
}

hostname=${1:-}
tls_mode=${2:-public}
http_port=${SELLHUB_HTTP_PORT:-80}
https_port=${SELLHUB_HTTPS_PORT:-443}
if [ ! -e "$SELLHUB_ENV_FILE" ] && [ "$interactive" -eq 1 ] && [ "$#" -eq 0 ]; then
    hostname=$(ask "Staging DNS hostname" "sellhub.home.arpa")
    printf '%s\n' "Use public for internet DNS and a publicly trusted certificate. Use internal for a private network." >&2
    tls_mode=$(ask "TLS mode (public/internal)" "internal")
    http_port=$(ask "HTTP port on this guest" "$http_port")
    https_port=$(ask "HTTPS port on this guest" "$https_port")
fi
if [ -e "$SELLHUB_ENV_FILE" ] && [ "$#" -gt 0 ]; then
    fail "Deployment settings already exist. Run the installer without arguments to reuse them."
fi
case "$tls_mode" in
    public) tls_directive= ;;
    internal) tls_directive='tls internal' ;;
    *) usage >&2; exit 2 ;;
esac

need_engine=0
if ! command -v docker >/dev/null 2>&1; then need_engine=1; fi
if [ "$need_engine" -eq 1 ] || ! command -v curl >/dev/null 2>&1 || ! command -v openssl >/dev/null 2>&1; then
    if [ "$install_packages" -eq 0 ] && [ "$interactive" -eq 1 ]; then
        answer=$(ask "Install the missing packages inside this Debian or Ubuntu guest (y/N)?" "N")
        case "$answer" in y|Y|yes|YES) install_packages=1 ;; esac
    fi
    [ "$install_packages" -eq 1 ] || fail "Install Docker Engine, the Compose plugin, curl and openssl, or use --install-packages on Debian or Ubuntu."
    install_guest_packages "$need_engine"
fi
check_compose
take_maintenance_lock
trap 'release_maintenance_lock' EXIT
trap 'exit 1' HUP INT TERM
if [ ! -e "$SELLHUB_ENV_FILE" ]; then
    case "$hostname" in
        *[!a-zA-Z0-9.-]*) fail "Use a DNS hostname such as staging.example.com." ;;
        *.*) ;;
        *) usage >&2; fail "Specify a DNS hostname for the initial install." ;;
    esac
    if ! printf '%s\n' "$hostname" | LC_ALL=C grep -Eq '^([a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$'; then
        fail "Use a DNS hostname such as staging.example.com."
    fi
    for port in "$http_port" "$https_port"; do
        case "$port" in
            ''|*[!0-9]*) fail "HTTP and HTTPS ports must be numeric." ;;
        esac
        [ "$port" -ge 1 ] && [ "$port" -le 65535 ] || fail "HTTP and HTTPS ports must be between 1 and 65535."
    done
    [ "$http_port" -ne "$https_port" ] || fail "HTTP and HTTPS must use different ports."
    origin="https://$hostname"
    if [ "$https_port" != 443 ]; then
        origin="$origin:$https_port"
    fi
    secret=$(openssl rand -hex 32)
    database_password=$(openssl rand -hex 32)
    encryption_key=$(openssl rand -base64 32)
    encryption_key=$(printf '%s' "$encryption_key" | tr '/+' '_-')
    (
        candidate=$(mktemp "$SELLHUB_ENV_FILE.XXXXXXXX")
        trap 'rm -f -- "$candidate"' EXIT
        cat > "$candidate" <<ENV
COMPOSE_PROJECT_NAME=sellhub-staging
COMPOSE_FILE=compose.yaml:deploy/compose.https.yaml
SELLHUB_HOSTNAME=$hostname
SELLHUB_HTTP_PORT=$http_port
SELLHUB_HTTPS_PORT=$https_port
SELLHUB_TLS_DIRECTIVE='$tls_directive'
DJANGO_PRODUCTION=1
DJANGO_SECRET_KEY=$secret
DJANGO_ALLOWED_HOSTS=$hostname,localhost,127.0.0.1
DJANGO_CSRF_TRUSTED_ORIGINS=$origin
PUBLIC_BASE_URL=$origin
WEB_BIND=127.0.0.1
WEB_PORT=8098
POSTGRES_DB=sellhub
POSTGRES_USER=sellhub
POSTGRES_PASSWORD=$database_password
MARKETPLACE_ENCRYPTION_KEYS=$encryption_key
EBAY_ENV=sandbox
REVERB_ENV=sandbox
ENV
        ln -- "$candidate" "$SELLHUB_ENV_FILE"
    )
    printf 'Created deployment settings in %s\n' "$SELLHUB_ENV_FILE"
elif [ "$#" -gt 0 ]; then
    fail "Deployment settings already exist. Run the installer without arguments to reuse them."
fi

services=$(compose config --services)
printf '%s\n' "$services" | grep -qx proxy || fail "The existing configuration must enable deploy/compose.https.yaml. See docs/DEPLOYMENT.md."
compose up -d --build --wait --wait-timeout 180 < /dev/null
verify_https
has_owner=$(compose exec -T web python manage.py shell --verbosity 0 -c '
from django.contrib.auth import get_user_model
print("yes" if any(user.has_usable_password() for user in get_user_model().objects.filter(is_active=True)) else "no")
' < /dev/null)
if [ "$has_owner" != yes ]; then
    if [ "$interactive" -eq 1 ]; then
        answer=$(ask "Create the Sell Hub owner account (Y/n)?" "Y")
        case "$answer" in
            y|Y|yes|YES) compose exec web python manage.py createsuperuser; exit 0 ;;
        esac
    fi
    printf '%s\n' "Create an owner account with: docker compose exec web python manage.py createsuperuser"
fi
