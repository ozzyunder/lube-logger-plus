from datetime import date, timedelta

from fastapi.testclient import TestClient

from fuelwise import app as A
from fuelwise import planned
from fuelwise.config import Config
from fuelwise.db import DB
from fuelwise.planner import load_legs

SYD, NCL, HOME = (-33.87, 151.21), (-32.93, 151.75), (-27.4705, 153.0260)


def setup(tmp_path, monkeypatch):
    A.S.db, A.S.cfg, A.S.cache = DB(str(tmp_path / "p.db")), Config(timezone="Australia/Brisbane", maxspeed_url=""), {}
    A.S.maxspeed = A.maxspeed.MaxSpeed("")
    planned.ensure_schema(A.S.db)
    A.S.db.x("INSERT INTO locations(name, lat, lon, is_home) VALUES ('Home', ?, ?, 1)", HOME)
    calls = []

    async def fake_route(a, b):
        calls.append((a, b))
        from fuelwise.geo import haversine_km
        km = haversine_km(*a, *b) * 1.2
        return {"path": [list(a), list(b)], "km": round(km, 1), "min": round(km / 1.5), "factor": 1.05}
    monkeypatch.setattr(A, "_leg_route", lambda vid, a, b: fake_route(a, b))
    return TestClient(A.app), calls


def test_planned_drives_chain_and_become_legs(tmp_path, monkeypatch):
    c, calls = setup(tmp_path, monkeypatch)
    d1 = (date.today() + timedelta(days=1)).isoformat()
    d7 = (date.today() + timedelta(days=7)).isoformat()
    r = c.post("/api/planned-drives", json={"vehicle_id": 1, "date": d1, "depart": "08:30", "from_name": "Sydney",
                                            "from_lat": SYD[0], "from_lon": SYD[1], "to_name": "Newcastle",
                                            "to_lat": NCL[0], "to_lon": NCL[1], "round_trip": True, "return_depart": "17:00"})
    assert r.status_code == 200, r.text
    assert r.json()["return_date"] == d1 and r.json()["back"]["factor"] == 1.05
    # no start given: the car will be back in Sydney after the return trip
    r = c.post("/api/planned-drives", json={"vehicle_id": 1, "date": d7, "to_name": "Brisbane", "to_lat": HOME[0], "to_lon": HOME[1]})
    assert r.status_code == 200, r.text
    assert r.json()["from_name"] == "Sydney" and abs(r.json()["from_lat"] - SYD[0]) < 1e-6
    assert len(calls) == 3
    rows = c.get("/api/planned-drives?vehicle_id=1").json()
    assert [x["to_name"] for x in rows] == ["Newcastle", "Brisbane"] and "out_path" not in rows[0]
    legs = load_legs(planned.upcoming(A.S.db, 1, date.today().isoformat()))
    assert [l.name for l in legs] == ["Sydney → Newcastle", "Newcastle → Sydney", "Sydney → Brisbane"]
    assert legs[1].hour == 17 and legs[0].factor == 1.05
    assert c.post("/api/planned-drives", json={"date": "tomorrow", "to_name": "x", "to_lat": 0, "to_lon": 0}).status_code == 400
    assert c.delete(f"/api/planned-drives/{rows[0]['id']}").json()["ok"]
    assert len(c.get("/api/planned-drives").json()) == 1
