"""Fuel use along a road from simple vehicle physics: rolling resistance, air drag, climbing and
speeding up again after slowing down, plus engine idle/accessory load.

Energy at the wheels for a short piece of road of length d (m) at speed v (m/s), rising dh (m):

    E = (Crr·m·g + ½·ρ·CdA·v²)·d + m·g·dh + ½·m·(v² − v_before²)⁺

Negative E (coasting downhill) costs nothing but gives nothing back: diesel engines cut fuel
on overrun and the brakes take the rest. Fuel = E / (engine efficiency × fuel energy) plus idle
fuel for the time taken.

The absolute numbers are then calibrated: a reference mix of driving (half highway at 100 km/h,
half town at 50 km/h with stops) for the vehicle alone must come out at the vehicle's measured
L/100km from LubeLogger. What the physics adds is the *difference* between roads: a flat
highway against hills, town or a heavy, boxy trailer.
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass

G = 9.81
RHO = 1.2                     # air density kg/m³
# (MJ per litre, brake efficiency incl. drivetrain, idle L/h, engine friction L/h while driving)
# The last term is the Willans-line offset: an engine burns fuel just turning over, so slow
# driving costs more per km than the wheel energy alone suggests.
FUEL = {
    "diesel": (38.6, 0.27, 0.8, 2.0),
    "petrol": (34.2, 0.23, 0.9, 2.2),
}
URBAN_KMH = 65                # below this, assume intersections/lights cause stops
URBAN_STOPS_PER_KM = 1.5
MANEUVER_KMH = {"turn": 20, "end of road": 10, "roundabout": 30, "rotary": 30, "roundabout turn": 25,
                "exit roundabout": 30, "fork": None, "merge": None, "on ramp": None, "off ramp": 50,
                "new name": None, "continue": None, "depart": 0, "arrive": 0, "notification": None}

DEFAULT_VEHICLE = {"mass_kg": 2600.0, "drag_area_m2": 1.05, "crr": 0.011, "height_m": 1.85}

# Trailer kinds: drag coefficient of the part of the trailer the car doesn't shield, how much of
# the shielded part still adds drag (gap + wake), and air passing through (cages, frames).
TRAILER_KINDS = {
    "enclosed": {"label": "Enclosed / van / cargo", "cd": 0.40, "shielded": 0.30, "porous": 1.0},
    "caravan": {"label": "Caravan / camper", "cd": 0.40, "shielded": 0.30, "porous": 1.0},
    "box": {"label": "Open box trailer", "cd": 0.35, "shielded": 0.20, "porous": 1.0},
    "cage": {"label": "Box trailer with cage", "cd": 0.35, "shielded": 0.25, "porous": 0.6},
    "boat": {"label": "Boat", "cd": 0.35, "shielded": 0.25, "porous": 1.0},
    "flatbed": {"label": "Flatbed / car trailer", "cd": 0.30, "shielded": 0.15, "porous": 1.0},
    "other": {"label": "Other", "cd": 0.35, "shielded": 0.25, "porous": 1.0},
}


def trailer_drag_area(kind: str, width_m: float, height_m: float, vehicle_height_m: float = 1.85) -> float:
    """Extra drag area (Cd·A, m²) a trailer adds behind the vehicle."""
    k = TRAILER_KINDS.get(kind or "other", TRAILER_KINDS["other"])
    w, h = max(0.0, width_m or 0.0), max(0.0, height_m or 0.0)
    above = w * max(0.0, h - vehicle_height_m)          # sticks up into clean air
    behind = w * min(h, vehicle_height_m)                # mostly in the vehicle's wake
    return round(k["cd"] * k["porous"] * (above + k["shielded"] * behind), 3)


@dataclass
class Rig:
    mass_kg: float
    drag_area_m2: float
    crr: float
    fuel: str = "diesel"

    @staticmethod
    def build(vset: dict, trailer: dict | None = None, fuel: str = "diesel") -> "Rig":
        m = float(vset.get("mass_kg") or DEFAULT_VEHICLE["mass_kg"])
        cda = float(vset.get("drag_area_m2") or DEFAULT_VEHICLE["drag_area_m2"])
        crr_m = DEFAULT_VEHICLE["crr"] * m
        if trailer:
            tm = float(trailer.get("mass_kg") or 0)
            tcda = trailer.get("drag_area_m2")
            if tcda is None:
                tcda = trailer_drag_area(trailer.get("kind"), trailer.get("width_m") or 1.8,
                                         trailer.get("height_m") or 1.5, DEFAULT_VEHICLE["height_m"])
            m += tm
            cda += float(tcda)
            crr_m += 0.012 * tm
        return Rig(m, cda, crr_m / m if m else DEFAULT_VEHICLE["crr"], fuel)


def piece_fuel(rig: Rig, d_m: float, v: float, dh_m: float, v_before: float, stops: float = 0.0) -> float:
    """Litres (before calibration) for one piece of road. `stops`: extra full stops on it."""
    mj_l, eta, idle_lph, move_lph = FUEL.get(rig.fuel, FUEL["diesel"])
    v = max(1.0, v)
    e = (rig.crr * rig.mass_kg * G + 0.5 * RHO * rig.drag_area_m2 * v * v) * d_m + rig.mass_kg * G * dh_m
    if v > v_before:
        e += 0.5 * rig.mass_kg * (v * v - v_before * v_before)
    e += stops * 0.5 * rig.mass_kg * v * v
    e = max(0.0, e)
    # driving time at engine-friction rate, plus ~20 s idling at each stop
    return e / (eta * mj_l * 1e6) + move_lph * d_m / v / 3600 + idle_lph * stops * 20 / 3600


def reference_l_100km(rig: Rig) -> float:
    """L/100km over the calibration mix: 50 km at 100 km/h flat, 50 km of town at 50 km/h."""
    hw = piece_fuel(rig, 50_000, 100 / 3.6, 0, 100 / 3.6)
    town = piece_fuel(rig, 50_000, 50 / 3.6, 0, 50 / 3.6, stops=50 * URBAN_STOPS_PER_KM)
    return (hw + town) / 100 * 100


@dataclass
class FuelCurve:
    km: list[float]            # piece boundaries, road km from the start
    litres: list[float]        # cumulative litres used at each boundary
    climb_m: float = 0.0
    descent_m: float = 0.0
    climb_litres: float = 0.0  # fuel spent lifting the vehicle
    flat_l_100km: float = 0.0  # the vehicle's calibrated flat-rate figure, for comparison
    elevation_ok: bool = True

    def used(self, km_a: float, km_b: float) -> float:
        return max(0.0, self.at(km_b) - self.at(km_a))

    def at(self, km: float) -> float:
        if not self.km:
            return 0.0
        if km <= self.km[0]:
            return self.litres[0]
        if km >= self.km[-1]:
            # beyond the end: extend at the average rate
            rate = self.litres[-1] / self.km[-1] if self.km[-1] else 0.0
            return self.litres[-1] + (km - self.km[-1]) * rate
        i = bisect.bisect_right(self.km, km) - 1
        k0, k1 = self.km[i], self.km[i + 1]
        t = (km - k0) / (k1 - k0) if k1 > k0 else 0.0
        return self.litres[i] + t * (self.litres[i + 1] - self.litres[i])

    def compact(self, step_km: float = 0.5) -> list[list[float]]:
        """[[km, litres], ...] every step_km for the browser."""
        if not self.km:
            return []
        out, k = [], 0.0
        while k < self.km[-1]:
            out.append([round(k, 2), round(self.at(k), 2)])
            k += step_km
        out.append([round(self.km[-1], 2), round(self.litres[-1], 2)])
        return out


def smooth(vals: list[float | None], window: int = 3) -> list[float | None]:
    """Median of 3 then a moving average: removes single-pixel spikes (bridges, cuttings)."""
    n = len(vals)
    med: list[float | None] = []
    for i in range(n):
        w = [v for v in vals[max(0, i - 1):i + 2] if v is not None]
        med.append(sorted(w)[len(w) // 2] if w else None)
    out: list[float | None] = []
    for i in range(n):
        w = [v for v in med[max(0, i - window // 2):i + window // 2 + 1] if v is not None]
        out.append(sum(w) / len(w) if w else None)
    return out


def fuel_curve(pieces: list[dict], rig: Rig, calib: float, maneuvers: list[tuple[float, str]] | None = None
               ) -> FuelCurve:
    """pieces: [{"km": start km, "d": metres, "v": m/s, "h0": m|None, "h1": m|None}] in order.
    maneuvers: [(km, OSRM maneuver type)] where the driver slows down. `calib` scales the physics
    to the vehicle's measured consumption."""
    mans = sorted((k, MANEUVER_KMH.get(t)) for k, t in (maneuvers or []) if MANEUVER_KMH.get(t) is not None)
    mi = 0
    kms, lit = [pieces[0]["km"] if pieces else 0.0], [0.0]
    v_prev, total, climb, desc, climb_l = 0.0, 0.0, 0.0, 0.0, 0.0
    have_h = any(p.get("h0") is not None for p in pieces)
    mj_l, eta, _, _ = FUEL.get(rig.fuel, FUEL["diesel"])
    for p in pieces:
        d, v = p["d"], p["v"]
        end_km = p["km"] + d / 1000
        # slow down for any manoeuvre inside this piece
        while mi < len(mans) and mans[mi][0] < end_km:
            v_prev = min(v_prev, mans[mi][1] / 3.6)
            mi += 1
        dh = (p["h1"] - p["h0"]) if p.get("h0") is not None and p.get("h1") is not None else 0.0
        stops = d / 1000 * URBAN_STOPS_PER_KM if p.get("v_road", v) * 3.6 < URBAN_KMH else 0.0
        f = piece_fuel(rig, d, v, dh, v_prev, stops) * calib
        total += f
        if dh > 0:
            climb += dh
            climb_l += rig.mass_kg * G * dh / (eta * mj_l * 1e6) * calib
        else:
            desc -= dh
        kms.append(end_km)
        lit.append(total)
        v_prev = v
    return FuelCurve(kms, lit, round(climb), round(desc), round(climb_l, 2), elevation_ok=have_h)


def towing_drops(trailer: dict | None) -> tuple[float, float]:
    """(km/h below the limit on hilly road, km/h below on the steepest climbs) when towing this trailer.
    Set on the trailer; otherwise guessed from its mass (heavy trailers crawl up hills)."""
    if trailer and trailer.get("hill_drop_kmh") is not None and trailer.get("steep_drop_kmh") is not None:
        return float(trailer["hill_drop_kmh"]), float(trailer["steep_drop_kmh"])
    m = float((trailer or {}).get("mass_kg") or 1500)
    hill, steep = (15.0, 40.0) if m >= 1000 else (5.0, 20.0) if m >= 500 else (0.0, 10.0)
    if trailer and trailer.get("hill_drop_kmh") is not None:
        hill = float(trailer["hill_drop_kmh"])
    if trailer and trailer.get("steep_drop_kmh") is not None:
        steep = float(trailer["steep_drop_kmh"])
    return hill, max(hill, steep)


HILLY_GRADE = 0.025      # mean |grade| over ~2 km above this = "not fairly flat"
STEEP_FROM, STEEP_FULL = 0.04, 0.08   # uphill grade over ~1 km: slowing grows from hill to steep drop
TOW_SLOW_ABOVE_KMH = 60  # below this the limit, not the hill, sets the pace


def grades(pieces: list[dict]) -> list[tuple[float, float]]:
    """Per piece: (uphill grade over ~1 km around it, mean |grade| over ~2 km = how hilly). Fractions."""
    n = len(pieces)
    g = [((p["h1"] - p["h0"]) / p["d"]) if p.get("h0") is not None and p.get("h1") is not None and p["d"] > 0 else 0.0
         for p in pieces]
    cd, ch, ca = [0.0], [0.0], [0.0]
    for p, gi in zip(pieces, g):
        cd.append(cd[-1] + p["d"])
        ch.append(ch[-1] + gi * p["d"])
        ca.append(ca[-1] + abs(gi) * p["d"])
    out, lo, hi = [], 0, 0
    for i, p in enumerate(pieces):
        mid = cd[i] + p["d"] / 2
        while cd[lo + 1] < mid - 1000:
            lo += 1
        while hi < n - 1 and cd[hi + 1] < mid + 1000:
            hi += 1
        hilly = (ca[hi + 1] - ca[lo]) / ((cd[hi + 1] - cd[lo]) or 1.0)
        a, b = max(0, i - 2), min(n, i + 3)
        up = (ch[b] - ch[a]) / ((cd[b] - cd[a]) or 1.0)
        out.append((up, hilly))
    return out


def towing_speeds(pieces: list[dict], hill_drop_kmh: float, steep_drop_kmh: float) -> tuple[list[dict], list[float]]:
    """Slow the pieces down where a loaded trailer can't hold the limit: `hill_drop` below on hilly road,
    up to `steep_drop` below on long steep climbs (e.g. 70 in a 110 zone). Returns (new pieces,
    cumulative extra seconds at each piece boundary, same layout as FuelCurve.km)."""
    n = len(pieces)
    if not n or not any(p.get("h0") is not None for p in pieces):
        return pieces, [0.0] * (n + 1)
    out, extra, acc = [], [0.0], 0.0
    for p, (up, hilly) in zip(pieces, grades(pieces)):
        v_kmh = p["v"] * 3.6
        # the driver slows relative to the posted limit when it's known, else to the road's normal speed
        base = p["limit"] if p.get("limit") and p["limit"] >= v_kmh - 5 else v_kmh
        drop = 0.0
        if v_kmh > TOW_SLOW_ABOVE_KMH:
            if up >= STEEP_FROM:
                t = min(1.0, (up - STEEP_FROM) / (STEEP_FULL - STEEP_FROM))
                drop = hill_drop_kmh + t * (steep_drop_kmh - hill_drop_kmh)
            elif hilly >= HILLY_GRADE or up <= -STEEP_FROM:
                drop = hill_drop_kmh
        v_new = max(TOW_SLOW_ABOVE_KMH - 10, base - drop) / 3.6 if drop else p["v"]
        v_new = min(p["v"], v_new)
        acc += p["d"] / v_new - p["d"] / p["v"] if p["v"] > 0 else 0.0
        out.append({**p, "v": v_new, "v_road": p["v"]})   # v_road: still open road, not town stops
        extra.append(acc)
    return out, extra


def speed_profile(pieces: list[dict], model: list[dict] | None = None, step_km: float = 0.5) -> list[list[float]]:
    """[[km, road km/h (OSRM), predicted km/h, uphill %, hilliness %, posted limit], ...] about every step_km, for the
    navigator to log next to the GPS speed it actually sees."""
    model = model or pieces
    gr = grades(pieces) if any(p.get("h0") is not None for p in pieces) else [(0.0, 0.0)] * len(pieces)
    out, next_km = [], 0.0
    for p, m, (up, hilly) in zip(pieces, model, gr):
        if p["km"] + p["d"] / 1000 >= next_km:
            out.append([round(p["km"], 2), round(p["v"] * 3.6), round(m["v"] * 3.6), round(100 * up, 1), round(100 * hilly, 1),
                        p.get("limit")])
            next_km = p["km"] + step_km
    return out


def pieces_from_osrm(coords: list[list[float]], seg_dist: list[float], seg_dur: list[float],
                     heights: list[float | None] | None = None, piece_m: float = 200.0) -> tuple[list[dict], list[int]]:
    """Group OSRM's per-segment annotations into ~piece_m pieces. Returns (pieces, boundary coord
    indices); pass heights for those boundary coordinates (see boundary_points) to fill h0/h1."""
    pieces, bounds = [], [0]
    acc_d = acc_t = 0.0
    km = 0.0
    for i, (d, t) in enumerate(zip(seg_dist, seg_dur)):
        acc_d += d
        acc_t += t
        last = i == len(seg_dist) - 1
        if acc_d >= piece_m or (last and acc_d > 0):
            v = acc_d / acc_t if acc_t > 0 else 13.9
            pieces.append({"km": km, "d": acc_d, "v": min(v, 40.0)})
            km += acc_d / 1000
            bounds.append(i + 1)
            acc_d = acc_t = 0.0
    if heights is not None:
        for j, p in enumerate(pieces):
            p["h0"], p["h1"] = heights[j], heights[j + 1]
    return pieces, bounds
