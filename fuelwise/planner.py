"""The refuelling planner.

Model
-----
* The next `horizon_days` are split into steps. A day with trips has two steps (start of day:
  home-area + on-route stations; mid-trip: on-route stations). A day without trips has one step
  (home-area stations). Each step then burns its share of that day's expected fuel use.
* Daily fuel use = (regular trips on that weekday + special trips on that date + "background"
  driving not covered by trips) x consumption. Background = historical km/day minus the
  average daily km of regular trips.
* Options at a step = (station, fuel) pairs with a forecast price for that day; the cost of
  buying x litres there is the best combination of eligible discounts (see discounts.py).
* Dynamic programming over (step, litres bought so far in 2.5 L units, coupons used) minimises
  total spend + a per-stop penalty, with the fuel left at the end credited at the typical price
  (so it doesn't "win" by running the tank dry, nor by hoarding before a price drop).
  Running below the reserve is allowed only at a steep penalty, which is reported as a warning.
* Planned drives ("legs": Sydney → Newcastle tomorrow, Sydney → Brisbane next week) follow the car:
  each leg is cut into pieces of about a fifth of a usable tank, and the stations offered at a
  piece are the ones along the road near that point, so a fill is planned where the car will
  actually be. The car's base (whose nearby stations are offered on days without drives) moves
  to each leg's destination; regular trips only count on days the base is near home.
"""
from __future__ import annotations

import json
import math
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .db import DB, brand_key, fuel_bonus, fuel_extra, fuel_tolerance
from .discounts import Discount, best_fill_cost
from .forecast import Forecaster, MarketModel
from .geo import bbox_around, haversine_km, locate_on_polyline, point_polyline_km, polyline_length_km
from .lubelogger import VehicleProfile, estimate_level

UNIT = 2.5            # litres per DP unit
RESERVE_PENALTY = 3.0  # $ per litre below reserve
EMPTY_PENALTY = 50.0   # $ per litre of fuel we would not have
MAX_OPTIONS = 14       # cheapest options kept per step (plus discounted ones)
MAX_LIMITED = 4        # limited coupons tracked exactly


@dataclass
class Trip:
    id: int
    name: str
    kind: str
    weekdays: set[int]
    start: date | None
    end: date | None
    round_trip: bool
    path: list[tuple[float, float]]
    km_total: float
    detour_km: float
    towing: bool = False

    def days(self, d: date) -> bool:
        if self.kind == "regular":
            return d.weekday() in self.weekdays
        if not self.start:
            return False
        return self.start <= d <= (self.end or self.start)

    def km_on(self, d: date) -> float:
        if not self.days(d):
            return 0.0
        if self.kind == "special" and self.end and self.start:
            return self.km_total / ((self.end - self.start).days + 1)
        return self.km_total


def load_trips(rows: list[dict], home: tuple[float, float] | None, road_factor: float) -> list[Trip]:
    trips = []
    for r in rows:
        try:
            wps = [(float(w[0]), float(w[1])) for w in json.loads(r.get("waypoints") or "[]")]
        except (ValueError, TypeError, IndexError):
            wps = []
        if r.get("_path"):  # trip that uses a saved location pair (resolved by the caller)
            path = [tuple(x) for x in r["_path"]]
            one_way = r.get("distance_km") or r.get("_km") or polyline_length_km(path) * road_factor
            if r.get("round_trip"):
                path = path + path[::-1][1:]
            km = float(one_way) * (2 if r.get("round_trip") else 1)
        else:
            path = ([home] if home else []) + wps
            if r.get("round_trip") and home and wps:
                path = path + [home]
            if r.get("distance_km"):
                km = float(r["distance_km"]) * (2 if r.get("round_trip") else 1)
            else:
                km = polyline_length_km(path) * road_factor
        trips.append(Trip(
            id=r["id"], name=r["name"], kind=r.get("kind") or "regular",
            weekdays={int(x) for x in (r.get("weekdays") or "").split(",") if x.strip().isdigit()},
            start=date.fromisoformat(r["date"]) if r.get("date") else None,
            end=date.fromisoformat(r["end_date"]) if r.get("end_date") else None,
            round_trip=bool(r.get("round_trip")), path=path, km_total=km,
            detour_km=float(r.get("detour_km") or 2.0), towing=bool(r.get("towing"))))
    return trips


@dataclass
class Leg:
    """One planned drive from A to B on a given day (a return trip is two legs)."""
    drive_id: int
    date: date
    origin: tuple[float, float]
    dest: tuple[float, float]
    origin_name: str
    dest_name: str
    path: list[tuple[float, float]]
    km: float
    hour: float | None = None       # planned departure, local time
    factor: float = 1.0             # this road's fuel use vs flat-road consumption (hills, speeds)
    towing: bool = False
    detour_km: float = 3.0

    @property
    def name(self) -> str:
        return f"{self.origin_name} → {self.dest_name}"


def load_legs(rows: list[dict]) -> list[Leg]:
    """Legs from planned_drives rows (the road route is stored on the row when it is saved)."""
    out = []
    for r in rows:
        try:
            route = json.loads(r.get("route") or "{}")
        except ValueError:
            route = {}
        a, b = (r["from_lat"], r["from_lon"]), (r["to_lat"], r["to_lon"])
        an, bn = r.get("from_name") or "start", r.get("to_name") or "destination"

        def hr(s):
            try:
                h, m = (s or "").split(":")[:2]
                return int(h) + int(m) / 60
            except ValueError:
                return None
        for key, d, o, t, on, tn, dep in (("out", r["date"], a, b, an, bn, r.get("depart")),
                                          ("back", r.get("return_date") or r["date"], b, a, bn, an, r.get("return_depart"))):
            if key == "back" and not r.get("round_trip"):
                continue
            rt = route.get(key) or {}
            path = [tuple(p) for p in rt.get("path") or [o, t]]
            km = float(rt.get("km") or haversine_km(*o, *t) * 1.25)
            out.append(Leg(drive_id=r["id"], date=date.fromisoformat(d), origin=o, dest=t, origin_name=on,
                           dest_name=tn, path=path, km=km, hour=hr(dep), factor=float(rt.get("factor") or 1.0),
                           towing=bool(r.get("towing")), detour_km=float(r.get("detour_km") or 3.0)))
    return sorted(out, key=lambda l: (l.date, l.hour if l.hour is not None else 8.0))


DEFAULT_TOW_FACTOR = 1.2


def towing_model(profile: VehicleProfile, vset: dict) -> dict:
    """Towing consumption multiplier: your setting (default +20 %) blended toward what LubeLogger
    fill-ups tagged 'towing' actually show, trusting the measurement more as towing km accumulate."""
    manual = float(vset.get("_trailer_factor") or vset.get("towing_factor") or DEFAULT_TOW_FACTOR)
    learned = profile.towing_factor_learned
    if learned and 0.9 <= learned <= 2.5:
        w = min(1.0, profile.towing_km / 1000.0)
        factor = w * learned + (1 - w) * manual
        src = f"measured {learned * 100 - 100:+.0f}% over {profile.towing_km:.0f} km ({profile.towing_samples} fills), weight {w:.0%}"
    else:
        base = (f"estimated from the {vset['_trailer_name']} trailer profile" if vset.get("_trailer_factor") else
                "your estimate" if vset.get("towing_factor") else "default estimate")
        factor, src = manual, base + "; fill-ups logged while Towing is on (or tagged 'towing') will measure it"
    return {"factor": round(factor, 3), "manual_factor": manual, "trailer": vset.get("_trailer_name"),
            "learned_factor": round(learned, 3) if learned else None, "source": src,
            "measured_l_100km": round(profile.towing_consumption, 2) if profile.towing_consumption else None,
            "measured_km": round(profile.towing_km), "measured_fills": profile.towing_samples}


@dataclass
class Step:
    day: int
    date: date
    stage: str               # 'start' | 'en route'
    litres_used: float       # consumed after any fill at this step
    options: list[dict] = field(default_factory=list)
    trips: list[str] = field(default_factory=list)
    where: str = ""


def _f(s: dict, key: str, default: float) -> float:
    try:
        return float(s.get(key) or default)
    except ValueError:
        return default


def plan(db: DB, fc: Forecaster, profile: VehicleProfile, vset: dict, settings: dict,
         trip_rows: list[dict], discount_rows: list[dict], now: datetime | None = None,
         legs: list[Leg] | None = None, start_pos: tuple[float, float] | None = None,
         start_name: str | None = None) -> dict:
    tz = fc.tz
    now = now or datetime.now(tz)
    today = now.date()
    warnings: list[str] = []

    # ---- vehicle parameters ------------------------------------------------
    tank = float(vset.get("tank_litres") or 60)
    reserve = float(vset.get("reserve_litres") if vset.get("reserve_litres") is not None else tank * 0.12)
    fuels = [f.strip().upper() for f in (vset.get("fuels") or ("DL" if profile.is_diesel else "U91,E10")).split(",") if f.strip()]
    bonus = fuel_bonus(vset, fuels)   # c/L each fuel is worth to you (preferred fuels cost "less")
    cons = float(vset.get("consumption_override") or profile.consumption or vset.get("consumption_guess")
                 or (11.0 if profile.is_diesel else 9.0))
    warnings += profile.anomalies
    if not vset.get("consumption_override") and not profile.consumption:
        warnings.append(("Consumption not measured yet; using your typical figure" if vset.get("consumption_guess")
                         else "Consumption unknown from LubeLogger history; using a default") +
                        ". Log two full fills in LubeLogger to measure it.")
    km_day_hist = float(vset.get("km_per_day_override") or profile.km_per_day or 40.0)
    tow = towing_model(profile, vset)
    towing_now = bool(vset.get("towing"))
    cons_tow = cons * tow["factor"]
    level, level_basis = estimate_level(profile, tank, cons, km_day_hist,
                                        manual=vset if vset.get("level_at") else None, today=today,
                                        recent_consumption=cons_tow if towing_now else None,
                                        tow_consumption=cons_tow)
    if towing_now:
        level_basis += f"; towing since the last reading ({tow['factor'] * 100 - 100:+.0f}%)"

    home = db.home()
    if not home:
        return {"ok": False, "error": "Add a Home location in Settings → Locations first."}
    home_r = _f(settings, "home_radius_km", 8)
    market_r = _f(settings, "market_radius_km", 40)
    horizon = int(_f(settings, "horizon_days", 10))
    stop_penalty = _f(settings, "stop_penalty", 1.5)
    min_fill = _f(settings, "min_fill_litres", 15)
    road_factor = _f(settings, "road_factor", 1.25)
    max_age = _f(settings, "max_price_age_days", 4)
    d0, d1 = _f(settings, "drive_start_hour", 7), _f(settings, "drive_end_hour", 19)

    legs = [l for l in (legs or []) if l.date >= today]
    if legs:   # look far enough ahead to cover the last planned drive
        horizon = max(horizon, min(28, (legs[-1].date - today).days + 2))
    trips = load_trips(trip_rows, home, road_factor)
    regular_daily = sum(t.km_total * len(t.weekdays) for t in trips if t.kind == "regular") / 7
    background = max(0.0, km_day_hist - regular_daily)

    # ---- candidate stations ------------------------------------------------
    def stations_near_path(path, radius):
        rows = db.stations_in_bbox(bbox_around(path, radius), fuels, max_age, bonus)
        return [r for r in rows if point_polyline_km((r["lat"], r["lon"]), path) <= radius]

    home_opts = stations_near_path([home], home_r)
    trip_opts = {t.id: stations_near_path(t.path, t.detour_km) for t in trips if len(t.path) >= 2}
    all_opts = {(r["id"], r["fuel"]): r for r in home_opts}
    for rows in trip_opts.values():
        for r in rows:
            all_opts[(r["id"], r["fuel"])] = r
    if not all_opts:
        warnings.append("No current prices near home or your trips. Check providers are enabled and polling.")

    # ---- markets (one per state & fuel, stations near home) ----------------
    market_rows = db.stations_in_bbox(bbox_around([home], market_r), fuels, max_age * 3)
    by_market: dict[tuple[str, str], list[str]] = {}
    for r in market_rows:
        if haversine_km(home[0], home[1], r["lat"], r["lon"]) <= market_r:
            by_market.setdefault((r["state"], r["fuel"]), []).append(r["id"])
    markets: dict[tuple[str, str], MarketModel] = {}
    for (state, fuel), ids in by_market.items():
        markets[(state, fuel)] = fc.build_market(f"{state} within {market_r:.0f} km of home", fuel, ids,
                                                 drift_key=(state, fuel))
    sched = {(r["station_id"], r["fuel"], r["day"]): r["price"]
             for r in db.q("SELECT * FROM scheduled_prices WHERE day >= ?", (today.isoformat(),))}

    def market_for(r):
        if haversine_km(home[0], home[1], r["lat"], r["lon"]) > market_r:
            return None
        return markets.get((r["state"], r["fuel"]))

    # ---- discounts -----------------------------------------------------------
    discounts = [Discount.from_row(d) for d in discount_rows]

    # ---- steps ----------------------------------------------------------------
    usable = max(1.0, tank - reserve)
    near_cache: dict = {}

    def near(pt, label):
        k = (round(pt[0], 3), round(pt[1], 3))
        if k not in near_cache:
            near_cache[k] = stations_near_path([pt], home_r)
        return [{**r, "_where": label} for r in near_cache[k]]

    leg_rows = {}
    for i, l in enumerate(legs):
        geo_km = polyline_length_km(l.path) or l.km
        sc = l.km / geo_km if geo_km else 1.0
        leg_rows[i] = [{**r, "_along": locate_on_polyline((r["lat"], r["lon"]), l.path)[1] * sc}
                       for r in stations_near_path(l.path, l.detour_km)]

    def dedupe(rows):
        out = {}
        for r in rows:
            out.setdefault((r["id"], r["fuel"]), r)
        return list(out.values())

    base, base_name = (start_pos or home), (start_name or "home")
    steps: list[Step] = []
    for k in range(horizon):
        d = today + timedelta(days=k)
        base_c = cons_tow if towing_now else cons
        frac = 1.0
        if k == 0:
            frac = min(1.0, max(0.0, (d1 - (now.hour + now.minute / 60)) / max(1.0, d1 - d0)))
        day_legs = [(i, l) for i, l in enumerate(legs) if l.date == d]
        if day_legs:
            pending: list[dict] = []
            for i, l in day_legs:
                if haversine_km(*base, *l.origin) > 30:
                    warnings.append(f"The plan assumes the car gets to {l.origin_name} before {l.date:%a %d %b} "
                                    f"(it will be in {base_name}). Add that drive too if it's in this car.")
                    pending = []
                lc = cons_tow if l.towing else cons
                need = l.km * lc * l.factor / 100
                n = max(1, math.ceil(need / (0.2 * usable)))
                seg = l.km / n
                for j in range(n):
                    opts = [{**r, "_where": f"on the way to {l.dest_name}, ~{r['_along']:.0f} km in"}
                            for r in leg_rows[i] if (j - 0.5) * seg <= r["_along"] < (j + 0.5) * seg]
                    if j == 0:
                        opts = near(l.origin, f"in {l.origin_name}, before leaving") + pending + opts
                    steps.append(Step(k, d, "leave" if j == 0 else "en route", need / n, trips=[l.name],
                                      options=dedupe(opts), where=l.name))
                pending = [{**r, "_where": f"near {l.dest_name}"} for r in leg_rows[i] if r["_along"] >= (n - 0.5) * seg]
                base, base_name = l.dest, l.dest_name
            steps.append(Step(k, d, "arrive", background * base_c * frac / 200, trips=[],
                              options=dedupe(near(base, f"in {base_name}") + pending), where=f"in {base_name}"))
            continue
        at_home = haversine_km(*base, *home) <= market_r
        if not at_home:   # away: local driving only, stations near where the car is
            steps.append(Step(k, d, "start", background * base_c * frac / 100, trips=[],
                              options=near(base, f"in {base_name}"), where=f"in {base_name}"))
            continue
        todays = [t for t in trips if t.km_on(d) > 0]
        litres = (background * base_c + sum(t.km_on(d) * (cons_tow if (t.towing or towing_now) else cons)
                                            for t in todays)) / 100
        litres *= frac
        route_keys = {(r["id"], r["fuel"]) for t in todays for r in trip_opts.get(t.id, [])}
        home_keys = {(r["id"], r["fuel"]) for r in home_opts}
        if todays and route_keys:
            # enough en-route stops that each leg uses well under a usable tank
            n_route = max(1, math.ceil(litres / (0.6 * usable)) - 1)
            chunk = litres / (n_route + 1)
            names = [t.name for t in todays]
            steps.append(Step(k, d, "start", chunk, trips=names,
                              options=[all_opts[x] for x in home_keys | route_keys]))
            for _ in range(n_route):
                steps.append(Step(k, d, "en route", chunk, trips=names,
                                  options=[all_opts[x] for x in route_keys]))
        else:
            steps.append(Step(k, d, "start", litres, trips=[t.name for t in todays],
                              options=[all_opts[x] for x in home_keys]))

    # Price every option for its day; attach eligible discounts; prune to the useful ones.
    limited_ids: dict[int, float] = {}
    for st in steps:
        priced = []
        for r in st.options:
            p = fc.station_price(r, r["fuel"], st.day, market_for(r), sched)
            elig = [d for d in discounts if d.eligible(r, r["fuel"], st.date)]
            ref_cost, _ = best_fill_cost(p, 50, elig)
            priced.append({**r, "fprice": p, "elig": elig, "ref_cpl": ref_cost * 2})
            for d in elig:
                if d.limited:
                    limited_ids[d.id] = max(limited_ids.get(d.id, 0), d.saving(p, 50))
        priced.sort(key=lambda o: o["fprice"])
        keep = priced[:MAX_OPTIONS]
        keep += sorted([o for o in priced[MAX_OPTIONS:] if o["elig"]], key=lambda o: o["ref_cpl"])[:MAX_OPTIONS]
        st.options = keep

    tracked = [i for i, _ in sorted(limited_ids.items(), key=lambda kv: -kv[1])[:MAX_LIMITED]]
    bit = {did: 1 << n for n, did in enumerate(tracked)}
    # Limited discounts beyond the tracked ones are dropped (rare: >4 coupons all usable).
    for st in steps:
        for o in st.options:
            o["elig"] = [d for d in o["elig"] if not d.limited or d.id in bit]

    # ---- DP -------------------------------------------------------------------
    cum = [0.0]
    for st in steps:
        cum.append(cum[-1] + st.litres_used)
    total_use = cum[-1]
    max_units = int(math.ceil((total_use + tank) / UNIT)) + 1
    min_fill_u = max(1, int(math.ceil(min_fill / UNIT)))
    masks = 1 << len(tracked)

    # terminal price: typical effective c/L across the horizon (cheapest home-area option per day)
    daily_best = []
    for st in steps:
        if st.options:
            daily_best.append(min(o["ref_cpl"] for o in st.options))
    term_cpl = statistics.median(daily_best) if daily_best else 200.0

    def penalty(lvl):
        p = 0.0
        if lvl < reserve:
            p += (reserve - max(lvl, 0)) * RESERVE_PENALTY
        if lvl < 0:
            p += -lvl * EMPTY_PENALTY
        return p

    # best fill cost per step for (units, mask) -> (cost, option, used discounts)
    def fill_table(st: Step):
        table = {}
        for o in st.options:
            for u in range(min_fill_u, int(tank / UNIT) + 1):
                litres = u * UNIT
                for m in range(masks):
                    used_ids = frozenset(did for did, b in bit.items() if m & b)
                    cost, used = best_fill_cost(o["fprice"], litres, o["elig"], used_ids)
                    value = cost - litres * bonus.get(o["fuel"], 0.0) / 100   # what it's worth to you
                    key = (u, m)
                    if key not in table or value < table[key][0] - 1e-9:
                        table[key] = (value, o, used, cost)
        return table

    INF = float("inf")
    n = len(steps)
    # V[i][(b, m)] = min future cost from start of step i with b units bought so far and mask m
    V = [dict() for _ in range(n + 1)]
    choice = [dict() for _ in range(n)]
    # Coupons still unused at the end keep most of their value if they remain valid afterwards,
    # so the plan doesn't burn a big docket on a small top-up just because it's there.
    horizon_end = (today + timedelta(days=horizon)).isoformat()
    disc_by_id = {d.id: d for d in discounts}
    carry = {}
    for did, b_ in bit.items():
        d = disc_by_id[did]
        if not d.valid_until or d.valid_until > horizon_end:
            carry[b_] = 0.8 * d.saving(term_cpl, 0.7 * tank)
    for b in range(max_units + 1):
        left = level + b * UNIT - total_use
        for m in range(masks):
            unused = sum(v for b_, v in carry.items() if not m & b_)
            V[n][(b, m)] = -max(0.0, left) * term_cpl / 100 - unused
    tables = [fill_table(st) for st in steps]
    for i in range(n - 1, -1, -1):
        st = steps[i]
        for b in range(max_units + 1):
            lvl_start = level + b * UNIT - cum[i]
            for m in range(masks):
                # option: no fill
                after = lvl_start - st.litres_used
                nb = b
                best = V[i + 1].get((nb, m), INF) + penalty(after)
                best_c = None
                space_u = int(math.floor((tank - max(lvl_start, 0)) / UNIT + 1e-9))
                for u in range(min_fill_u, min(space_u, max_units - b) + 1):
                    ent = tables[i].get((u, m))
                    if not ent:
                        continue
                    value, o, used, cost = ent
                    nm = m
                    for d in used:
                        if d.id in bit:
                            nm |= bit[d.id]
                    lvl_after = lvl_start + u * UNIT - st.litres_used
                    v = value + stop_penalty + penalty(lvl_after) + V[i + 1].get((b + u, nm), INF)
                    if v < best - 1e-9:
                        best, best_c = v, (u, o, used, nm, cost)
                V[i][(b, m)] = best
                choice[i][(b, m)] = best_c

    # ---- reconstruct ---------------------------------------------------------
    fills, projection = [], []
    b, m = 0, 0
    lvl = level
    spend = 0.0
    for i, st in enumerate(steps):
        c = choice[i].get((b, m))
        if c:
            u, o, used, nm, cost = c
            litres = u * UNIT
            to_full = lvl + litres >= tank - UNIT
            fills.append({
                "day": st.day, "date": st.date.isoformat(), "stage": st.stage,
                "station_id": o["id"], "station": o["name"], "brand": o["brand"], "address": o["address"],
                "lat": o["lat"], "lon": o["lon"], "fuel": o["fuel"],
                "litres": round(tank - lvl, 1) if to_full else litres, "to_full": to_full,
                "price": round(o["fprice"], 1), "forecast": st.day > 0,
                "effective_cpl": round(100 * cost / litres, 1), "cost": round(cost, 2),
                "discounts": [d.name for d in used],
                "discount_ids": [d.id for d in used],
                "level_before": round(lvl, 1),
                "where": o.get("_where") or ("near home" if legs else ""), "drive": st.where if st.stage in ("leave", "en route") else "",
            })
            spend += cost
            lvl += litres
            b += u
            m = nm
        lvl -= st.litres_used
        projection.append({"date": st.date.isoformat(), "stage": st.stage, "level": round(lvl, 1),
                           "used": round(st.litres_used, 1), "trips": st.trips, "where": st.where})
        if lvl < reserve and not any(w.startswith("Fuel would drop below") for w in warnings):
            warnings.append(f"Fuel would drop below the {reserve:.0f} L reserve from {st.date:%a %d %b} "
                            f"({'no stations with current prices nearby or on the route' if not st.options else 'check trips and tank size'}).")
    warnings = list(dict.fromkeys(warnings))

    # ---- naive baseline: fill to full at the median nearby price when below reserve + 1 day ----
    naive = 0.0
    lvl_n = level
    for st in steps:
        need = st.litres_used
        if lvl_n - need < reserve + need and st.options:
            med = statistics.median(o["fprice"] for o in st.options)
            naive += (tank - lvl_n) * med / 100
            lvl_n = tank
        lvl_n -= need
    naive -= max(0, lvl_n) * term_cpl / 100
    optimal = spend - max(0, lvl) * term_cpl / 100 - sum(v for b_, v in carry.items() if not m & b_)
    naive -= sum(carry.values())

    # ---- today's view ----------------------------------------------------------
    fill_now = next((f for f in fills if f["day"] == 0), None)
    nxt = fills[0] if fills else None
    if fill_now:
        headline = (f"Fill {'to full (~' + str(round(fill_now['litres'])) + ' L)' if fill_now['to_full'] else str(round(fill_now['litres'])) + ' L'}"
                    f" today at {fill_now['station']}"
                    + (f" ({fill_now['where']})" if fill_now["drive"] else "") + f": {fill_now['price']} c/L"
                    + (f", {fill_now['effective_cpl']} c/L after {', '.join(fill_now['discounts'])}" if fill_now['discounts'] else ""))
        action = "fill"
    elif nxt:
        when = "tomorrow" if nxt["day"] == 1 else f"{datetime.fromisoformat(nxt['date']):%A %d %b}"
        headline = (f"No need to fill today. Best next fill: {when} at {nxt['station']} "
                    + (f"({nxt['where']}) " if nxt["drive"] else "")
                    + f"(~{nxt['price']} c/L forecast" + (f", {nxt['effective_cpl']} after discounts" if nxt['discounts'] else "") + ")")
        action = "wait"
    else:
        headline = f"No fill needed in the next {horizon} days."
        action = "wait"

    first = steps[0] if steps else None
    today_list = []
    if first:
        litres_ref = max(min_fill, round(tank - level))
        for o in sorted(first.options, key=lambda o: o["fprice"]):
            cost, used = best_fill_cost(o["fprice"], litres_ref, o["elig"])
            today_list.append({"station_id": o["id"], "station": o["name"], "brand": o["brand"],
                               "address": o["address"], "fuel": o["fuel"], "price": o["fprice"],
                               "effective_cpl": round(100 * cost / litres_ref, 1),
                               "value_cpl": round(100 * cost / litres_ref - bonus.get(o["fuel"], 0.0), 1),
                               "discounts": [d.name for d in used],
                               "km_from_home": round(haversine_km(home[0], home[1], o["lat"], o["lon"]), 1),
                               "updated": o.get("reported_at")})
        today_list.sort(key=lambda x: (x["value_cpl"], x["effective_cpl"]))

    return {
        "ok": True,
        "generated_at": now.isoformat(timespec="seconds"),
        "vehicle": {"id": profile.id, "name": profile.name, "fuels": fuels, "fuel_extra": fuel_extra(vset, fuels),
                    "fuel_bonus": bonus, "tank_litres": tank,
                    "reserve_litres": reserve, "consumption_l_100km": round(cons, 2),
                    "consumption_samples": profile.consumption_samples,
                    "km_per_day": round(km_day_hist, 1), "background_km_per_day": round(background, 1),
                    "odometer": profile.odometer,
                    "level_litres": round(level, 1), "level_pct": round(100 * level / tank),
                    "level_basis": level_basis,
                    "range_km": round(max(0, level - reserve) / (cons_tow if towing_now else cons) * 100),
                    "towing": towing_now, **{"towing_" + k: v for k, v in tow.items()}},
        "action": action,
        "headline": headline,
        "fills": fills,
        "projection": projection,
        "estimated_saving": round(naive - optimal, 2),
        "markets": [m.summary() for m in markets.values()],
        "cheapest_now": today_list[:15],
        "trips": [{"id": t.id, "name": t.name, "kind": t.kind, "km": round(t.km_total, 1),
                   "stations_on_route": len(trip_opts.get(t.id, []))} for t in trips],
        "drives": [{"drive_id": l.drive_id, "date": l.date.isoformat(), "name": l.name, "km": round(l.km),
                    "litres": round(l.km * (cons_tow if l.towing else cons) * l.factor / 100, 1),
                    "stations_on_route": len(leg_rows[i])} for i, l in enumerate(legs)],
        "horizon_days": horizon,
        "warnings": warnings,
    }
