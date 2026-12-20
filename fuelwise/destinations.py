"""Where you're likely going next, and finding saved places as you type.

Suggestions score each saved location (and each named place the drive log keeps arriving at) by past
departures towards it: the same weekday and time of day count most, recent ones more than old ones,
and leaving from where you are now counts extra. Places you're already at are left out. A location can
be pinned ("always" shown) or hidden from suggestions ("never")."""
from __future__ import annotations

import math
import re
import statistics
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from difflib import SequenceMatcher

from .tracks import hav_m, parse_t

SCHEMA = """
CREATE TABLE IF NOT EXISTS nav_choices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    t TEXT NOT NULL,
    lat REAL NOT NULL, lon REAL NOT NULL, name TEXT,
    location_id INTEGER,
    origin_lat REAL, origin_lon REAL
);
"""

HERE_M = 400            # a destination this close to you is where you are, not where you're going
SAME_M = 300            # an arrival this close to a saved location counts as that location
TOD_SIGMA_MIN = 50      # how far apart in time-of-day still counts as "the same time"
HALF_LIFE_DAYS = 45
DOW_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def match_score(q: str, *fields: str) -> float:
    """0..1: how well a typed query matches a place's name/aliases/address. Word prefixes win
    ("sch" → School, "gma" → Grandma's via initials), then fuzzy similarity for typos."""
    qn = _norm(q)
    if not qn:
        return 0.0
    qt = qn.split()
    best = 0.0
    for i, f in enumerate(fields):
        fn = _norm(f)
        if not fn:
            continue
        weight = 1.0 if i == 0 else 0.9            # the name beats aliases/address a little
        words = fn.split()
        if fn == qn:
            s = 1.0
        elif fn.startswith(qn):
            s = 0.95
        elif all(any(w.startswith(t) for w in words) for t in qt):
            s = 0.85
        elif qn in fn:
            s = 0.75
        elif qn.replace(" ", "") == "".join(w[0] for w in words)[:len(qn.replace(" ", ""))] and len(qn) >= 2:
            s = 0.7                                   # initials: "rss" → Riverside State School
        else:
            r = max(SequenceMatcher(None, qn, fn).ratio(),
                    max((SequenceMatcher(None, qn, w).ratio() for w in words), default=0))
            s = 0.6 * r if r >= 0.72 else 0.0
        best = max(best, s * weight)
    return best


def _tod_w(a_min: float, b_min: float) -> float:
    d = abs(a_min - b_min) % 1440
    d = min(d, 1440 - d)
    return math.exp(-(d * d) / (2 * TOD_SIGMA_MIN ** 2))


def _dow_w(a: int, b: int) -> float:
    if a == b:
        return 1.0
    return 0.35 if (a < 5) == (b < 5) else 0.08


def candidates(db, min_visits: int = 2) -> list[dict]:
    """Saved locations plus named drive-log places not tied to one."""
    out = []
    for l in db.q("SELECT * FROM locations"):
        out.append({"key": f"loc:{l['id']}", "kind": "location", "id": l["id"], "name": l["name"], "lat": l["lat"],
                    "lon": l["lon"], "address": l.get("address"), "aliases": l.get("aliases") or "",
                    "icon": l.get("icon") or ("🏠" if l["is_home"] else "📍"), "pin": l.get("pin") or "auto",
                    "is_home": bool(l["is_home"])})
    locs = [c for c in out]
    for p in db.q("SELECT * FROM places WHERE name IS NOT NULL AND visits >= ?", (min_visits,)):
        if p.get("location_id") or any(hav_m(p["lat"], p["lon"], c["lat"], c["lon"]) <= SAME_M for c in locs):
            continue
        out.append({"key": f"place:{p['id']}", "kind": "place", "id": p["id"], "name": p["name"], "lat": p["lat"],
                    "lon": p["lon"], "address": None, "aliases": "", "icon": "🕘", "pin": "auto", "is_home": False})
    return out


def _owner(cands: list[dict], lat: float, lon: float, place_id: int | None, place_loc: dict) -> dict | None:
    if place_id is not None:
        lid = place_loc.get(place_id)
        if lid:
            c = next((c for c in cands if c["kind"] == "location" and c["id"] == lid), None)
            if c:
                return c
        c = next((c for c in cands if c["kind"] == "place" and c["id"] == place_id), None)
        if c:
            return c
    best = None
    for c in cands:
        d = hav_m(lat, lon, c["lat"], c["lon"])
        if d <= SAME_M and (best is None or d < best[0]):
            best = (d, c)
    return best[1] if best else None


def history(db, cands: list[dict]) -> dict[str, list[dict]]:
    """Departures towards each candidate: drives (arrivals) and destinations chosen in the navigator."""
    places = {p["id"]: p for p in db.q("SELECT id, lat, lon, location_id FROM places")}
    place_loc = {k: v["location_id"] for k, v in places.items() if v["location_id"]}
    ev: dict[str, list[dict]] = defaultdict(list)
    for d in db.q("SELECT start_t, start_lat, start_lon, end_lat, end_lon, to_place FROM drives WHERE excluded=0"):
        c = _owner(cands, d["end_lat"], d["end_lon"], d["to_place"], place_loc)
        if c:
            ev[c["key"]].append({"t": parse_t(d["start_t"]), "olat": d["start_lat"], "olon": d["start_lon"], "w": 1.0})
    for n in db.q("SELECT * FROM nav_choices"):
        c = (next((c for c in cands if c["kind"] == "location" and c["id"] == n["location_id"]), None)
             if n["location_id"] else None) or _owner(cands, n["lat"], n["lon"], None, place_loc)
        if c:
            ev[c["key"]].append({"t": parse_t(n["t"]), "olat": n["origin_lat"], "olon": n["origin_lon"], "w": 0.7})
    return ev


def _reason(evs: list[dict], tz, now_l: datetime) -> str | None:
    """'Weekdays ~8:10', 'Mon ~16:30', ... from the departures that fit this time of day."""
    near = [e["t"].astimezone(tz) for e in evs if _tod_w(e["t"].astimezone(tz).hour * 60 + e["t"].astimezone(tz).minute,
                                                         now_l.hour * 60 + now_l.minute) > 0.3]
    if len(near) < 2:
        return None
    days = sorted({t.weekday() for t in near})
    mins = statistics.median(t.hour * 60 + t.minute for t in near)
    when = f"~{int(mins) // 60}:{int(mins) % 60:02d}"
    if days == [0, 1, 2, 3, 4]:
        d = "Weekdays"
    elif len(days) >= 6:
        d = "Most days"
    else:
        d = ", ".join(DOW_NAMES[i] for i in days)
    return f"{d} {when}"


def suggest(db, tz, now: datetime | None = None, lat: float | None = None, lon: float | None = None,
            limit: int = 6) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    now_l = now.astimezone(tz)
    now_min, dow = now_l.hour * 60 + now_l.minute, now_l.weekday()
    cands = candidates(db)
    ev = history(db, cands)
    out = []
    for c in cands:
        if c["pin"] == "never":
            continue
        dist = hav_m(lat, lon, c["lat"], c["lon"]) if lat is not None and lon is not None else None
        if dist is not None and dist < HERE_M:
            continue                                     # already there
        score = 0.0
        for e in ev.get(c["key"], []):
            tl = e["t"].astimezone(tz)
            age = max(0.0, (now - e["t"]).total_seconds() / 86400)
            w = e["w"] * 0.5 ** (age / HALF_LIFE_DAYS) * _dow_w(tl.weekday(), dow) * _tod_w(tl.hour * 60 + tl.minute, now_min)
            if dist is not None and e["olat"] is not None:
                w *= 1.6 if hav_m(lat, lon, e["olat"], e["olon"]) <= 500 else 0.8
            score += w
        visits = len(ev.get(c["key"], []))
        if c["is_home"]:
            score += 0.6 if (dist is None or dist > 1000) else 0.0   # home is always a good bet when away
        if c["pin"] == "always":
            score += 5.0
        score += min(0.3, 0.03 * visits)                 # long-run favourites, whatever the time
        if dist is not None and not c["is_home"] and c["pin"] != "always":
            score *= 1 / (1 + (dist / 150000) ** 2)       # a 900 km trip isn't a likely next stop without history saying so
        if c["kind"] == "place" and score < 0.4:
            continue                                     # unsaved places only when history says so
        out.append({**{k: c[k] for k in ("kind", "id", "name", "lat", "lon", "icon", "address", "is_home", "pin")},
                    "score": round(score, 3), "visits": visits,
                    "km": round(dist / 1000, 1) if dist is not None else None,
                    "reason": _reason(ev.get(c["key"], []), tz, now_l)})
    out.sort(key=lambda x: (-x["score"], x["km"] if x["km"] is not None else 0, x["name"]))
    # little history yet: fill up with the nearest saved places rather than far-away unlikely ones
    strong = [x for x in out if x["score"] >= 0.05 or x["pin"] == "always" or x["is_home"]]
    rest = sorted((x for x in out if x not in strong and x["kind"] == "location"),
                  key=lambda x: x["km"] if x["km"] is not None else 0)
    return (strong + rest)[:limit]


def search(db, q: str, tz, lat: float | None = None, lon: float | None = None, limit: int = 8) -> list[dict]:
    """Saved locations and visited places matching what's typed so far, likeliest first."""
    cands = candidates(db, min_visits=1)
    sugg = {(s["kind"], s["id"]): s for s in suggest(db, tz, lat=lat, lon=lon, limit=1000)}
    ev = history(db, cands)
    out = []
    for c in cands:
        m = match_score(q, c["name"], c["aliases"], c["address"] or "")
        if m <= 0:
            continue
        s = sugg.get((c["kind"], c["id"]))
        rank = m + 0.08 * min(3.0, (s or {}).get("score", 0)) + 0.02 * min(5, len(ev.get(c["key"], [])))
        dist = hav_m(lat, lon, c["lat"], c["lon"]) if lat is not None and lon is not None else None
        out.append({**{k: c[k] for k in ("kind", "id", "name", "lat", "lon", "icon", "address", "is_home", "pin")},
                    "match": round(m, 3), "rank": round(rank, 3), "km": round(dist / 1000, 1) if dist is not None else None,
                    "reason": (s or {}).get("reason")})
    out.sort(key=lambda x: -x["rank"])
    return out[:limit]
