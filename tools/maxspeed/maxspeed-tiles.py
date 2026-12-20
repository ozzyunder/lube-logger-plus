#!/usr/bin/env python3
# scripts/maxspeed-tiles.py
# Split OSM road ways (GeoJSON sequence from `osmium export`) into static JSON tiles of posted
# speed limits, served by nginx at /maxspeed/{z}/{x}/{y}.json. Stdlib only, low memory:
# pass 1 writes "tile<TAB>way" lines, `sort` groups them, pass 2 writes one file per tile.
# __version__: 01.00.00
#
#   python3 maxspeed-tiles.py roads.geojsonseq OUTDIR [--zoom 12]
#
# Tile format (compact; coordinates are [lat, lon] with 5 decimals, about 1 m):
#   {"z":12,"x":3762,"y":2385,"ways":[[id, "highway", "maxspeed"|null, {"fwd":..,"bwd":..,"cond":..,"name":..}, [[lat,lon],...]], ...]}
# maxspeed is the raw OSM value ("60", "AU:urban", "40 mph", ...); consumers interpret it.
# Data © OpenStreetMap contributors, ODbL 1.0.
import argparse
import gzip
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile

KEEP = ("maxspeed:forward", "maxspeed:backward", "maxspeed:conditional", "name", "oneway", "ref")


def tile_x(lon, z):
    return int((lon + 180.0) / 360.0 * (1 << z))


def tile_y(lat, z):
    lat = max(-85.0511, min(85.0511, lat))
    r = math.radians(lat)
    return int((1.0 - math.asinh(math.tan(r)) / math.pi) / 2.0 * (1 << z))


def simplify(pts, tol_m=3.0):
    """Ramer-Douglas-Peucker on [lat, lon] in a local metric frame."""
    if len(pts) < 3:
        return pts
    lat0 = math.radians(pts[0][0])
    kx, ky = 111320.0 * math.cos(lat0), 110540.0
    xy = [(p[1] * kx, p[0] * ky) for p in pts]
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        ax, ay = xy[a]
        bx, by = xy[b]
        dx, dy = bx - ax, by - ay
        L = math.hypot(dx, dy) or 1e-9
        best, bi = 0.0, -1
        for i in range(a + 1, b):
            px, py = xy[i]
            d = abs(dy * (px - ax) - dx * (py - ay)) / L
            if d > best:
                best, bi = d, i
        if best > tol_m and bi > 0:
            keep[bi] = True
            stack.append((a, bi))
            stack.append((bi, b))
    return [p for p, k in zip(pts, keep) if k]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("--zoom", type=int, default=12)
    a = ap.parse_args()
    z = a.zoom
    work = tempfile.mkdtemp(prefix="maxspeed-", dir=os.path.dirname(os.path.abspath(a.out)) or ".")
    pairs = os.path.join(work, "pairs.tsv")
    n = 0
    with open(a.src, "r", encoding="utf-8") as src, open(pairs, "w", encoding="utf-8") as out:
        for line in src:
            line = line.strip().lstrip("\x1e")
            if not line:
                continue
            f = json.loads(line)
            g = f.get("geometry") or {}
            if g.get("type") != "LineString":
                continue
            p = f.get("properties") or {}
            pts = simplify([[round(c[1], 5), round(c[0], 5)] for c in g["coordinates"]])
            extra = {k.replace("maxspeed:", "").replace("forward", "fwd").replace("backward", "bwd").replace("conditional", "cond"): p[k]
                     for k in KEEP if p.get(k)}
            wid = f.get("id") or p.get("@id")
            rec = json.dumps([wid, p.get("highway"), p.get("maxspeed"), extra, pts], separators=(",", ":"), ensure_ascii=False)
            xs = [tile_x(c[1], z) for c in pts]
            ys = [tile_y(c[0], z) for c in pts]
            for x in range(min(xs), max(xs) + 1):
                for y in range(min(ys), max(ys) + 1):
                    out.write(f"{x}/{y}\t{rec}\n")
            n += 1
    srt = os.path.join(work, "sorted.tsv")
    env = dict(os.environ, LC_ALL="C")
    subprocess.run(["sort", "-t", "\t", "-k1,1", "-S", "25%", "-T", work, "-o", srt, pairs], check=True, env=env)
    os.remove(pairs)
    stage = os.path.join(work, "tiles")
    tiles, cur, buf = 0, None, []

    def flush():
        nonlocal tiles
        if cur is None:
            return
        x, y = cur.split("/")
        d = os.path.join(stage, str(z), x)
        os.makedirs(d, exist_ok=True)
        body = '{"z":%d,"x":%s,"y":%s,"ways":[%s]}' % (z, x, y, ",".join(buf))
        with open(os.path.join(d, y + ".json"), "w", encoding="utf-8") as fh:
            fh.write(body)
        with gzip.open(os.path.join(d, y + ".json.gz"), "wt", encoding="utf-8", compresslevel=6) as fh:
            fh.write(body)
        tiles += 1

    with open(srt, "r", encoding="utf-8") as fh:
        for line in fh:
            key, rec = line.rstrip("\n").split("\t", 1)
            if key != cur:
                flush()
                cur, buf = key, []
            buf.append(rec)
    flush()
    os.remove(srt)
    with open(os.path.join(stage, "meta.json"), "w") as fh:
        json.dump({"zoom": z, "ways": n, "tiles": tiles, "source": os.path.basename(a.src),
                   "built": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "attribution": "© OpenStreetMap contributors", "licence": "ODbL 1.0"}, fh)
    # swap in atomically-ish: old tiles stay served until the rename
    old = a.out.rstrip("/") + ".old"
    if os.path.exists(old):
        shutil.rmtree(old)
    if os.path.exists(a.out):
        os.rename(a.out, old)
    os.rename(stage, a.out)
    shutil.rmtree(old, ignore_errors=True)
    shutil.rmtree(work, ignore_errors=True)
    print(f"maxspeed: {n} ways in {tiles} z{z} tiles -> {a.out}")


if __name__ == "__main__":
    sys.exit(main())
