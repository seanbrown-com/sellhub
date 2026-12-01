#!/bin/sh
set -eu
umask 077
# Git may replace this script while the upgrade is running.
if [ "${SELLHUB_UPGRADE_SNAPSHOT:-}" != 1 ]; then
    export SELLHUB_UPGRADE_SNAPSHOT=1
    exec /bin/sh -c "$(cat -- "$0")" "$0" "$@"
fi
. "$(dirname -- "$0")/common.sh"

usage() {
    printf '%s\n' "Usage: $0 [--no-fetch] GIT_REF [BACKUP_DIRECTORY]"
}
case ${1:-} in
    -h|--help) usage; exit 0 ;;
esac
fetch=1
if [ "${1:-}" = "--no-fetch" ]; then
    fetch=0
    shift
fi
if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then usage >&2; exit 2; fi
reference=$1
backup_dir=${2:-backups}

check_compose
test -f "$SELLHUB_ENV_FILE" || fail "Run the installer before upgrading."
take_maintenance_lock
services=
previous=
switched=0
migration_started=0
backup=
finish_upgrade() {
    result=$?
    trap - EXIT
    if [ "$result" -ne 0 ]; then
        if [ "$migration_started" -eq 1 ]; then
            compose stop web worker beat || true
            printf 'Upgrade failed after deployment started. Check migration and application logs. Backup: %s\n' "$backup" >&2
        else
            if [ "$switched" -eq 1 ] && ! git switch --detach "$previous"; then
                printf 'Could not restore source revision %s. See docs/DEPLOYMENT.md.\n' "$previous" >&2
            elif [ -n "$services" ] && ! compose start $services; then
                printf '%s\n' "Could not restart the previous containers. See Docker Compose logs." >&2
            fi
        fi
    fi
    release_maintenance_lock
    exit "$result"
}
trap finish_upgrade EXIT
trap 'exit 1' HUP INT TERM

test -z "$(git status --porcelain)" || fail "The checkout has local changes. Commit or set them aside before upgrading."
previous=$(git rev-parse HEAD)
if [ "$fetch" -eq 1 ]; then
    git fetch --tags origin
    case "$reference" in
        refs/*|origin/*) ;;
        *)
            tracking_ref="refs/remotes/origin/$reference"
            if git show-ref --verify --quiet "$tracking_ref"; then
                # Preserve explicit revisions and prefer origin for local or remote-only branch names.
                symbolic_ref=$(git rev-parse --symbolic-full-name --verify --end-of-options "$reference" 2>/dev/null) ||
                    symbolic_ref="refs/heads/$reference"
                if [ "$symbolic_ref" = "refs/heads/$reference" ]; then
                    reference=$tracking_ref
                fi
            fi
            ;;
    esac
fi
target=$(git rev-parse --verify --end-of-options "$reference^{commit}") || fail "Cannot resolve the requested Git ref."
if [ "$previous" = "$target" ]; then
    printf 'Checkout is already at source revision %s. Use docker compose ps to check service status.\n' "$target"
    exit 0
fi
git merge-base --is-ancestor "$previous" "$target" ||
    fail "The requested release $reference ($target) must descend from the installed revision ($previous)."

compose config --quiet
services=$(running_app_services)
if [ -n "$services" ]; then
    compose stop $services
fi
backup=$(backup_quiesced "$backup_dir")
printf 'Verified pre-upgrade backup: %s\n' "$backup"

git switch --detach "$target"
switched=1
compose config --quiet
compose build
compose rm --force migrate
migration_started=1
compose up -d --no-build --wait --wait-timeout 180
verify_https
printf 'Upgraded %s to %s.\n' "$previous" "$target"
