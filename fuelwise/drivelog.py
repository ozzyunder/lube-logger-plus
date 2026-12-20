"""GPS points logged by the navigator, next to what the plan expected at that spot, and what they teach:
how much slower than the road's normal speed this rig really goes on flat, hilly and steep road.

Each point carries the plan's road speed (OSRM's speed for that bit of road, which is what trip times
are built on), the predicted speed, and the terrain grade there. Comparing the actual GPS speed with the
road speed on flat road gives the driver's/traffic baseline; the extra deficit on hills and steep
climbs is what the towing hill model needs (hill_drop_kmh / steep_drop_kmh)."""
from __future__ import annotations

import statistics

SCHEMA = """
CREATE TABLE IF NOT EXISTS drive_points (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session TEXT, vehicle_id INTEGER, towing INTEGER NOT NULL DEFAULT 0, trailer_id INTEGER,
    t TEXT NOT NULL, lat REAL, lon REAL,
    speed_kmh REAL, alt_m REAL, alt_acc_m REAL, acc_m REAL,
    route_km REAL, road_kmh REAL, model_kmh REAL, up_pct REAL, hilly_pct REAL
);
CREATE INDEX IF NOT EXISTS drive_points_trailer ON drive_points(towing, trailer_id, t);
CREATE INDEX IF NOT EXISTS drive_points_t ON drive_points(t);
"""

MIN_KMH = 30          # slower than this is traffic, roadworks or stopping: says nothing about hills
MIN_ROAD_KMH = 70     # only open road, where the hill model applies
MAX_ACC_M = 30
FLAT, HILLY, STEEP = "flat", "hilly", "steep"
MIN_POINTS = {FLAT: 300, HILLY: 120, STEEP: 60}   # ~1 point a second


def ensure_schema(db) -> None:
    with db.lock:
        db.conn.executescript(SCHEMA)
        db.conn.commit()


def terrain_class(up_pct: float | None, hilly_pct: float | None) -> str | None:
    if up_pct is None or hilly_pct is None:
        return None
    if up_pct >= 6:
        return STEEP
    if 4 <= up_pct < 6:
        return None                      # in between: the model interpolates, don't blur either class
    if hilly_pct >= 2.5 or up_pct <= -4:
        return HILLY
    if hilly_pct < 1.5 and abs(up_pct) < 1.5:
        return FLAT
    return None


def learn(db, trailer_id: int | None, towing: bool = True, limit: int = 300_000) -> dict:
    """Median (road speed − GPS speed) per terrain class and the drops it implies."""
    if towing:
        where, args = ("towing=1 AND trailer_id=?", (trailer_id,)) if trailer_id else ("towing=1 AND trailer_id IS NULL", ())
    else:
        where, args = "towing=0", ()
    # against the posted limit where it's known (what the driver actually reads), else OSRM's road speed
    rows = db.q(f"""SELECT speed_kmh, COALESCE(limit_kmh, road_kmh) AS road_kmh, up_pct, hilly_pct FROM drive_points
                    WHERE {where} AND speed_kmh >= ? AND COALESCE(limit_kmh, road_kmh) >= ? AND (acc_m IS NULL OR acc_m <= ?)
                    ORDER BY id DESC LIMIT ?""", (*args, MIN_KMH, MIN_ROAD_KMH, MAX_ACC_M, limit))
    deficits: dict[str, list[float]] = {FLAT: [], HILLY: [], STEEP: []}
    for r in rows:
        c = terrain_class(r["up_pct"], r["hilly_pct"])
        if c:
            deficits[c].append(r["road_kmh"] - r["speed_kmh"])
    out = {"points": len(rows)}
    for c, v in deficits.items():
        enough = len(v) >= MIN_POINTS[c]
        out[c] = {"n": len(v), "minutes": round(len(v) / 60), "deficit_kmh": round(statistics.median(v), 1) if enough else None}
    base = out[FLAT]["deficit_kmh"]
    out["hill_drop_kmh"] = (max(0, round(out[HILLY]["deficit_kmh"] - base))
                            if base is not None and out[HILLY]["deficit_kmh"] is not None else None)
    out["steep_drop_kmh"] = (max(out["hill_drop_kmh"] or 0, round(out[STEEP]["deficit_kmh"] - base))
                             if base is not None and out[STEEP]["deficit_kmh"] is not None else None)
    return out


def prune(db, cutoff_iso: str) -> None:
    db.x("DELETE FROM drive_points WHERE t < ?", (cutoff_iso,))
