import asyncio
from datetime import datetime, timedelta, timezone

from fuelwise import app as A
from fuelwise.db import DB
from fuelwise.telemetry import (detect_fill, ha_fuel, measured_consumption, parse_torque, settled_level,
                                torque_sample)

T0 = datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_parse_torque_names_and_values():
    names = parse_torque({"userFullName2f": "Fuel Level (From Engine ECU)", "userUnit2f": "%",
                          "userShortNamekff1006": "Lat", "session": "1", "eml": "x"})
    assert names.kind == "names" and names.names["2f"]["name"].startswith("Fuel Level")
    data = parse_torque({"k2f": "41.5", "kff1006": "-33.87", "kff1005": "151.21", "kd": "60",
                         "time": "1797500000000", "session": "1", "kbad": "nan-ish"})
    assert data.kind == "data" and data.values["2f"] == 41.5 and data.time.year == 2026
    smp = torque_sample(data, {}, 87)
    assert round(smp["fuel_litres"], 2) == round(87 * 0.415, 2) and smp["lat"] == -33.87 and smp["speed"] == 60


def test_torque_custom_key_in_litres():
    up = parse_torque({"k222129": "52", "k221234": "285400"})
    smp = torque_sample(up, {"torque_fuel_key": "k222129", "fuel_unit": "L", "torque_odometer_key": "221234"}, 87)
    assert smp["fuel_litres"] == 52 and round(smp["fuel_pct"]) == 60 and smp["odometer"] == 285400


def test_ha_fuel_units():
    assert ha_fuel({"state": "50", "attributes": {"unit_of_measurement": "%"}}, 80) == (40.0, 50.0)
    l, p = ha_fuel({"state": "20", "attributes": {"unit_of_measurement": "L"}}, 80)
    assert l == 20 and p == 25
    assert ha_fuel({"state": "unavailable", "attributes": {}}, 80) == (None, None)


def test_settled_prefers_stationary_and_detect_fill():
    s = [{"ts": iso(T0 + timedelta(minutes=i)), "fuel_litres": v, "speed": sp}
         for i, (v, sp) in enumerate([(30, 80), (45, 80), (31, 0), (30, 0), (29, 0)])]
    assert settled_level(s, T0 + timedelta(minutes=5)) == 30
    assert detect_fill(30, 80, 87) == 50
    assert detect_fill(30, 35, 87) is None        # slosh / noise, not a fill


def test_measured_consumption_skips_fill_spans():
    s = []
    for i in range(11):   # 200 km using 24 L, then a fill, then 100 km using 12 L
        s.append({"ts": iso(T0 + timedelta(hours=i)), "fuel_litres": 80 - 2.4 * i, "odometer": 1000 + 20 * i})
    s.append({"ts": iso(T0 + timedelta(hours=12)), "fuel_litres": 85, "odometer": 1205})
    s.append({"ts": iso(T0 + timedelta(hours=13)), "fuel_litres": 73, "odometer": 1305})
    m = measured_consumption(s, [{"ts": iso(T0 + timedelta(hours=11, minutes=30))}])
    assert m == {"l_100km": 12.0, "km": 300}


class FakeLL:
    async def vehicles(self):
        return [{"id": 1, "isDiesel": True}]


def test_ingest_feeds_level_and_detects_fill(monkeypatch):
    db = DB(":memory:")
    db.x("INSERT INTO vehicle_settings(vehicle_id, tank_litres, fuels) VALUES (1, 87, 'DL')")
    db.x("INSERT INTO stations(id, provider, name, brand, lat, lon, state) VALUES ('s1','qld','Test Servo','X',-27.6,153.1,'QLD')")
    db.x("INSERT INTO current_prices(station_id, fuel, price, reported_at, seen_at) VALUES ('s1','DL',210.0,?,?)",
         (iso(T0), iso(T0)))
    monkeypatch.setattr(A.S, "db", db, raising=False)
    monkeypatch.setattr(A.S, "cache", {}, raising=False)
    monkeypatch.setattr(A.S, "tstate", {}, raising=False)
    monkeypatch.setattr(A.S, "ll", FakeLL(), raising=False)
    monkeypatch.setattr(A.S, "ha", A.HomeAssistant("", ""), raising=False)
    monkeypatch.setattr(A.S, "cfg", A.config_mod.Config(timezone="Australia/Brisbane"), raising=False)

    async def odo(vid):
        return 285000.0
    monkeypatch.setattr(A, "lubelogger_odometer", odo)

    async def run():
        t = T0
        for i in range(12):     # parked, ~20 L
            await A.ingest_sample(1, {"fuel_litres": 20 - 0.01 * i, "speed": 0, "lat": -27.6, "lon": 153.1}, "api", t)
            t += timedelta(minutes=1)
        for i in range(10):     # filling to 85 L
            await A.ingest_sample(1, {"fuel_litres": 85, "speed": 0, "lat": -27.6, "lon": 153.1}, "api", t)
            t += timedelta(minutes=1)
    asyncio.run(run())
    vs = db.q1("SELECT * FROM vehicle_settings WHERE vehicle_id=1")
    assert vs["level_source"] == "obd" and vs["level_litres"] == 85 and vs["level_odometer"] == 285000
    fills = db.q("SELECT * FROM detected_fills")
    assert len(fills) == 1
    f = fills[0]
    assert f["station"] == "Test Servo" and f["price"] == 210 and 60 <= f["litres"] <= 66 and f["full"] == 1
    assert abs(f["cost"] - f["litres"] * 2.10) < 0.05


def _state(monkeypatch, ll):
    db = DB(":memory:")
    db.x("INSERT INTO vehicle_settings(vehicle_id, tank_litres, fuels) VALUES (1, 87, 'DL')")
    for k, v in {"db": db, "cache": {}, "tstate": {}, "ll": ll, "ha": A.HomeAssistant("", ""),
                 "cfg": A.config_mod.Config(timezone="Australia/Brisbane", torque_key="s3cret")}.items():
        monkeypatch.setattr(A.S, k, v, raising=False)

    async def odo(vid):
        return 285000.0
    monkeypatch.setattr(A, "lubelogger_odometer", odo)
    return db


def test_torque_endpoint_and_log_fill(monkeypatch):
    from fastapi.testclient import TestClient

    class LL(FakeLL):
        added = []

        async def add_gas_record(self, vid, rec):
            self.added.append((vid, rec))
            return {"success": True}
    ll = LL()
    db = _state(monkeypatch, ll)
    c = TestClient(A.app)        # no lifespan: state is injected above
    assert c.get("/api/torque", params={"vehicle": 1, "k2f": "50"}).status_code == 403
    r = c.get("/api/torque", params={"vehicle": 1, "key": "s3cret", "userFullName2f": "Fuel Level", "userUnit2f": "%"})
    assert r.text == "OK!"
    r = c.get("/api/torque", params={"vehicle": 1, "key": "s3cret", "k2f": "50", "kd": "0", "time": "1797500000000"})
    assert r.text == "OK!"
    assert db.q1("SELECT name, value FROM torque_keys WHERE key='2f'") == {"name": "Fuel Level", "value": 50.0}
    t = db.q1("SELECT * FROM telemetry")
    assert t["source"] == "torque" and t["fuel_litres"] == 43.5
    # a detected fill without an odometer needs one before logging
    fid = db.x("INSERT INTO detected_fills(vehicle_id, ts, litres_before, litres_after, litres, price, cost, full) "
               "VALUES (1, '2026-12-17T23:30:00Z', 20, 85, 65, 210, 136.5, 1)")
    assert c.post(f"/api/fills/{fid}/log", json={}).status_code == 400
    r = c.post(f"/api/fills/{fid}/log", json={"odometer": 285321})
    assert r.status_code == 200, r.text
    vid, rec = ll.added[0]
    assert vid == 1 and rec["date"] == "2026-12-18" and rec["odometer"] == 285321 and rec["fuelConsumed"] == 65
    assert rec["isFillToFull"] is True and "fuelwise-obd" in rec["tags"]
    assert db.q1("SELECT status FROM detected_fills WHERE id=?", (fid,))["status"] == "logged"
    assert c.post(f"/api/fills/{fid}/log", json={"odometer": 1}).status_code == 409


def test_ha_falls_back_to_second_url(monkeypatch):
    import httpx
    calls = []

    def handler(request):
        calls.append(request.url.host)
        if request.url.host == "ha.example":
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={"entity_id": "sensor.x", "state": "5"})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    ha = A.HomeAssistant(["https://ha.example", "http://10.0.0.5:8123"], "tok")
    assert asyncio.run(ha.state("sensor.x"))["state"] == "5"
    assert ha.url == "http://10.0.0.5:8123" and calls == ["ha.example", "10.0.0.5"]
    asyncio.run(ha.state("sensor.x"))
    assert calls[-1] == "10.0.0.5"       # sticks with the working one
