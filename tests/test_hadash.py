from datetime import date

from fuelwise import hadash
from fuelwise.planner import Trip

HOME = (-27.47, 153.02)


def st(i, price, lat, lon, fuel="DL"):
    return {"id": f"s{i}", "name": f"Servo {i}", "brand": "X", "address": "", "price": price, "fuel": fuel,
            "lat": lat, "lon": lon, "state": "QLD", "reported_at": "2026-12-20T01:00:00Z"}


def test_nearby_median_and_best_within_radius():
    rows = [st(1, 200.9, -27.48, 153.03), st(2, 195.9, -27.46, 153.01), st(3, 210.9, -27.47, 153.04),
            st(4, 150.0, -27.9, 153.3)]                       # far away: ignored
    p = hadash.nearby_prices(rows, HOME, 8)
    assert p["count"] == 3 and p["average"] == 200.9 and p["best"]["station"] == "Servo 2"
    assert p["best"]["km"] < 3 and p["min"] == 195.9
    assert hadash.nearby_prices(rows[3:], HOME, 8) == {"count": 0, "radius_km": 8}


def test_route_prices_only_for_todays_trips():
    path = [HOME, (-27.30, 153.00)]
    t = Trip(id=1, name="School", kind="regular", weekdays={0, 1, 2, 3, 4}, start=None, end=None, round_trip=True,
             path=path, km_total=40, detour_km=1.0)
    rows = [st(1, 199.0, -27.38, 153.011), st(2, 189.0, -27.38, 153.2)]     # 2 is ~19 km off the route
    mon, sun = date(2026, 12, 21), date(2026, 12, 20)
    r = hadash.route_prices(rows, [t], mon, HOME)
    assert r["trips"] == ["School"] and r["best"]["station"] == "Servo 1" and r["best"]["trip"] == "School"
    assert hadash.route_prices(rows, [t], sun, HOME) == {"trips": [], "count": 0}


def test_outlook_prefers_local_model_then_wholesale():
    market = {"today_median": 200.0, "forecast_median": [200, 199, 198, 197, 196, 205, 206, 207],
              "history_days": 40, "model": "cycle", "confidence": "medium", "next_rise_in_days": 5}
    o = hadash.outlook(market, {"ok": True, "pump_next_7d": -6.0, "confidence": "high", "city": "Brisbane", "tgp": 180})
    assert o["change_7d"] == 7.0 and o["direction"] == "rising" and o["cheapest_in_days"] == 4
    assert "restoration expected in 5 days" in o["text"] and o["wholesale_change_7d"] == -6.0
    o2 = hadash.outlook({"today_median": 200.0, "forecast_median": [200, 201], "history_days": 3},
                        {"ok": True, "pump_next_7d": -6.0, "confidence": "high", "city": "Brisbane"})
    assert o2["change_7d"] == -6.0 and o2["direction"] == "falling" and "wholesale" in o2["basis"]
    assert hadash.outlook(None, None)["direction"] == "unknown"


def test_service_items_from_lubelogger_reminders():
    rem = [{"description": "Engine oil", "urgency": "Urgent", "metric": "Odometer", "dueDate": "",
            "dueOdometer": "290000"},
           {"description": "Timing belt", "urgency": "NotUrgent", "metric": "Both", "dueDate": "15/06/2027",
            "dueOdometer": "300000"},
           {"description": "Wipers", "urgency": "PastDue", "metric": "Date", "dueDate": "01/12/2026"}]
    s = hadash.service_items(rem, "Prado", 289400, date(2026, 12, 21))
    assert [x["item"] for x in s] == ["Wipers", "Engine oil", "Timing belt"]
    assert s[0]["overdue"] and s[0]["days_left"] == -20 and s[0]["km_left"] is None
    assert s[1]["km_left"] == 600 and s[1]["soon"] and s[1]["days_left"] is None
    assert not s[2]["soon"]


def test_slugs_and_sensor_states():
    sl = hadash.vehicle_slugs([{"id": 1, "model": "Prado"}, {"id": 3, "model": "Corolla Ascent"},
                               {"id": 4, "model": "Prado"}])
    assert sl == {1: "prado_1", 3: "corolla_ascent", 4: "prado_4"}
    ov = {"updated": "2026-12-21T00:00:00Z",
          "vehicles": [{"slug": "prado", "short_name": "Prado", "name": "2013 Toyota Prado", "ok": True,
                        "level_pct": 33, "level_litres": 43.1, "tank_litres": 130, "range_km": 216,
                        "level_source": "estimate", "action": "wait", "headline": "No fill needed.",
                        "next_fill": None}],
          "prices": {"diesel": {"fuel": "DL", "nearby": hadash.nearby_prices([st(1, 199.9, -27.47, 153.02)], HOME, 8),
                                "route": {"trips": [], "count": 0}, "outlook": hadash.outlook(None, None)}},
          "bills": [{"vehicle": "Prado", "label": "Registration", "due": "2027-01-10", "days_left": 20,
                     "last_cost": 900, "vendor": "TMR", "status": "due"},
                    {"vehicle": "Prado", "label": "Insurance", "due": "2027-05-01", "days_left": 131,
                     "last_cost": 1200, "vendor": None, "status": "ok"}],
          "service": hadash.service_items([{"description": "Service", "urgency": "Urgent", "metric": "Date",
                                            "dueDate": "30/12/2026"}], "Prado", None, date(2026, 12, 21))}
    s = {e: (v, a) for e, v, a in hadash.sensors(ov)}
    assert s["sensor.fuelwise_prado_fuel_level"][0] == 33 and s["sensor.fuelwise_prado_range"][0] == 216
    assert s["sensor.fuelwise_prado_advice"][0] == "Wait"
    assert s["sensor.fuelwise_diesel_average"][0] == 199.9 and s["sensor.fuelwise_diesel_best_nearby"][1]["station"] == "Servo 1"
    assert s["sensor.fuelwise_diesel_best_on_route"][0] == "unknown"
    assert s["sensor.fuelwise_petrol_average"][0] == "unknown"
    assert s["sensor.fuelwise_bills_due"][0] == 1 and s["sensor.fuelwise_next_bill"][0] == "2027-01-10"
    assert s["sensor.fuelwise_service_due"][0] == 1 and "in 9 days" in s["sensor.fuelwise_service_due"][1]["next"]


def test_dashboard_view_has_a_section_per_vehicle_and_only_known_entities():
    view = hadash.dashboard_view([{"slug": "prado", "short_name": "Prado"}, {"slug": "corolla", "short_name": "Corolla"}])
    assert view["type"] == "sections" and len(view["sections"]) == 4
    import json, re
    used = set(re.findall(r"sensor\.fuelwise_[a-z0-9_]+", json.dumps(view)))
    ov = {"vehicles": [{"slug": "prado", "short_name": "Prado", "ok": True, "level_pct": 1, "level_litres": 1,
                        "tank_litres": 1, "range_km": 1, "level_source": "", "action": "wait", "headline": ""},
                       {"slug": "corolla", "short_name": "Corolla", "ok": True, "level_pct": 1, "level_litres": 1,
                        "tank_litres": 1, "range_km": 1, "level_source": "", "action": "wait", "headline": ""}]}
    known = {e for e, _, _ in hadash.sensors(ov)}
    assert used <= known, used - known
