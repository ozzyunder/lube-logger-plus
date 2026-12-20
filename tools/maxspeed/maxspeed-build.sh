#!/usr/bin/env bash
# tools/maxspeed/maxspeed-build.sh
# Build the /maxspeed/ layer: download the Geofabrik extract (only when it changed), keep the road
# ways, export them and split into static z12 JSON tiles of posted speed limits.
# Run it monthly (cron/systemd timer). About 2 min for Australia plus the ~1 GB download.
# Serve OUT with any static web server (gzip_static if you can) and set FUELWISE_MAXSPEED_URL.
# __version__: 01.00.00
set -euo pipefail
IFS=$'\n\t'

REGION_URL="${MAXSPEED_PBF_URL:-https://download.geofabrik.de/australia-oceania/australia/australia-latest.osm.pbf}"
WORK="$(realpath -m "${MAXSPEED_WORK:-./osm}")"
OUT="$(realpath -m "${MAXSPEED_DIR:-./maxspeed}")"
ZOOM="${MAXSPEED_ZOOM:-12}"
HERE="$(cd "$(dirname "$0")" && pwd)"
UA="fuelwise-maxspeed/1.0 (+https://github.com/ozzyunder/lube-logger-plus)"
ROADS="w/highway=motorway,motorway_link,trunk,trunk_link,primary,primary_link,secondary,secondary_link,tertiary,tertiary_link,unclassified,residential,living_street,road"

mkdir -p "$WORK" "$(dirname "$OUT")"
cd "$WORK"
pbf="$(basename "$REGION_URL")"
echo ">> download $REGION_URL (if newer)"
args=(-fsSL -A "$UA" -o "$pbf.part" "$REGION_URL")
[[ -f "$pbf" ]] && args=(-z "$pbf" "${args[@]}")
curl "${args[@]}"
if [[ -s "$pbf.part" ]]; then mv "$pbf.part" "$pbf"; else rm -f "$pbf.part"; echo "   unchanged"; [[ -d "$OUT" && "${1:-}" != "--force" ]] && exit 0; fi

echo ">> filter roads"
osmium tags-filter --overwrite -o roads.osm.pbf "$pbf" "$ROADS"
echo ">> export"
osmium export --overwrite -f geojsonseq -o roads.geojsonseq --geometry-types=linestring \
  -a id -x print_record_separator=false roads.osm.pbf
echo ">> tiles"
python3 "$HERE/maxspeed-tiles.py" roads.geojsonseq "$OUT" --zoom "$ZOOM"
rm -f roads.geojsonseq roads.osm.pbf

