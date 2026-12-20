from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from fuelwise.db import DB, iso
from fuelwise.forecast import Forecaster, find_troughs, model_series
from fuelwise.lubelogger import VehicleProfile
from fuelwise.planner import plan

TZ = ZoneInfo("Australia/Brisbane")
HOME = (-27.47, 153.02)
PERIOD = 21


def cycle_price(day_index: int) -> float:
    """Sawtooth: trough 170 on t=0, jumps to 200 on t=1, declines to the next trough."""
    t = day_index % PERIOD
    return 170.0 if t == 0 else 200.0 - 30.0 * (t - 1) / (PERIOD - 1)


def make_db(phase_today: int, n_stations=12, days=84, brands=("Liberty", "Ampol", "BP")):
    db = DB(":memory:")
    today = datetime.now(TZ).date()
    stations = []
    for i in range(n_stations):
        stations.append({"id": f"qld:{i}", "provider": "qld", "name": f"Station {i}", "brand": brands[i % len(brands)],
                         "address": f"{i} Test St", "postcode": "4000", "state": "QLD",
                         "lat": HOME[0] + 0.01 * (i % 4), "lon": HOME[1] + 0.01 * (i // 4)})
    db.upsert_stations(stations)
    for s_i, s in enumerate(stations):
        off = (s_i % 3) - 1.0  # -1, 0, +1 c/L
        for k in range(days, -1, -1):
            d = today - timedelta(days=k)
            idx = phase_today - k
            ts = datetime.combine(d, time(6), TZ).astimezone(timezone.utc)
            if k == 0:
                ts = min(ts, datetime.now(timezone.utc) - timedelta(minutes=5))
            db.record_prices([{"station_id": s["id"], "fuel": "DL", "price": cycle_price(idx) + off,
                               "reported_at": iso(ts)}])
    db.set_settings({"home_lat": HOME[0], "home_lon": HOME[1], "home_radius_km": 10, "market_radius_km": 40,
                     "horizon_days": 10, "min_fill_litres": 15, "stop_penalty": 1.5})
    return db


def profile(odo=100000):
    return VehicleProfile(id=1, name="Test", is_diesel=True, is_electric=False, odometer=odo,
                          odometer_date=datetime.now(TZ).date(), consumption=12.0, consumption_samples=5,
                          km_per_day=50.0, last_full_fill=None, fills=[])


def run(db, vset=None, trips=(), discounts=(), now=None):
    st = db.settings()
    fc = Forecaster(db, "Australia/Brisbane", int(st["horizon_days"]))
    vset = vset or {"tank_litres": 80, "reserve_litres": 10, "fuels": "DL",
                    "level_litres": 40, "level_odometer": 100000, "level_at": "x"}
    now = now or datetime.now(TZ).replace(hour=8, minute=0)
    return plan(db, fc, profile(), vset, st, list(trips), list(discounts), now)


def test_find_troughs_synthetic():
    s = [cycle_price(i) for i in range(84)]
    tr = find_troughs(s)
    assert len(tr) >= 3 and all(b - a == PERIOD for a, b in zip(tr, tr[1:]))


def test_model_predicts_restoration():
    s = [cycle_price(i) for i in range(84)]  # today index 83 -> t = 83 % 21 = 20, trough tomorrow
    res = model_series(s, 10, date(2026, 1, 1))
    assert res["kind"] == "cycle" and abs(res["period"] - PERIOD) < 0.5
    assert res["forecast"][2] > res["forecast"][0] + 20  # big rise within 2 days


def test_plan_fills_at_trough_before_rise():
    db = make_db(phase_today=PERIOD * 4)  # today is a trough; prices jump tomorrow
    r = run(db)
    assert r["ok"], r
    assert r["markets"][0]["model"] == "cycle"
    assert r["action"] == "fill"
    assert r["fills"][0]["day"] == 0
    assert r["fills"][0]["to_full"]          # fill up big before the jump
    assert r["fills"][0]["brand"] == "Liberty" or r["fills"][0]["price"] <= 169.5


def test_plan_waits_just_after_restoration():
    db = make_db(phase_today=PERIOD * 4 + 1)  # peak today, falling for 19 days
    r = run(db)
    assert r["ok"], r
    assert r["action"] == "wait" or (r["fills"][0]["litres"] <= 20)
    if r["fills"]:
        assert r["fills"][-1]["day"] >= 3


def test_plan_uses_coupon_and_brand():
    db = make_db(phase_today=PERIOD * 4 + 10)  # mid decline, no cycle edge soon
    coupon = {"id": 7, "name": "Ampol 20c docket", "scope": "brand", "brand": "Ampol", "station_id": None,
              "cents_off": 20, "percent_off": 0, "fixed_off": 0, "min_spend": 0, "fuels": "",
              "min_litres": 0, "max_litres": 150, "valid_from": None, "valid_until": None,
              "weekdays": "", "uses_remaining": 1, "stackable": 0}
    r = run(db, discounts=[coupon])
    used = [f for f in r["fills"] if "Ampol 20c docket" in f["discounts"]]
    assert len(used) == 1                       # single-use coupon spent once
    assert used[0]["brand"] == "Ampol"
    assert used[0]["effective_cpl"] < used[0]["price"] - 19


def test_special_trip_far_away_needs_route_station():
    db = make_db(phase_today=PERIOD * 4 + 10)
    far = {"id": "nsw:9", "provider": "nsw", "name": "Highway Servo", "brand": "Shell", "address": "Pacific Hwy",
           "postcode": "2470", "state": "NSW", "lat": -29.0, "lon": 153.2}
    db.upsert_stations([far])
    db.record_prices([{"station_id": "nsw:9", "fuel": "DL", "price": 210.0,
                       "reported_at": iso(datetime.now(timezone.utc) - timedelta(hours=2))}])
    trip = {"id": 1, "name": "Coffs run", "kind": "special", "weekdays": None,
            "date": (datetime.now(TZ).date() + timedelta(days=2)).isoformat(), "end_date": None,
            "round_trip": 1, "distance_km": 700, "waypoints": "[[-30.3, 153.1, \"Coffs\"]]", "detour_km": 3}
    r = run(db, trips=[trip])
    assert r["ok"]
    assert r["trips"][0]["stations_on_route"] >= 1
    # 1400 km * 12 L/100 = 168 L > 80 L tank: needs an en-route fill
    assert any(f["stage"] == "en route" for f in r["fills"]), r["fills"]
    assert not any("reserve" in w for w in r["warnings"]), r["warnings"]


def test_no_home_location():
    db = DB(":memory:")
    fc = Forecaster(db, "Australia/Brisbane", 10)
    r = plan(db, fc, profile(), {"tank_litres": 80}, db.settings(), [], [])
    assert not r["ok"] and "home" in r["error"].lower()


def test_towing_uses_more_fuel():
    db = make_db(phase_today=PERIOD * 4 + 10)
    base = {"tank_litres": 80, "reserve_litres": 10, "fuels": "DL", "level_litres": 60,
            "level_odometer": 100000, "level_at": "x"}
    r0 = run(db, vset=dict(base))
    r1 = run(db, vset={**base, "towing": 1, "towing_factor": 1.3})
    assert r1["vehicle"]["towing"] and r1["vehicle"]["towing_factor"] == 1.3
    assert r1["vehicle"]["range_km"] < r0["vehicle"]["range_km"] * 0.8
    used0 = sum(p["used"] for p in r0["projection"])
    used1 = sum(p["used"] for p in r1["projection"])
    assert abs(used1 / used0 - 1.3) < 0.02
