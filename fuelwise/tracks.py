"""Drives actually made: GPS tracks from phones (Home Assistant companion app) and the navigator,
split into drives at stops, matched to the roads really driven (side trips and diversions included),
and costed with the same physics as the planner. Drive ends are clustered into places (a car park
near the school, not the school itself), and places that keep being driven between become route
pairs that can be turned into regular trips.

Tables: drive_points (shared with drivelog), drives, places."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import httpx

import fuelwise as fuelwise_pkg

from . import user_agent

log = logging.getLogger("fuelwise.tracks")

SCHEMA = """
CREATE TABLE IF NOT EXISTS places (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lat REAL NOT NULL, lon REAL NOT NULL,
    name TEXT, name_source TEXT,            -- 'location' | 'zone' | 'poi' | 'street' | 'user'
    visits INTEGER NOT NULL DEFAULT 0,
    location_id INTEGER,                    -- saved location it was matched/turned into
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS drives (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL, vehicle_id INTEGER,
    start_t TEXT NOT NULL, end_t TEXT NOT NULL,
    start_lat REAL, start_lon REAL, end_lat REAL, end_lon REAL,
    from_place INTEGER, to_place INTEGER,
    km REAL, duration_s REAL, moving_s REAL, avg_kmh REAL, max_kmh REAL, points INTEGER,
    climb_m REAL, raw_litres REAL, est_litres REAL, est_cost REAL,
    towing INTEGER NOT NULL DEFAULT 0, trailer_id INTEGER,
    matched INTEGER NOT NULL DEFAULT 0, quality TEXT,
    over_limit_pct REAL, limit_known_pct REAL,
    geometry TEXT,                          -- JSON [[lat, lon], ...] road path (simplified)
    excluded INTEGER NOT NULL DEFAULT 0,    -- not driven by us (passenger, taxi, ...) or ignore
    vehicle_locked INTEGER NOT NULL DEFAULT 0,
    notes TEXT, created_at TEXT,
    UNIQUE(source, start_t)
);
CREATE INDEX IF NOT EXISTS drives_start ON drives(start_t);
"""

STOP_RADIUS_M = 150        # still within this of where it stopped ...
STOP_MIN_S = 150           # ... for this long = the drive ended (school drop-offs are short)
GAP_STOP_S = 15 * 60       # no fixes this long and barely moved = parked
MOVING_KMH = 8
MIN_DRIVE_KM = 0.8
PLACE_RADIUS_M = 250       # drive ends this close are the same place (car parks spread out)
OPEN_DRIVE_WAIT_S = 20 * 60  # a drive still being made isn't closed until this long after its last fix


def hav_m(a_lat, a_lon, b_lat, b_lon) -> float:
    t = math.pi / 180
    dl, dn = (b_lat - a_lat) * t, (b_lon - a_lon) * t
    x = math.sin(dl / 2) ** 2 + math.cos(a_lat * t) * math.cos(b_lat * t) * math.sin(dn / 2) ** 2
    return 2 * 6371008.8 * math.asin(min(1.0, math.sqrt(x)))


def parse_t(s: str) -> datetime:
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ sources
def sources(db) -> list[dict]:
    """[{"entity": "device_tracker.x", "vehicle_id": 1, "bound": false, "name": "..."}]: bound = lives in that car."""
    try:
        return json.loads(db.settings().get("track_sources") or "[]")
    except ValueError:
        return []


def ha_rows(states: list[dict], entity: str) -> list[tuple]:
    """HA device_tracker history -> drive_points rows (speed is m/s from the companion app)."""
    out = []
    for s in states:
        a = s.get("attributes") or {}
        lat, lon = a.get("latitude"), a.get("longitude")
        if lat is None or lon is None:
            continue
        spd = a.get("speed")
        zone = s.get("state") if s.get("state") not in ("not_home", "unknown", "unavailable") else None
        out.append((f"ha:{entity}", iso(parse_t(s.get("last_updated") or s.get("last_changed"))), float(lat), float(lon),
                    round(float(spd) * 3.6, 1) if spd is not None else None, a.get("altitude"),
                    a.get("vertical_accuracy"), a.get("gps_accuracy"), zone))
    return out


async def ingest_ha(db, ha, now: datetime | None = None, backfill_days: int = 10) -> int:
    """Pull new tracker history from Home Assistant (its recorder keeps ~10 days)."""
    now = now or datetime.now(timezone.utc)
    st = db.settings()
    try:
        last = json.loads(st.get("track_last") or "{}")
    except ValueError:
        last = {}
    added = 0
    for src in sources(db):
        ent = src["entity"]
        start = parse_t(last[ent]) if last.get(ent) else now - timedelta(days=backfill_days)
        cur = start
        while cur < now:                       # a day at a time keeps responses small
            end = min(now, cur + timedelta(days=1))
            r = await ha._request("GET", f"/api/history/period/{iso(cur)}",
                                  params={"filter_entity_id": ent, "end_time": iso(end), "significant_changes_only": "0"})
            r.raise_for_status()
            data = r.json()
            rows = ha_rows(data[0] if data else [], ent)
            with db.lock:
                c = db.conn.executemany(
                    """INSERT OR IGNORE INTO drive_points(source, t, lat, lon, speed_kmh, alt_m, alt_acc_m, acc_m, zone)
                       VALUES (?,?,?,?,?,?,?,?,?)""", rows)
                added += c.rowcount if c.rowcount and c.rowcount > 0 else 0
                db.conn.commit()
            cur = end
        last[ent] = iso(now - timedelta(minutes=2))
    db.set_settings({"track_last": json.dumps(last)})
    return added


# ------------------------------------------------------------------ segmentation
def segment(points: list[dict]) -> list[list[dict]]:
    """Split one source's fixes (sorted by time) into drives. A drive ends when the device stays within
    STOP_RADIUS_M for STOP_MIN_S, or goes quiet for GAP_STOP_S without having moved."""
    drives, cur = [], []
    anchor = None              # first fix of a possible stop
    for p in points:
        if not cur:
            cur = [p]
            anchor = p
            continue
        prev = cur[-1]
        gap = (p["t"] - prev["t"]).total_seconds()
        moved = hav_m(prev["lat"], prev["lon"], p["lat"], p["lon"])
        if gap > GAP_STOP_S and moved < 400:
            drives.append(cur)
            cur, anchor = [p], p
            continue
        if hav_m(anchor["lat"], anchor["lon"], p["lat"], p["lon"]) > STOP_RADIUS_M or (p.get("speed_kmh") or 0) > MOVING_KMH:
            anchor = p
        elif (p["t"] - anchor["t"]).total_seconds() >= STOP_MIN_S:
            # stopped: the drive ends at the anchor; the stop's fixes start the next segment
            i = cur.index(anchor) if anchor in cur else len(cur) - 1
            drives.append(cur[:i + 1])
            cur, anchor = [p], p          # parked: the next drive starts from here (leading parked fixes trimmed)
            continue
        cur.append(p)
    if cur:
        drives.append(cur)
    out = []
    for d in drives:
        # trim parked fixes at both ends
        while len(d) > 2 and hav_m(d[0]["lat"], d[0]["lon"], d[1]["lat"], d[1]["lon"]) < max(40, d[1].get("acc_m") or 0) \
                and (d[1].get("speed_kmh") or 0) < MOVING_KMH:
            d = d[1:]
        while len(d) > 2 and hav_m(d[-1]["lat"], d[-1]["lon"], d[-2]["lat"], d[-2]["lon"]) < max(40, d[-2].get("acc_m") or 0) \
                and (d[-2].get("speed_kmh") or 0) < MOVING_KMH:
            d = d[:-1]
        km = sum(hav_m(a["lat"], a["lon"], b["lat"], b["lon"]) for a, b in zip(d, d[1:])) / 1000
        if len(d) < 2 or km < MIN_DRIVE_KM:
            continue
        # walking, or a parked phone's GPS wandering, isn't a drive: needs some real speed
        spds = [p["speed_kmh"] for p in d if p.get("speed_kmh") is not None]
        hrs = (d[-1]["t"] - d[0]["t"]).total_seconds() / 3600
        fast = sum(1 for v in spds if v >= 25)
        if (spds and fast < 2) or (not spds and hrs > 0 and km / hrs < 15):
            continue
        out.append(d)
    return out


# ------------------------------------------------------------------ map matching
def downsample(pts: list[dict], n: int) -> list[dict]:
    if len(pts) <= n:
        return pts
    step = (len(pts) - 1) / (n - 1)
    return [pts[round(i * step)] for i in range(n)]


def waypoints(pts: list[dict], every_m: float = 120, max_acc: float = 30) -> list[dict]:
    """The fixes worth routing through: the first and last, accurate ones at least `every_m` apart, and
    coarse (network) fixes only where they're far from everything else (long gaps in good fixes)."""
    out = [pts[0]]
    for p in pts[1:-1]:
        acc = p.get("acc_m") or 0
        d = tracks_dist(out[-1], p)
        if (acc <= max_acc and d >= every_m) or (acc <= 300 and d >= max(2000, 10 * acc)):
            out.append(p)
    if len(out) > 1 and tracks_dist(out[-1], pts[-1]) < 20:
        out.pop()
    out.append(pts[-1])
    return out


def tracks_dist(a: dict, b: dict) -> float:
    return hav_m(a["lat"], a["lon"], b["lat"], b["lon"])


async def _route(c: httpx.AsyncClient, base: str, wps: list[dict]) -> dict | None:
    coords = ";".join(f"{p['lon']:.6f},{p['lat']:.6f}" for p in wps)
    r = await c.get(f"{base}/route/v1/driving/{coords}",
                    params={"overview": "full", "geometries": "geojson", "annotations": "distance,duration",
                            "continue_straight": "false"})
    if r.status_code != 200:
        return None
    j = r.json()
    return j["routes"][0] if j.get("code") == "Ok" and j.get("routes") else None


async def osrm_match(pts: list[dict], base: str = "https://router.project-osrm.org") -> dict | None:
    """The road path actually driven: route through the drive's own fixes (so side trips and diversions
    are followed), dropping fixes that force an impossible detour (GPS jumps onto a parallel road).
    (The demo server's /match only takes 10 points, so this routes through up to 100 at a time.)
    Returns {coords [lon, lat], seg_dist, seg_dur, distance, confidence}."""
    wps = waypoints(pts)
    if len(wps) < 2:
        return None
    out = {"coords": [], "seg_dist": [], "seg_dur": [], "distance": 0.0, "confidence": []}
    async with httpx.AsyncClient(timeout=40, headers={"User-Agent": user_agent()}) as c:
        i = 0
        while i < len(wps) - 1:
            chunk = wps[i:i + 100]
            rt = None
            for _ in range(3):                         # drop waypoints whose legs are implausible, retry
                rt = await _route(c, base, chunk)
                if not rt:
                    return None
                bad = []
                for k, leg in enumerate(rt["legs"]):
                    a, b = chunk[k], chunk[k + 1]
                    chord = tracks_dist(a, b)
                    dt = max(1.0, (b["t"] - a["t"]).total_seconds())
                    # much longer than the straight line AND faster than physically driven = a loop to reach a bad fix
                    if leg["distance"] > 2.2 * chord + 400 and leg["distance"] / dt > 42:
                        bad.append(k + 1 if k + 1 < len(chunk) - 1 else k)
                bad = [b for b in sorted(set(bad)) if 0 < b < len(chunk) - 1]
                if not bad:
                    break
                chunk = [p for n, p in enumerate(chunk) if n not in bad]
            geo = rt["geometry"]["coordinates"]
            if out["coords"]:
                geo = geo[1:]                           # chunks share their joining waypoint
            out["coords"] += geo
            for leg in rt["legs"]:
                ann = leg.get("annotation") or {}
                out["seg_dist"] += ann.get("distance", [])
                out["seg_dur"] += ann.get("duration", [])
            out["distance"] += rt["distance"]
            chord_total = sum(tracks_dist(a, b) for a, b in zip(chunk, chunk[1:]))
            out["confidence"].append(min(1.0, chord_total / rt["distance"]) if rt["distance"] else 0)
            i += len(wps[i:i + 100]) - 1
            if i < len(wps) - 1:
                await asyncio.sleep(1)                  # demo server: one request a second
    n = len(out["coords"]) - 1
    out["seg_dist"] = (out["seg_dist"] + [0.0] * n)[:n]
    out["seg_dur"] = (out["seg_dur"] + [0.0] * n)[:n]
    return out


def simplify_path(coords_lonlat: list[list[float]], every_m: float = 40) -> list[list[float]]:
    out, acc = [], 1e9
    for i, (lo, la) in enumerate(coords_lonlat):
        if out:
            acc += hav_m(out[-1][0], out[-1][1], la, lo)
        if acc >= every_m or i == len(coords_lonlat) - 1:
            out.append([round(la, 5), round(lo, 5)])
            acc = 0
    return out


# ------------------------------------------------------------------ places
def nearest_place(db, lat: float, lon: float, radius_m: float = PLACE_RADIUS_M) -> dict | None:
    d = 0.01
    best = None
    for p in db.q("SELECT * FROM places WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                  (lat - d, lat + d, lon - d / math.cos(math.radians(lat)), lon + d / math.cos(math.radians(lat)))):
        m = hav_m(lat, lon, p["lat"], p["lon"])
        if m <= radius_m and (best is None or m < best[0]):
            best = (m, p)
    return best[1] if best else None


def assign_place(db, lat: float, lon: float, zone: str | None, now_iso: str) -> int:
    """The place this drive end belongs to (fuzzy: within PLACE_RADIUS_M of its centre), created if new.
    The centre drifts to the average of its visits, so a spread-out car park settles in the middle."""
    p = nearest_place(db, lat, lon)
    if p:
        n = p["visits"] + 1
        db.x("UPDATE places SET lat=?, lon=?, visits=? WHERE id=?",
             (p["lat"] + (lat - p["lat"]) / n, p["lon"] + (lon - p["lon"]) / n, n, p["id"]))
        if zone and not p["name"]:
            db.x("UPDATE places SET name=?, name_source='zone' WHERE id=?", (zone, p["id"]))
        return p["id"]
    loc = None
    for l in db.q("SELECT * FROM locations"):
        if hav_m(lat, lon, l["lat"], l["lon"]) <= 300:
            loc = l
            break
    name, src = (loc["name"], "location") if loc else ((zone, "zone") if zone and zone != "home" else
                                                       ("Home", "zone") if zone == "home" else (None, None))
    return db.x("INSERT INTO places(lat, lon, name, name_source, visits, location_id, created_at) VALUES (?,?,?,?,?,?,?)",
                (lat, lon, name, src, 1, loc["id"] if loc else None, now_iso))


POI_RANK = {"school": 0, "kindergarten": 0, "college": 0, "university": 1, "childcare": 1, "hospital": 2,
            "supermarket": 2, "marketplace": 3, "place_of_worship": 3, "sports_centre": 3, "park": 4}


async def name_place(lat: float, lon: float) -> tuple[str | None, str | None]:
    """'Parking near Riverside State School' style name from what's around (OSM via Nominatim)."""
    hdr = {"User-Agent": user_agent()}
    try:
        async with httpx.AsyncClient(timeout=20, headers=hdr) as c:
            r = await c.get(f"{fuelwise_pkg.geocoder_url}/reverse",
                            params={"lat": f"{lat:.6f}", "lon": f"{lon:.6f}", "format": "jsonv2", "zoom": 18,
                                    "namedetails": 0, "addressdetails": 1})
            j = r.json() if r.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        return None, None
    a = j.get("address") or {}
    name = j.get("name")
    cat, typ = j.get("category"), j.get("type")
    near = a.get("school") or a.get("kindergarten") or a.get("college") or a.get("university") or a.get("amenity")
    road = a.get("road")
    suburb = a.get("suburb") or a.get("town") or a.get("city") or a.get("village")
    if name and cat not in ("highway", "place", "boundary") and typ != "parking":
        return name, "poi"
    if near:
        return f"Parking near {near}", "poi"
    if road:
        return f"{road}{', ' + suburb if suburb else ''}", "street"
    return (suburb, "street") if suburb else (None, None)


# ------------------------------------------------------------------ pairs
def route_pairs(drives: list[dict], places: dict[int, dict], tz, since: datetime | None = None) -> list[dict]:
    """Places driven between repeatedly (either direction): counts, usual days and times, typical km."""
    groups: dict[tuple[int, int], list[dict]] = defaultdict(list)
    for d in drives:
        if d["excluded"] or not d["from_place"] or not d["to_place"] or d["from_place"] == d["to_place"]:
            continue
        if since and parse_t(d["start_t"]) < since:
            continue
        groups[tuple(sorted((d["from_place"], d["to_place"])))].append(d)
    out = []
    for (a, b), ds in groups.items():
        if len(ds) < 2:
            continue
        local = [parse_t(d["start_t"]).astimezone(tz) for d in ds]
        weekdays = defaultdict(int)
        for t in local:
            weekdays[t.weekday()] += 1
        weeks = {t.isocalendar()[:2] for t in local}
        times = sorted(t.hour * 60 + t.minute for t in local)
        clusters: list[list[int]] = []
        for m in times:                                 # departure times within 45 min group together
            if clusters and m - clusters[-1][-1] <= 45:
                clusters[-1].append(m)
            else:
                clusters.append([m])
        usual = [f"{int(statistics.median(c)) // 60:02d}:{int(statistics.median(c)) % 60:02d}" for c in clusters if len(c) >= 2]
        fwd = [d for d in ds if d["from_place"] == a]
        out.append({"a": a, "b": b, "a_name": places.get(a, {}).get("name"), "b_name": places.get(b, {}).get("name"),
                    "count": len(ds), "a_to_b": len(fwd), "b_to_a": len(ds) - len(fwd), "weeks": len(weeks),
                    "weekdays": [k for k, v in sorted(weekdays.items()) if v >= max(2, len(ds) * 0.15)],
                    "usual_times": usual,
                    "km": round(statistics.median(d["km"] for d in ds), 1),
                    "minutes": round(statistics.median(d["duration_s"] for d in ds) / 60),
                    "litres": round(statistics.median(d["est_litres"] or 0 for d in ds), 2),
                    "last": max(d["start_t"] for d in ds),
                    "regular": len(ds) >= 4 and len(weeks) >= 2})
    return sorted(out, key=lambda p: -p["count"])


# ------------------------------------------------------------------ efficiency
def efficiency(fills: list[dict], drives: list[dict]) -> dict:
    """Compare litres actually bought between full fills with the physics estimate for the drives in
    between (actual roads, speeds, hills, trailer). `fills`: full fill-ups [{t, litres, odometer}] in
    order, each with the litres since the previous full one. Ratio > 1: the car/driver uses more than
    the model; the planner can use it as a calibration."""
    rows = []
    for prev, f in zip(fills, fills[1:]):
        ds = [d for d in drives if prev["t"] <= parse_t(d["start_t"]) < f["t"] and not d["excluded"]]
        odo_km = (f["odometer"] or 0) - (prev["odometer"] or 0)
        drive_km = sum(d["km"] or 0 for d in ds)
        raw = sum(d["raw_litres"] or 0 for d in ds)
        cover = drive_km / odo_km if odo_km > 0 else 0
        row = {"from": iso(prev["t"]), "to": iso(f["t"]), "litres": f["litres"], "odometer_km": round(odo_km),
               "drive_km": round(drive_km, 1), "coverage": round(cover, 2), "drives": len(ds),
               "towing_km": round(sum(d["km"] for d in ds if d["towing"]), 1)}
        if raw > 0 and 0.7 <= cover <= 1.3:
            # scale the model litres up to the odometer distance (missing short trips)
            row["model_litres"] = round(raw / cover, 1)
            row["ratio"] = round(f["litres"] / (raw / cover), 3)
            row["actual_l_100km"] = round(100 * f["litres"] / odo_km, 2)
        rows.append(row)
    good = [r for r in rows if r.get("ratio")]
    w = sum(r["odometer_km"] for r in good)
    ratio = sum(r["ratio"] * r["odometer_km"] for r in good) / w if w else None
    return {"intervals": rows, "ratio": round(ratio, 3) if ratio else None, "intervals_used": len(good)}
