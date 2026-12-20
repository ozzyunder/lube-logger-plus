#!/usr/bin/env bash
# lubelogger/backup.sh
# __version__:01.00.00
#
# Snapshot LubeLogger + Fuelwise data from the `lubelogger` container to this
# machine. Data is personal (vehicle records, trips, locations) so it is NOT
# committed to git — this writes a dated tarball outside the repo.
#   ./lubelogger/backup.sh [ssh-host] [dest-dir]
set -euo pipefail
IFS=$'\n\t'
HOST="${1:-lubelogger}"
DEST="${2:-$HOME/backups/lubelogger}"
STAMP="$(date +%Y%m%d-%H%M)"
mkdir -p "$DEST"
chmod 700 "$DEST"
# LiteDB and SQLite are copied while running; both tolerate a hot copy of a
# quiet DB, but stop the services for a guaranteed-consistent snapshot.
ssh "$HOST" "tar -czf - -C / opt/lubelogger/data var/lib/fuelwise" > "$DEST/vehicle-data-$STAMP.tgz"
chmod 600 "$DEST/vehicle-data-$STAMP.tgz"
ls -l "$DEST/vehicle-data-$STAMP.tgz"
