"""Navigator: plan fuel stops along a real road route and build turn-by-turn steps.

The route comes from OSRM. Stations near the route are candidates; a dynamic
programme over (station, litres in tank) picks where to stop and how much to
buy so the whole trip costs least:

    pump cost (after discounts) + detour fuel + a per-stop time penalty
    - value of fuel left at the destination (at the local reference price)

subject to never dropping below the reserve on the way and arriving with at
least `arrive_min_litres`.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date

from .discounts import Discount, best_fill_cost
from .geo import bbox_around, locate_on_polyline, point_polyline_km, polyline_length_km, simplify

STOP_PENALTY = 8.0       # $ per stop (~6-8 min of your time, plus hassle)
RESERVE_PENALTY = 1.0    # $ per litre below reserve, per RESERVE_KM driven that way (soft buffer)
RESERVE_KM = 20.0
BUY_STEP = 5.0           # litres; purchase targets are multiples of this, plus "full"
BUCKET_KM = 5.0          # candidate thinning: keep the best few stations per bucket
PER_BUCKET = 2


@dataclass
class Candidate:
    station_id: str
    name: str
    brand: str | None
    address: str | None
    lat: float
    lon: float
    fuel: str
    price: float              # c/L at the pump
    km: float                 # along the route, road km
    off_km: float             # straight-line distance from the route
    discounts: list[Discount] = field(default_factory=list)
    updated: str | None = None
    bonus: float = 0.0        # c/L this fuel is worth to you over your least-preferred one

    def cost(self, litres: float) -> tuple[float, list[Discount]]:
        return best_fill_cost(self.price, litres, self.discounts)


def find_candidates(rows: list[dict], path: list[tuple[float, float]], scale: float, fuels: list[str],
                    detour_km: float, discounts: list[Discount], today: date,
                    nominal_litres: float, bonus: dict[str, float] | None = None) -> list[Candidate]:
    """Stations within `detour_km` of `path`, one fuel each (first acceptable in `fuels` order),
    thinned to the cheapest few per BUCKET_KM of route."""
    coarse = simplify(path, 1.0)
    best: dict[str, Candidate] = {}
    for r in rows:
        p = (r["lat"], r["lon"])
        if point_polyline_km(p, coarse) > detour_km + 1.5:
            continue
        off, along = locate_on_polyline(p, path)
        if off > detour_km:
            continue
        c = Candidate(r["id"], r["name"], r.get("brand"), r.get("address"), r["lat"], r["lon"], r["fuel"],
                      float(r["price"]), along * scale, off,
                      [d for d in discounts if d.eligible(r, r["fuel"], today)], r.get("reported_at"),
                      (bonus or {}).get(r["fuel"], 0.0))
        prev = best.get(c.station_id)
        if prev is None or (c.price - c.bonus, fuels.index(c.fuel)) < (prev.price - prev.bonus, fuels.index(prev.fuel)):
            best[c.station_id] = c
    buckets: dict[int, list[Candidate]] = {}
    for c in best.values():
        buckets.setdefault(int(c.km // BUCKET_KM), []).append(c)
    keep: list[Candidate] = []
    for group in buckets.values():
        group.sort(key=lambda c: (c.cost(nominal_litres)[0] - nominal_litres * c.bonus / 100, c.off_km))
        keep += group[:PER_BUCKET]
    return sorted(keep, key=lambda c: c.km)


def plan_stops(total_km: float, cands: list[Candidate], start_litres: float, tank: float, reserve: float,
               cons_l_100km: float, arrive_min_litres: float, ref_price: float,
               stop_penalty: float = STOP_PENALTY, burn=None) -> dict:
    """Pick stops and litres. Returns dict(stops=[{candidate, buy_litres, cost, ...}], feasible, cost).
    `burn(km_a, km_b)` gives litres used between two points (hills, speed, towing); without it the
    flat `cons_l_100km` rate is used."""
    unit = max(1.0, tank / 150.0)
    n_lv = int(math.floor(tank / unit))
    per_km = cons_l_100km / 100.0

    def lv(litres: float) -> int:
        return max(0, min(n_lv, int(math.floor(litres / unit + 1e-9))))

    def below_pen(level_l: float, km: float = RESERVE_KM) -> float:
        # charged per distance driven under reserve, so many closely spaced
        # stations along the way don't multiply it
        return RESERVE_PENALTY * max(0.0, reserve - level_l) * max(km, 1.0) / RESERVE_KM

    nodes = [("start", 0.0, None)] + [("stn", c.km, c) for c in cands] + [("end", total_km, None)]
    # dp[node] maps a level bucket -> (cost, exact litres after any purchase, parent, buy, arrive litres).
    # Buckets keep the state space small; the exact litres travel with the state so
    # rounding never accumulates over many skipped stations.
    dp: list[dict[int, tuple]] = [dict() for _ in nodes]
    dp[0][lv(start_litres)] = (0.0, float(start_litres), None, 0.0, float(start_litres))
    targets = sorted({x * BUY_STEP for x in range(1, int(tank // BUY_STEP) + 1)} | {tank})

    def offer(node: int, key: int, entry: tuple) -> None:
        cur = dp[node].get(key)
        if cur is None or entry[0] < cur[0] - 1e-9 or (abs(entry[0] - cur[0]) <= 1e-9 and entry[1] > cur[1]):
            dp[node][key] = entry

    for i in range(len(nodes) - 1):
        km_i = nodes[i][1]
        nxt = i + 1
        kind_n, km_n, cand_n = nodes[nxt]
        for key, (cost, level_l, *_rest) in list(dp[i].items()):
            arrive_l = level_l - (burn(km_i, km_n) if burn else (km_n - km_i) * per_km)
            if arrive_l < -1e-9:
                continue
            seg_pen = below_pen(arrive_l, km_n - km_i)
            parent = (i, key)
            if kind_n == "end":
                short = max(0.0, arrive_min_litres - arrive_l)
                total = cost + seg_pen + RESERVE_PENALTY * 10 * short - arrive_l * ref_price / 100.0
                offer(nxt, -1, (total, arrive_l, parent, 0.0, arrive_l))
                continue
            # option 1: drive past
            offer(nxt, lv(arrive_l), (cost + seg_pen, arrive_l, parent, 0.0, arrive_l))
            # option 2: stop and buy up to a target level (detour fuel comes out first)
            at_pump = arrive_l - 2 * cand_n.off_km * per_km
            if at_pump < 0:
                continue
            for t in targets:
                buy = t - at_pump
                if buy < BUY_STEP * 0.5:
                    continue
                fill, _ = cand_n.cost(buy)
                fill -= buy * cand_n.bonus / 100      # a fuel you prefer is worth a little more to you
                c1 = cost + seg_pen + below_pen(at_pump, 2 * cand_n.off_km) + fill + stop_penalty
                offer(nxt, lv(t) + n_lv + 1, (c1, float(t), parent, buy, arrive_l))

    end = dp[-1].get(-1)
    if end is None:
        return {"feasible": False, "stops": [], "cost": None}
    stops = []
    node, key = len(nodes) - 1, -1
    while True:
        cost_, level_, parent, buy, arrive_l = dp[node][key]
        if parent is None:
            break
        if buy > 0 and nodes[node][0] == "stn":
            stops.append({"candidate": nodes[node][2], "buy_litres": round(buy, 1),
                          "arrive_litres": round(arrive_l, 1)})
        node, key = parent
    stops.reverse()
    for s in stops:
        c: Candidate = s["candidate"]
        cost, used = c.cost(s["buy_litres"])
        s["cost"] = round(cost, 2)
        s["effective_cpl"] = round(100 * cost / s["buy_litres"], 1)
        s["discounts_used"] = [d.name for d in used]
    return {"feasible": True, "stops": stops, "cost": round(end[0], 2), "arrival_litres": round(end[1], 1)}


# ---------------------------------------------------------------- turn-by-turn text
_COMPASS = ["north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west"]


def _ordinal(n: int) -> str:
    return {1: "1st", 2: "2nd", 3: "3rd"}.get(n, f"{n}th")


def _road(step: dict) -> str:
    name, ref = step.get("name") or "", step.get("ref") or ""
    if name and ref and ref not in name:
        return f"{name} ({ref})"
    return name or ref


def instruction(step: dict, arrive_name: str | None = None) -> str:
    """English instruction for one OSRM step (v5 response, steps=true)."""
    m = step.get("maneuver", {})
    typ, mod = m.get("type", ""), (m.get("modifier") or "").replace("uturn", "U-turn")
    road = _road(step)
    onto = f" onto {road}" if road else ""
    towards = f" towards {step['destinations']}" if step.get("destinations") else ""
    if typ == "depart":
        b = m.get("bearing_after")
        d = _COMPASS[int(((b or 0) + 22.5) % 360 // 45)] if b is not None else ""
        return f"Head {d}{' on ' + road if road else ''}".strip()
    if typ == "arrive":
        side = f", on the {mod}" if mod in ("left", "right") else ""
        return f"Arrive at {arrive_name or 'your destination'}{side}"
    if typ in ("roundabout", "rotary", "exit roundabout", "exit rotary"):
        ex = m.get("exit")
        if ex:
            return f"At the roundabout, take the {_ordinal(int(ex))} exit{onto}"
        return f"Enter the roundabout{onto}"
    if typ == "roundabout turn":
        return f"At the roundabout, turn {mod}{onto}"
    if mod == "U-turn":
        return f"Make a U-turn{onto}"
    if typ == "turn":
        return f"Turn {mod}{onto}" if mod != "straight" else f"Go straight{onto}"
    if typ == "new name":
        return f"Continue{onto}" if road else "Continue"
    if typ == "merge":
        return f"Merge {mod}{onto}".replace("  ", " ")
    side = mod.replace("slight ", "").replace("sharp ", "") if mod else ""
    if typ == "on ramp":
        return f"Take the ramp on the {side or 'right'}{onto or towards}"
    if typ == "off ramp":
        return f"Take the exit on the {side or 'left'}{towards or onto}"
    if typ == "fork":
        return f"Keep {mod or 'straight'} at the fork{onto or towards}"
    if typ == "end of road":
        return f"At the end of the road, turn {mod}{onto}"
    if typ in ("continue", "notification", "use lane"):
        return f"Continue {mod}{onto}".replace("Continue straight", "Continue").strip()
    return f"{typ.capitalize()} {mod}{onto}".strip()


ROUNDABOUT_TYPES = ("roundabout", "rotary", "roundabout turn")
EXIT_TYPES = ("exit roundabout", "exit rotary")
STRAIGHT_DEG = 10        # default: leaving within this many degrees of the way you came in = "straight through"
MAX_EXIT_WORDING = 4     # exit-number wording only for the 1st-4th exit


def _bearing(a: list[float], b: list[float]) -> float:
    """Initial bearing from a to b, both [lon, lat]."""
    la1, la2, dl = math.radians(a[1]), math.radians(b[1]), math.radians(b[0] - a[0])
    y = math.sin(dl) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def _point_along(coords: list[list[float]], metres: float) -> list[float] | None:
    from .geo import haversine_km
    done = 0.0
    for p, q in zip(coords, coords[1:]):
        seg = haversine_km(p[1], p[0], q[1], q[0]) * 1000
        if seg and done + seg >= metres:
            t = (metres - done) / seg
            return [p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1])]
        done += seg
    return None


def _leave_bearing(step: dict, exit_step: dict | None) -> float | None:
    """Direction of travel just after leaving a roundabout."""
    if exit_step is not None and exit_step.get("maneuver", {}).get("bearing_after") is not None:
        return float(exit_step["maneuver"]["bearing_after"])
    coords = (step.get("geometry") or {}).get("coordinates") or []
    # no separate exit step (small roundabout): the step's geometry goes round and out along the new road
    a, b = _point_along(coords, 45), _point_along(coords, 95)
    if a and b:
        return _bearing(a, b)
    if len(coords) >= 2 and coords[-1] != coords[-2]:
        return _bearing(coords[-2], coords[-1])
    return None


def roundabout_texts(step: dict, exit_step: dict | None, prev_road: str | None,
                     straight_deg: float = STRAIGHT_DEG) -> tuple[str, str, dict] | None:
    """(first announcement, short reminder, info) for a roundabout with a known exit of 1-4, else None.
    "At the roundabout, 3rd exit onto First St" / "3rd exit";
    "At the roundabout, straight through the 2nd exit" / "Straight through" when you leave within
    ±straight_deg of the way you came in."""
    m = step.get("maneuver", {})
    ex = m.get("exit") or (exit_step or {}).get("maneuver", {}).get("exit")
    if not ex or int(ex) > MAX_EXIT_WORDING:
        return None
    ex = int(ex)
    road = _road(exit_step or step) or _road(step)
    before, after = m.get("bearing_before"), _leave_bearing(step, exit_step)
    angle = ((after - before + 540) % 360) - 180 if before is not None and after is not None else None
    straight = angle is not None and abs(angle) <= straight_deg
    onto = f" onto {road}" if road and road != prev_road else ""
    nth = f"{_ordinal(ex)} exit"
    if straight:
        return (f"At the roundabout, straight through the {nth}{onto}", "Straight through",
                {"exit": ex, "straight": True, "angle": round(angle)})
    return (f"At the roundabout, {nth}{' onto ' + road if road else ''}", nth[0].upper() + nth[1:],
            {"exit": ex, "straight": False, "angle": round(angle) if angle is not None else None})


def build_steps(route: dict, stop_names: list[str], dest_name: str,
                straight_deg: float = STRAIGHT_DEG) -> list[dict]:
    """Flatten OSRM legs/steps into one list with cumulative km along the whole route.
    Each step has `text` (the full instruction, also used for the first voice prompt) and `short`
    (the brief reminder spoken just before the manoeuvre). A roundabout and OSRM's separate
    "exit roundabout" step are merged into one instruction."""
    out, km = [], 0.0
    legs = route.get("legs", [])
    for li, leg in enumerate(legs):
        arrive_name = stop_names[li] if li < len(stop_names) else dest_name
        steps = leg.get("steps", [])
        prev_road = None
        skip = set()
        for si, st in enumerate(steps):
            m = st.get("maneuver", {})
            typ = m.get("type")
            if si in skip:
                km += st["distance"] / 1000
                prev_road = _road(st) or prev_road
                continue
            if typ == "depart" and li > 0:
                km += st["distance"] / 1000
                prev_road = _road(st) or prev_road
                continue  # leaving a fuel stop: the previous 'arrive' covers it
            text, short, extra = instruction(st, arrive_name), None, {}
            if typ in ROUNDABOUT_TYPES:
                nxt = steps[si + 1] if si + 1 < len(steps) else None
                exit_step = nxt if nxt and nxt.get("maneuver", {}).get("type") in EXIT_TYPES else None
                if exit_step is not None:
                    skip.add(si + 1)
                rb = roundabout_texts(st, exit_step, prev_road, straight_deg)
                if rb:
                    text, short, info = rb
                    extra = {"roundabout": info}
                elif exit_step is not None:
                    text = instruction({**st, "name": exit_step.get("name"), "ref": exit_step.get("ref"),
                                        "maneuver": {**m, "exit": m.get("exit") or exit_step["maneuver"].get("exit")}},
                                       arrive_name)
            elif typ in EXIT_TYPES:
                pass  # an exit step without its roundabout: keep OSRM's wording
            lon, lat = m.get("location", [0, 0])
            out.append({"text": text, "short": short or text, "type": typ, "modifier": m.get("modifier"),
                        "road": _road(st), "km": round(km, 3), "distance_m": round(st["distance"]),
                        "lat": lat, "lon": lon, "leg": li,
                        "waypoint": typ == "arrive" and li < len(legs) - 1, **extra})
            km += st["distance"] / 1000
            prev_road = _road(st) or prev_road
    return out


def fuel_profile(stops: list[dict], total_km: float, start_litres: float, cons_l_100km: float,
                 reserve: float, tank: float, curve=None, step_km: float | None = None) -> dict:
    """Litres along the planned route, and where the tank would hit reserve/empty with no stops.
    With `curve` (energy.FuelCurve) the level follows the road (climbs, town, speed) and points
    are given every `step_km` so a chart shows the hills."""
    per_km = cons_l_100km / 100
    used = (lambda a, b: curve.used(a, b)) if curve is not None else (lambda a, b: (b - a) * per_km)
    step = step_km or (max(1.0, total_km / 150) if curve is not None else None)
    pts, level, km = [{"km": 0.0, "litres": round(start_litres, 1)}], start_litres, 0.0

    def run_to(target: float) -> None:
        nonlocal level, km
        if step:
            k = km + step
            while k < target - 1e-6:
                pts.append({"km": round(k, 1), "litres": round(level - used(km, k), 1)})
                k += step
        level -= used(km, target)
        km = target
        pts.append({"km": round(km, 1), "litres": round(level, 1)})

    for s in stops:
        run_to(s["km"])
        level = min(tank, level + s["buy_litres"])
        pts.append({"km": round(s["km"], 1), "litres": round(level, 1)})
    run_to(total_km)

    def km_when_used(litres: float) -> float | None:
        if litres <= 0:
            return 0.0
        if curve is None:
            return litres / per_km
        for i in range(1, len(curve.km)):
            if curve.litres[i] >= litres:
                l0, l1, k0, k1 = curve.litres[i - 1], curve.litres[i], curve.km[i - 1], curve.km[i]
                return k0 + (k1 - k0) * ((litres - l0) / (l1 - l0) if l1 > l0 else 0.0)
        return None   # never, within the route

    r_km = km_when_used(start_litres - reserve) if start_litres > reserve else 0.0
    e_km = km_when_used(start_litres)
    return {"points": pts, "arrival_litres": round(level, 1),
            "reserve_at_km": round(r_km, 1) if r_km is not None and r_km < total_km else None,
            "empty_at_km": round(e_km, 1) if e_km is not None and e_km < total_km else None}


def point_at_km(path: list[tuple[float, float]], km: float) -> tuple[float, float] | None:
    """Coordinates `km` along `path` (geometric distance)."""
    from .geo import haversine_km
    done = 0.0
    for i in range(len(path) - 1):
        seg = haversine_km(*path[i], *path[i + 1])
        if done + seg >= km and seg > 0:
            f = (km - done) / seg
            return (path[i][0] + f * (path[i + 1][0] - path[i][0]), path[i][1] + f * (path[i + 1][1] - path[i][1]))
        done += seg
    return None


__all__ = ["Candidate", "find_candidates", "plan_stops", "instruction", "build_steps", "fuel_profile",
           "point_at_km", "bbox_around", "polyline_length_km"]
