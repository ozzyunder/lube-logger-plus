import json
from datetime import date
from pathlib import Path

from fuelwise.lubelogger import analyse, estimate_level

FX = Path(__file__).parent / "fixtures"


def load():
    v = json.loads((FX / "ll_vehicles.json").read_text())[0]
    return analyse(v, json.loads((FX / "ll_gas.json").read_text()), json.loads((FX / "ll_odo.json").read_text()),
                   today=date(2026, 12, 17))


def test_profile_real_data():
    p = load()
    assert p.is_diesel and p.odometer == 136202
    assert p.consumption and 9 < p.consumption < 16
    assert p.consumption_samples >= 4
    assert p.km_per_day and 10 < p.km_per_day < 80
    assert p.last_full_fill["odometer"] == 135163
    assert "Liberty" in p.brands_used


def test_level_estimate():
    p = load()
    lvl, basis = estimate_level(p, 150, p.consumption, p.km_per_day, today=date(2026, 12, 17))
    assert 0 <= lvl <= 150 and "full fill" in basis
    lvl2, basis2 = estimate_level(p, 150, 12, 30, manual={"level_litres": 40, "level_odometer": 136202},
                                  today=date(2026, 12, 7))
    assert lvl2 == 40 and "manual" in basis2


def test_manual_reading_not_double_counted():
    p = load()  # last odometer 7 Dec
    lvl, _ = estimate_level(p, 150, 12, 50, manual={"level_litres": 40, "level_odometer": 136202,
                                                    "level_at": "2026-12-17T04:00:00Z"}, today=date(2026, 12, 17))
    assert lvl == 40
    lvl, _ = estimate_level(p, 150, 12, 50, manual={"level_litres": 40, "level_odometer": 136202,
                                                    "level_at": "2026-12-15T04:00:00Z"}, today=date(2026, 12, 17))
    assert lvl == 40 - 2 * 50 * 12 / 100


def _gas(rows):
    return [{"date": d, "odometer": str(o), "fuelConsumed": str(l), "cost": "0", "isFillToFull": "True",
             "missedFuelUp": "False", "tags": t, "notes": ""} for d, o, l, t in rows]


VEH = {"id": 2, "year": 2013, "make": "Toyota", "model": "Prado", "isDiesel": True}


def test_towing_learned_from_tags():
    gas = _gas([("1/1/2026", 1000, 50, ""), ("10/1/2026", 1500, 50, ""), ("20/1/2026", 2000, 50, ""),
                ("30/1/2026", 2500, 50, ""), ("5/2/2026", 3000, 60, "towing"), ("10/2/2026", 3500, 60, "Towing,BP")])
    p = analyse(VEH, gas, [], today=date(2026, 2, 11))
    assert abs(p.consumption - 10.0) < 0.01
    assert abs(p.towing_consumption - 12.0) < 0.01 and p.towing_samples == 2 and p.towing_km == 1000
    assert abs(p.towing_factor_learned - 1.2) < 0.001


def test_towing_periods_mark_fills():
    gas = _gas([("1/1/2026", 1000, 50, ""), ("10/1/2026", 1500, 50, ""), ("20/1/2026", 2000, 50, ""),
                ("30/1/2026", 2500, 70, "")])
    # hitched on 20 Jan (the fill that day is not towing); unhitched 30 Jan
    p = analyse(VEH, gas, [], today=date(2026, 2, 1), towing_periods=[(date(2026, 1, 20), date(2026, 1, 30))])
    assert abs(p.consumption - 10.0) < 0.01 and abs(p.towing_consumption - 14.0) < 0.01


def test_towing_model_blends_toward_measurement():
    from fuelwise.planner import towing_model
    gas = _gas([("1/1/2026", 1000, 50, ""), ("10/1/2026", 1500, 50, ""), ("20/1/2026", 2000, 50, ""),
                ("30/1/2026", 2250, 37.5, "tow")])  # 250 km towing at 15 L/100 = +50 %
    p = analyse(VEH, gas, [], today=date(2026, 2, 1))
    m = towing_model(p, {"towing_factor": 1.2})
    assert m["learned_factor"] == 1.5 and abs(m["factor"] - (0.25 * 1.5 + 0.75 * 1.2)) < 0.001
    assert towing_model(analyse(VEH, gas[:3], []), {})["factor"] == 1.2
