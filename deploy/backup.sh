#!/bin/sh
set -eu
umask 077
. "$(dirname -- "$0")/common.sh"

check_compose
take_maintenance_lock
services=
finish_backup() {
    result=$?
    trap - EXIT
    if [ -n "$services" ]; then
        # These words come from the fixed list in running_app_services.
        if ! compose start $services; then
            result=1
        fi
    fi
    release_maintenance_lock
    exit "$result"
}
trap finish_backup EXIT
trap 'exit 1' HUP INT TERM

services=$(running_app_services)
if [ -n "$services" ]; then
    compose stop $services
fi
backup_quiesced "${1:-backups}"
