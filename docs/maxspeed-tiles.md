# Speed-limit tiles

Fuelwise can show and use posted speed limits (navigator speed sign, towing speeds on hills,
"time over the limit" in the drive log). It reads them from static JSON tiles built from
OpenStreetMap's `maxspeed` tags. Querying a live OSM API for every route is far too slow, so the
tiles are built ahead of time and served by any web server.

## Build

Needs `osmium-tool`, `curl` and Python 3.

```bash
cd tools/maxspeed
MAXSPEED_PBF_URL=https://download.geofabrik.de/australia-oceania/australia/australia-latest.osm.pbf \
MAXSPEED_DIR=/srv/maxspeed ./maxspeed-build.sh
```

It downloads the extract only when it has changed, keeps the road ways, and writes
`/srv/maxspeed/12/{x}/{y}.json` (plus `.json.gz`) and `meta.json`. Australia: 1.3 M roads,
~63,000 tiles, ~800 MB including the gzip copies, about two minutes. Run it monthly.

## Serve

Any static server works. nginx:

```nginx
location /maxspeed/ {
    root /srv;                     # serves /srv/maxspeed/...
    gzip_static on;
    default_type application/json;
    add_header Access-Control-Allow-Origin *;
    try_files $uri =404;           # 404 = no roads in that tile
}
```

Then set `FUELWISE_MAXSPEED_URL=https://your-host/maxspeed/{z}/{x}/{y}.json`.

## Format

```json
{"ways": [[osm_id, "highway", "maxspeed tag or null", {"fwd": 80, "bwd": 60, "cond": "40 @ (Mo-Fr 08:00-09:30,14:30-16:00)", "name": "…", "ref": "…", "oneway": "yes"}, [[lat, lon], …]], …]}
```

Data © OpenStreetMap contributors, ODbL 1.0.
