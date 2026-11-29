#!/bin/sh
set -eu
umask 077

output=${1:-backups}
mkdir -p "$output"
lock="$output/.backup-lock"
mkdir "$lock"
stamp=$(date -u +%Y%m%dT%H%M%SZ)
snapshot=$(mktemp -d "$output/.backup.XXXXXXXX")
restart() {
    result=$?
    trap - EXIT
    if [ "${paused:-0}" = 1 ] && ! docker compose start worker web; then
        result=1
    fi
    rmdir "$lock"
    exit "$result"
}
trap 'restart' EXIT
trap 'exit 1' HUP INT TERM

# Quiesce the only writers so database rows and media files represent one point in time.
paused=1
docker compose stop web worker
docker compose exec -T db sh -c 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$snapshot/db.dump"
docker compose run --rm --no-deps -T web tar -C /srv/media -czf - . > "$snapshot/media.tgz"
docker compose exec -T db pg_restore --list < "$snapshot/db.dump" > /dev/null
tar -tzf "$snapshot/media.tgz" > /dev/null
(
    cd "$snapshot"
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum db.dump media.tgz > SHA256SUMS
    else
        shasum -a 256 db.dump media.tgz > SHA256SUMS
    fi
)
mv "$snapshot" "$output/$stamp"
