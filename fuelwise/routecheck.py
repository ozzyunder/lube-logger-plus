"""One-off "I'm driving A -> B with N km of range: where do I stop?" analysis along a saved pair."""
from __future__ import annotations

from datetime import date

from .db import DB
from .discounts import Discount, best_fill_cost
from .geo import bbox_around, locate_on_polyline, polyline_length_km


def route_check(db: DB, path: list[tuple[float, float]], road_km: float | None, fuels: list[str],
                range_km: float, litres: float, discount_rows: list[dict], detour_km: float = 1.5,
                road_factor: float = 1.25, max_age_days: float = 4, safety_km: float | None = None,
                today: date | None = None, prefer: dict | float = 2.0) -> dict:
    today = today or date.today()
    straight = polyline_length_km(path)
    # scale geometric distance along the path to road km (1.0 when the path is real road geometry)
    scale = (road_km / straight) if road_km and straight else road_factor
    total = straight * scale
    safety = safety_km if safety_km is not None else max(10.0, 0.15 * range_km)
    reach = max(0.0, range_km - safety)
    discounts = [Discount.from_row(d) for d in discount_rows]

    stations = {}
    for r in db.stations_in_bbox(bbox_around(path, detour_km), fuels, max_age_days, prefer):
        off, along = locate_on_polyline((r["lat"], r["lon"]), path)
        if off > detour_km:
            continue
        elig = [d for d in discounts if d.eligible(r, r["fuel"], today)]
        cost, used = best_fill_cost(r["price"], litres, elig)
        item = {"station_id": r["id"], "station": r["name"], "brand": r["brand"], "address": r["address"],
                "lat": r["lat"], "lon": r["lon"], "fuel": r["fuel"], "price": r["price"],
                "effective_cpl": round(100 * cost / litres, 1), "discounts": [d.name for d in used],
                "value_cpl": round(100 * cost / litres - (prefer.get(r["fuel"], 0.0) if isinstance(prefer, dict) else 0), 1),
                "km": round(along * scale, 1), "off_route_km": round(off, 1), "updated": r.get("reported_at"),
                "reachable": along * scale <= reach}
        key = r["id"]
        # one row per station: keep the preferred (first-listed) fuel if several are acceptable
        if key not in stations or (item["value_cpl"], fuels.index(item["fuel"])) < (
                stations[key]["value_cpl"], fuels.index(stations[key]["fuel"])):
            stations[key] = item
    rows = sorted(stations.values(), key=lambda x: x["km"])

    reachable = [r for r in rows if r["reachable"]]
    best = min(reachable, key=lambda r: (r["value_cpl"], -r["km"])) if reachable else None
    # Gaps: long stretches without fuel. Flag the last station before each big gap.
    gaps = []
    marks = [0.0] + [r["km"] for r in rows] + [total]
    for i in range(len(marks) - 1):
        g = marks[i + 1] - marks[i]
        if g >= 40:
            gaps.append({"from_km": round(marks[i], 1), "to_km": round(marks[i + 1], 1), "length_km": round(g, 1),
                         "last_station_before": rows[i - 1]["station"] if i > 0 else None})
    later = [r for r in rows if not r["reachable"]]
    cheapest_later = min(later, key=lambda r: r["value_cpl"]) if later else None
    if best:
        msg = f"Stop at {best['station']} (~{best['km']:.0f} km): {best['price']} c/L"
        if best["discounts"]:
            msg += f", {best['effective_cpl']} after {', '.join(best['discounts'])}"
        if cheapest_later and cheapest_later["value_cpl"] < best["value_cpl"] - 3:
            msg += (f". Cheaper at {cheapest_later['station']} ({cheapest_later['effective_cpl']}) at "
                    f"{cheapest_later['km']:.0f} km, but that's past your safe range, so just buy enough to get there.")
        elif cheapest_later is None or cheapest_later["effective_cpl"] > best["effective_cpl"]:
            msg += ". Prices further on are higher, so fill up."
    elif range_km >= total:
        msg = "You can make it without stopping."
    else:
        msg = "No station on this route within your safe range. Detour to the nearest station now."
    return {"route_km": round(total, 1), "range_km": range_km, "safe_range_km": round(reach, 1),
            "recommendation": msg, "best": best, "stations": rows, "gaps": gaps,
            "cheapest_beyond_range": cheapest_later}
