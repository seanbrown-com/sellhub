# Sourced by commands in deploy/. Keep Compose anchored to the same checkout and env file.
deploy_root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$deploy_root"
SELLHUB_ENV_FILE=${SELLHUB_ENV_FILE:-"$deploy_root/.env"}
export SELLHUB_ENV_FILE

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

compose() {
    docker compose --env-file "$SELLHUB_ENV_FILE" "$@"
}

check_compose() {
    command -v docker >/dev/null 2>&1 || fail "Install Docker Engine and the Compose plugin inside the guest first."
    docker compose version >/dev/null || fail "The Docker Compose plugin is required."
    docker info >/dev/null || fail "Start Docker in the guest and check that the current account can access the daemon."
}

take_maintenance_lock() {
    maintenance_lock="$deploy_root/.sellhub-maintenance-lock"
    mkdir "$maintenance_lock" || fail "Another Sell Hub install, upgrade or backup is running."
    printf '%s\n' "$$" > "$maintenance_lock/pid"
}

release_maintenance_lock() {
    rm -f -- "$maintenance_lock/pid"
    rmdir -- "$maintenance_lock"
}

running_app_services() {
    running=$(compose ps --status running --services) || return
    for service in web worker beat; do
        if printf '%s\n' "$running" | grep -qx "$service"; then
            printf '%s\n' "$service"
        fi
    done
}

backup_quiesced() (
    backup_dir=$1
    mkdir -p "$backup_dir"
    stamp=$(date -u +%Y%m%dT%H%M%SZ)
    # Keep the unique suffix when finalizing so separate runs in one second cannot collide.
    scratch=$(mktemp -d "$backup_dir/.backup.XXXXXXXX")
    trap 'if [ -n "$scratch" ]; then rm -rf -- "$scratch"; fi' EXIT
    trap 'exit 1' HUP INT TERM
    final="$backup_dir/$stamp-${scratch##*.}"
    compose exec -T db sh -c 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$scratch/db.dump"
    compose run --rm --no-deps -T web tar -C /srv/media -czf - . > "$scratch/media.tgz"
    compose exec -T db pg_restore --list < "$scratch/db.dump" > /dev/null
    tar -tzf "$scratch/media.tgz" > /dev/null
    git rev-parse HEAD > "$scratch/REVISION"
    (
        cd "$scratch"
        if command -v sha256sum >/dev/null 2>&1; then
            sha256sum db.dump media.tgz REVISION > SHA256SUMS
        else
            shasum -a 256 db.dump media.tgz REVISION > SHA256SUMS
        fi
    )
    mv -- "$scratch" "$final"
    scratch=
    printf '%s\n' "$final"
)

verify_https() (
    services=$(compose config --services)
    if ! printf '%s\n' "$services" | grep -qx proxy; then
        return 0
    fi
    hostname=$(compose exec -T proxy printenv SELLHUB_HOSTNAME < /dev/null)
    origin=$(compose exec -T proxy printenv SELLHUB_PUBLIC_URL < /dev/null)
    tls=$(compose exec -T proxy printenv SELLHUB_TLS_DIRECTIVE < /dev/null)
    binding=$(compose port proxy 443)
    port=${binding##*:}
    ca=$(mktemp)
    trap 'rm -f -- "$ca"' EXIT
    trap 'exit 1' HUP INT TERM
    for attempt in $(seq 1 30); do
        set -- --noproxy '*' --fail --silent --max-time 3 --resolve "$hostname:$port:127.0.0.1"
        if [ "$tls" = "tls internal" ]; then
            if ! compose exec -T proxy cat /data/caddy/pki/authorities/local/root.crt < /dev/null > "$ca" 2>/dev/null; then
                sleep 2
                continue
            fi
            set -- "$@" --cacert "$ca"
        fi
        if curl "$@" "$origin/healthz/" > /dev/null; then
            printf 'HTTPS verified at %s\n' "$origin"
            return 0
        fi
        sleep 2
    done
    fail "Could not verify HTTPS at $origin. Check Docker Compose proxy logs and the DNS or CA setup."
)
