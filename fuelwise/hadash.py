"""Home Assistant overview: fuel level and range per vehicle, petrol and diesel prices near home and on
today's trips, price outlook, upcoming bills (registration, insurance...) and service reminders.

app.py gathers the data (`overview`); this module turns it into plain numbers and HA sensor states, so it
can be tested without a server. Fuelwise pushes the sensors with HA's REST API every few minutes.
"""
from __future__ import annotations

import re
import statistics
from datetime import date

from .geo import haversine_km, point_polyline_km

# What "petrol" and "diesel" mean on the dashboard: the common grade of each.
PRICE_KINDS = [("diesel", "Diesel", "DL"), ("petrol", "Petrol", "U91")]
SERVICE_SOON_DAYS = 30
SERVICE_SOON_KM = 1000
BILLS_DAYS = 60


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")
    return s or "vehicle"


def vehicle_slugs(vehicles: list[dict]) -> dict[int, str]:
    """Short entity names per vehicle: the model ('prado'), made unique with the id if two match."""
    base = {int(v["id"]): slug(str(v.get("model") or v.get("make") or f"vehicle {v['id']}")) for v in vehicles}
    counts: dict[str, int] = {}
    for s in base.values():
        counts[s] = counts.get(s, 0) + 1
    return {vid: (s if counts[s] == 1 else f"{s}_{vid}") for vid, s in base.items()}


def station_view(r: dict, home: tuple[float, float] | None = None) -> dict:
    out = {"station": r["name"], "brand": r.get("brand"), "address": r.get("address"), "price": round(r["price"], 1),
           "fuel": r["fuel"], "updated": r.get("reported_at"), "latitude": r["lat"], "longitude": r["lon"]}
    if home:
        out["km"] = round(haversine_km(home[0], home[1], r["lat"], r["lon"]), 1)
    return out


def nearby_prices(rows: list[dict], home: tuple[float, float], radius_km: float) -> dict:
    """Median and cheapest current price within radius_km of home (rows: current prices for one fuel)."""
    near = [r for r in rows if haversine_km(home[0], home[1], r["lat"], r["lon"]) <= radius_km]
    if not near:
        return {"count": 0, "radius_km": radius_km}
    prices = [r["price"] for r in near]
    best = min(near, key=lambda r: (r["price"], haversine_km(home[0], home[1], r["lat"], r["lon"])))
    return {"count": len(near), "radius_km": radius_km, "average": round(statistics.median(prices), 1),
            "mean": round(statistics.fmean(prices), 1), "min": round(min(prices), 1), "max": round(max(prices), 1),
            "best": station_view(best, home)}


def route_prices(rows: list[dict], trips: list, day: date, home: tuple[float, float] | None) -> dict:
    """Cheapest station within each of today's trips' detour distance (trips: planner.Trip)."""
    todays = [t for t in trips if t.days(day) and len(t.path) >= 2]
    if not todays:
        return {"trips": [], "count": 0}
    seen, cands = set(), []
    for r in rows:
        for t in todays:
            if point_polyline_km((r["lat"], r["lon"]), t.path) <= t.detour_km:
                if r["id"] not in seen:
                    seen.add(r["id"])
                    cands.append((r, t.name))
                break
    out = {"trips": [t.name for t in todays], "count": len(cands)}
    if cands:
        r, trip = min(cands, key=lambda c: c[0]["price"])
        out["best"] = {**station_view(r, home), "trip": trip}
        out["average"] = round(statistics.median(c[0]["price"] for c in cands), 1)
    return out


def outlook(market: dict | None, wholesale: dict | None) -> dict:
    """Expected change over the next week, from the local price model (cycles, weekdays) when it has history,
    otherwise from the wholesale (terminal gate) trend."""
    out: dict = {"change_7d": None, "direction": "unknown", "confidence": "low", "basis": None, "text": ""}
    fc = (market or {}).get("forecast_median") or []
    today = (market or {}).get("today_median")
    if today is not None and len(fc) > 1 and (market or {}).get("history_days", 0) >= 14:
        k = min(7, len(fc) - 1)
        out.update(change_7d=round(fc[k] - today, 1), confidence=market.get("confidence") or "low",
                   basis=f"local prices ({market.get('model')})", forecast=fc[:8], today=today)
        lo = min(range(len(fc[:8])), key=lambda i: fc[i])
        out["cheapest_in_days"] = lo
        if market.get("model") == "cycle" and market.get("next_rise_in_days") is not None:
            out["next_rise_in_days"] = market["next_rise_in_days"]
    elif wholesale and wholesale.get("ok") and wholesale.get("pump_next_7d") is not None:
        out.update(change_7d=round(wholesale["pump_next_7d"], 1), confidence=wholesale.get("confidence") or "low",
                   basis=f"wholesale trend ({wholesale.get('city')})")
    if wholesale and wholesale.get("ok"):
        out["wholesale_cpl"] = wholesale.get("tgp")
        out["wholesale_change_7d"] = wholesale.get("pump_next_7d")
    ch = out["change_7d"]
    if ch is None:
        out["text"] = "Not enough price history yet."
        return out
    out["direction"] = "rising" if ch >= 1.5 else "falling" if ch <= -1.5 else "steady"
    word = {"rising": f"up about {ch:.0f} c/L", "falling": f"down about {-ch:.0f} c/L",
            "steady": "about the same"}[out["direction"]]
    t = f"Expected {word} over the next week ({out['confidence']} confidence, {out['basis']})."
    if out.get("next_rise_in_days") is not None:
        n = out["next_rise_in_days"]
        t += " Price cycle: restoration expected " + ("today." if n <= 0 else f"in {n} day{'s' if n != 1 else ''}.")
    elif out.get("cheapest_in_days"):
        t += f" Cheapest in about {out['cheapest_in_days']} days."
    out["text"] = t
    return out


def _n(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _d(v) -> date | None:
    s = str(v or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            from datetime import datetime
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None


def service_items(reminders: list[dict], vehicle: str, odometer: float | None, today: date,
                  date_fmt: str = "%d/%m/%Y") -> list[dict]:
    """LubeLogger reminders (service, parts) for one vehicle, with days/km to go and a `soon` flag."""
    out = []
    for r in reminders:
        urg = str(r.get("urgency") or "")
        due = None
        s = str(r.get("dueDate") or "").strip()
        if s:
            try:
                from datetime import datetime
                due = datetime.strptime(s[:10], date_fmt).date()
            except ValueError:
                due = _d(s)
        due_odo = _n(r.get("dueOdometer"))
        days = (due - today).days if due else None
        km = round(due_odo - odometer) if due_odo and odometer else None
        metric = str(r.get("metric") or "")
        if metric == "Date":
            km = None
        elif metric == "Odometer":
            days = None
        soon = urg in ("Urgent", "VeryUrgent", "PastDue") or (days is not None and days <= SERVICE_SOON_DAYS) \
            or (km is not None and km <= SERVICE_SOON_KM)
        out.append({"vehicle": vehicle, "item": r.get("description") or "Reminder", "urgency": urg or None,
                    "due_date": due.isoformat() if due else None, "days_left": days,
                    "due_odometer": round(due_odo) if due_odo else None, "km_left": km,
                    "overdue": urg == "PastDue" or (days is not None and days < 0) or (km is not None and km < 0),
                    "soon": soon, "notes": r.get("notes") or None})
    rank = {"PastDue": 0, "VeryUrgent": 1, "Urgent": 2}
    return sorted(out, key=lambda x: (rank.get(x["urgency"] or "", 3),
                                      x["days_left"] if x["days_left"] is not None else 10 ** 6))


def _due_text(x: dict) -> str:
    parts = []
    if x.get("days_left") is not None:
        d = x["days_left"]
        parts.append(f"{-d} days overdue" if d < 0 else "today" if d == 0 else f"in {d} days")
    if x.get("km_left") is not None:
        k = x["km_left"]
        parts.append(f"{-k:,} km overdue" if k < 0 else f"in {k:,} km")
    return " / ".join(parts)


def sensors(ov: dict) -> list[tuple[str, object, dict]]:
    """(entity_id, state, attributes) for every Fuelwise sensor in Home Assistant."""
    src = {"attribution": "Fuelwise"}
    out: list[tuple[str, object, dict]] = []
    for v in ov.get("vehicles", []):
        s, name = v["slug"], v["short_name"]
        base = f"sensor.fuelwise_{s}"
        if not v.get("ok"):
            out.append((f"{base}_advice", "unavailable", {**src, "friendly_name": f"{name} refuel advice",
                                                          "icon": "mdi:gas-station-off", "error": v.get("error")}))
            continue
        out.append((f"{base}_fuel_level", v["level_pct"], {
            **src, "friendly_name": f"{name} fuel level", "unit_of_measurement": "%", "state_class": "measurement",
            "icon": "mdi:gauge", "litres": v["level_litres"], "tank_litres": v["tank_litres"],
            "source": v.get("level_source"), "vehicle": v.get("name")}))
        out.append((f"{base}_fuel", v["level_litres"], {
            **src, "friendly_name": f"{name} fuel", "unit_of_measurement": "L", "device_class": "volume_storage",
            "state_class": "measurement", "icon": "mdi:fuel"}))
        out.append((f"{base}_range", v["range_km"], {
            **src, "friendly_name": f"{name} range", "unit_of_measurement": "km", "device_class": "distance",
            "state_class": "measurement", "icon": "mdi:map-marker-distance", "reserve_litres": v.get("reserve_litres")}))
        nf = v.get("next_fill") or {}
        out.append((f"{base}_advice", {"fill_now": "Fill now", "wait": "Wait"}.get(v["action"], v["action"]), {
            **src, "friendly_name": f"{name} refuel advice", "icon": "mdi:gas-station",
            "headline": v["headline"], "next_fill_date": nf.get("date"), "next_fill_station": nf.get("station"),
            "next_fill_litres": nf.get("litres"), "next_fill_price": nf.get("price"),
            "estimated_saving": v.get("estimated_saving"), "warnings": v.get("warnings", [])}))
    for kind, label, _fuel in PRICE_KINDS:
        p = ov.get("prices", {}).get(kind) or {}
        near, route, look = p.get("nearby") or {}, p.get("route") or {}, p.get("outlook") or {}
        unit = {"unit_of_measurement": "c/L", "state_class": "measurement"}
        out.append((f"sensor.fuelwise_{kind}_average", near.get("average", "unknown"), {
            **src, **unit, "friendly_name": f"{label} average nearby", "icon": "mdi:gas-station-outline",
            "fuel": p.get("fuel"), "stations": near.get("count", 0), "radius_km": near.get("radius_km"),
            "lowest": near.get("min"), "highest": near.get("max")}))
        b = near.get("best") or {}
        out.append((f"sensor.fuelwise_{kind}_best_nearby", b.get("price", "unknown"), {
            **src, **unit, "friendly_name": f"{label} best nearby", "icon": "mdi:gas-station", **b}))
        rb = route.get("best") or {}
        out.append((f"sensor.fuelwise_{kind}_best_on_route", rb.get("price", "unknown"), {
            **src, **unit, "friendly_name": f"{label} best on today's trips", "icon": "mdi:routes",
            "trips_today": route.get("trips", []), "stations": route.get("count", 0),
            "route_average": route.get("average"), **rb}))
        ch = look.get("change_7d")
        out.append((f"sensor.fuelwise_{kind}_outlook", ch if ch is not None else "unknown", {
            **src, "unit_of_measurement": "c/L", "friendly_name": f"{label} price outlook (7 days)",
            "icon": {"rising": "mdi:trending-up", "falling": "mdi:trending-down"}.get(look.get("direction"),
                                                                                      "mdi:trending-neutral"),
            **{k: v for k, v in look.items() if k != "change_7d"}}))
    bills = ov.get("bills", [])
    soon = [b for b in bills if b["days_left"] <= BILLS_DAYS]
    nxt = bills[0] if bills else None
    out.append(("sensor.fuelwise_bills_due", len(soon), {
        **src, "friendly_name": "Vehicle bills due", "icon": "mdi:file-document-alert-outline",
        "unit_of_measurement": "bills", "window_days": BILLS_DAYS, "items": soon,
        "next": f"{nxt['vehicle']} {nxt['label']} {nxt['due']}" if nxt else None}))
    out.append(("sensor.fuelwise_next_bill", nxt["due"] if nxt else "unknown", {
        **src, "friendly_name": "Next vehicle bill", "device_class": "date", "icon": "mdi:calendar-alert",
        **({"vehicle": nxt["vehicle"], "bill": nxt["label"], "days_left": nxt["days_left"],
            "last_cost": nxt.get("last_cost"), "vendor": nxt.get("vendor")} if nxt else {})}))
    svc = ov.get("service", [])
    due = [x for x in svc if x["soon"]]
    for x in svc:
        x["when"] = _due_text(x)
    out.append(("sensor.fuelwise_service_due", len(due), {
        **src, "friendly_name": "Service and parts due", "icon": "mdi:car-wrench", "unit_of_measurement": "items",
        "items": due, "all": svc, "overdue": sum(1 for x in svc if x["overdue"]),
        "next": f"{svc[0]['vehicle']}: {svc[0]['item']} {svc[0]['when']}" if svc else None}))
    out.append(("sensor.fuelwise_status", ov.get("updated", "unknown"), {
        **src, "friendly_name": "Fuelwise", "device_class": "timestamp", "icon": "mdi:gas-station",
        "url": ov.get("url"), "notes": ov.get("notes", []), "vehicles": [v["slug"] for v in ov.get("vehicles", [])]}))
    return out


# ---------------------------------------------------------------- dashboard view
def _md(content: str, cols: int = 12) -> dict:
    return {"type": "markdown", "content": content, "grid_options": {"columns": cols}}


def _tile(entity: str, name: str, cols: int = 6, **kw) -> dict:
    return {"type": "tile", "entity": entity, "name": name, "grid_options": {"columns": cols}, **kw}


def dashboard_view(vehicles: list[dict], url: str | None = None) -> dict:
    """A Home Assistant 'sections' view of the Fuelwise sensors (built-in cards only).
    vehicles: [{"slug", "short_name"}]."""
    sections = []
    for v in vehicles:
        s, n = v["slug"], v["short_name"]
        e = f"sensor.fuelwise_{s}"
        sections.append({"type": "grid", "cards": [
            {"type": "heading", "heading": n, "icon": "mdi:car"},
            {"type": "gauge", "entity": f"{e}_fuel_level", "name": "Fuel", "min": 0, "max": 100, "needle": True,
             "severity": {"green": 40, "yellow": 20, "red": 0}, "grid_options": {"columns": 6, "rows": 2}},
            _tile(f"{e}_range", "Range", 6),
            _tile(f"{e}_fuel", "Litres", 6),
            _md("{% set a = '" + e + "_advice' %}"
                "**{{ states(a) }}**: {{ state_attr(a, 'headline') }}\n"
                "{% set d = state_attr(a, 'next_fill_date') %}{% if d %}\n"
                "Next fill {{ as_timestamp(d) | timestamp_custom('%a %-d %b') }} at "
                "**{{ state_attr(a, 'next_fill_station') }}**, {{ state_attr(a, 'next_fill_litres') }} L "
                "at {{ state_attr(a, 'next_fill_price') }} c/L{% endif %}\n"
                "{% for w in state_attr(a, 'warnings') or [] %}\n<ha-alert alert-type=\"warning\">{{ w }}</ha-alert>"
                "{% endfor %}"),
        ]})
    price_cards: list[dict] = [{"type": "heading", "heading": "Fuel prices", "icon": "mdi:gas-station"}]
    for kind, label, _fuel in PRICE_KINDS:
        e = f"sensor.fuelwise_{kind}"
        price_cards += [
            {"type": "heading", "heading": label, "heading_style": "subtitle"},
            _tile(f"{e}_average", "Average", 6),
            _tile(f"{e}_best_nearby", "Best nearby", 6),
            _tile(f"{e}_best_on_route", "On my trips", 6),
            _tile(f"{e}_outlook", "Next 7 days", 6),
            _md("{% set b = '" + e + "_best_nearby' %}{% set r = '" + e + "_best_on_route' %}"
                "{% set o = '" + e + "_outlook' %}"
                "{% if state_attr(b, 'station') %}Best nearby: **{{ state_attr(b, 'station') }}** "
                "{{ states(b) }} c/L, {{ state_attr(b, 'km') }} km from home\n"
                "{% else %}No current prices near home.\n{% endif %}"
                "{% if state_attr(r, 'station') %}On {{ state_attr(r, 'trip') }}: **{{ state_attr(r, 'station') }}** "
                "{{ states(r) }} c/L\n{% elif state_attr(r, 'trips_today') %}No prices along today's trips.\n"
                "{% else %}No regular trips today.\n{% endif %}"
                "{{ state_attr(o, 'text') }}"),
        ]
    price_cards.append({"type": "history-graph", "title": "Average nearby (2 weeks)", "hours_to_show": 336,
                        "entities": [{"entity": f"sensor.fuelwise_{k}_average", "name": lbl}
                                     for k, lbl, _ in PRICE_KINDS], "grid_options": {"columns": 12}})
    sections.append({"type": "grid", "cards": price_cards})
    sections.append({"type": "grid", "cards": [
        {"type": "heading", "heading": "Bills and servicing", "icon": "mdi:calendar-alert"},
        _tile("sensor.fuelwise_next_bill", "Next bill", 12),
        _tile("sensor.fuelwise_bills_due", "Bills due", 6),
        _tile("sensor.fuelwise_service_due", "Service due", 6),
        _md("**Bills**\n"
            "{% for b in state_attr('sensor.fuelwise_bills_due', 'items') or [] %}\n"
            "- {{ '⚠️ ' if b.days_left < 0 else '' }}**{{ b.vehicle }}: {{ b.label }}** "
            "{{ 'expired' if b.days_left < 0 else 'due' }} {{ as_timestamp(b.due) | timestamp_custom('%-d %b %Y') }} "
            "({{ b.days_left | abs }} days{{ ' ago' if b.days_left < 0 else '' }})"
            "{% if b.last_cost %}, last ${{ '%.0f' % b.last_cost }}{% endif %}"
            "{% else %}\nNothing due in the next 60 days.{% endfor %}\n\n"
            "**Service and parts**\n"
            "{% for x in state_attr('sensor.fuelwise_service_due', 'all') or [] %}\n"
            "- {{ '⚠️ ' if x.overdue else ('🔧 ' if x.soon else '') }}**{{ x.vehicle }}: {{ x.item }}** {{ x.when }}"
            "{% else %}\nNo reminders. Add them in LubeLogger (Reminders tab), e.g. a service every 10,000 km "
            "or 6 months.{% endfor %}"),
        _md("{% for n in state_attr('sensor.fuelwise_status', 'notes') or [] %}"
            "<ha-alert alert-type=\"info\">{{ n }}</ha-alert>\n{% endfor %}"
            "<sub>Updated {{ relative_time(states.sensor.fuelwise_status.last_changed) if states.sensor.fuelwise_status "
            "else 'never' }} ago by Fuelwise"
            + (f" · [Open Fuelwise]({url})" if url else "") + "</sub>"),
    ]})
    return {"title": "Vehicles", "path": "vehicles", "icon": "mdi:gas-station", "type": "sections",
            "max_columns": 3, "sections": sections}
