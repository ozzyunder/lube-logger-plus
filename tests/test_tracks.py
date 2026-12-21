import asyncio
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from fuelwise import app as A
from fuelwise import elevation, tracks
from fuelwise.config import Config
from fuelwise.db import DB

T0 = datetime(2027, 2, 1, 22, 0, tzinfo=timezone.utc)      # Tue 08:00 in Brisbane
HOME = (-27.4705, 153.0260)
SCHOOL = (-27.4100, 153.0000)


def leg(a, b, t, minutes, every_s=30):
    """Fixes driving a straight line from a to b, then parked at b for 10 min."""
    out, n = [], int(minutes * 60 / every_s)
    for i in range(n + 1):
        f = i / n
        out.append({"t": t + timedelta(seconds=i * every_s), "lat": a[0] + f * (b[0] - a[0]), "lon": a[1] + f * (b[1] - a[1]),
                    "speed_kmh": 0 if i in (0, n) else 45.0, "acc_m": 5})
    for k in range(1, 21):
        out.append({"t": t + timedelta(seconds=n * every_s + k * 30), "lat": b[0] + 0.0002 * (k % 3) / 3, "lon": b[1],
                    "speed_kmh": 0, "acc_m": 8})
    return out


def test_segment_splits_at_short_stops_and_drops_parked_fixes():
    pts = leg(HOME, SCHOOL, T0, 12) + leg(SCHOOL, HOME, T0 + timedelta(minutes=30), 12)
    segs = tracks.segment(pts)
    assert len(segs) == 2
    for s in segs:
        km = sum(tracks.hav_m(a["lat"], a["lon"], b["lat"], b["lon"]) for a, b in zip(s, s[1:])) / 1000
        assert 6 < km < 8 and (s[-1]["t"] - s[0]["t"]).total_seconds() < 15 * 60


def test_places_are_fuzzy_and_pairs_detected():
    db = DB(":memory:")
    db.x("INSERT INTO locations(name, lat, lon, is_home) VALUES ('Home', ?, ?, 1)", HOME)
    a = tracks.assign_place(db, *HOME, "home", "x")
    b = tracks.assign_place(db, *SCHOOL, None, "x")
    # parking a little differently each day: 120 m away is still the same place
    assert tracks.assign_place(db, SCHOOL[0] + 0.001, SCHOOL[1], None, "x") == b
    assert tracks.assign_place(db, SCHOOL[0] + 0.01, SCHOOL[1], None, "x") != b
    assert db.q1("SELECT name FROM places WHERE id=?", (a,))["name"] == "Home"
    drives = []
    for day in range(14):
        t = T0 + timedelta(days=day)
        if t.astimezone(ZoneInfo("Australia/Brisbane")).weekday() >= 5:
            continue
        for frm, to, h in ((a, b, 0), (b, a, 7)):
            drives.append({"from_place": frm, "to_place": to, "start_t": tracks.iso(t + timedelta(hours=h)), "km": 7.5,
                           "duration_s": 900, "est_litres": 0.9, "excluded": 0})
    pairs = tracks.route_pairs(drives, {a: {"name": "Home"}, b: {"name": "Parking near School"}}, ZoneInfo("Australia/Brisbane"))
    p = pairs[0]
    assert p["count"] == len(drives) and p["regular"] and p["weekdays"] == [0, 1, 2, 3, 4]
    assert p["usual_times"] == ["08:00", "15:00"]


def test_efficiency_ratio_from_fills_and_drives():
    fills = [{"t": T0, "litres": 0, "odometer": 1000}, {"t": T0 + timedelta(days=7), "litres": 60, "odometer": 1500}]
    drives = [{"start_t": tracks.iso(T0 + timedelta(days=d)), "km": 90.0, "raw_litres": 10.0, "excluded": 0, "towing": 0}
              for d in range(5)]
    r = tracks.efficiency(fills, drives)
    assert r["intervals"][0]["coverage"] == 0.9 and r["ratio"] == round(60 / (50 / 0.9), 3)


def test_ha_rows_and_pipeline(tmp_path, monkeypatch):
    A.S.db, A.S.cfg, A.S.cache = DB(str(tmp_path / "t.db")), Config(timezone="Australia/Brisbane", maxspeed_url=""), {}
    A.S.maxspeed = A.maxspeed.MaxSpeed("")
    states = [{"state": "home" if i < 3 else "not_home", "last_updated": (T0 + timedelta(seconds=30 * i)).isoformat(),
               "attributes": {"latitude": p["lat"], "longitude": p["lon"], "speed": p["speed_kmh"] / 3.6,
                              "gps_accuracy": 5, "altitude": 40, "vertical_accuracy": 3}}
              for i, p in enumerate(leg(HOME, SCHOOL, T0, 12))]
    rows = tracks.ha_rows(states, "device_tracker.phone")
    assert rows[0][0] == "ha:device_tracker.phone" and rows[0][-1] == "home" and abs(rows[5][4] - 45) < 0.1

    class FakeHA:
        configured = True

        async def _request(self, method, path, params=None):
            class R:
                def raise_for_status(self): pass
                def json(self): return [states] if path.endswith(tracks.iso(T0 - timedelta(hours=1))) else [[]]
            return R()
    A.S.db.set_settings({"track_sources": json.dumps([{"entity": "device_tracker.phone", "vehicle_id": None}]),
                         "track_last": json.dumps({"device_tracker.phone": tracks.iso(T0 - timedelta(hours=1))})})
    n = asyncio.run(tracks.ingest_ha(A.S.db, FakeHA(), now=T0 + timedelta(hours=1)))
    assert n == len(states)

    async def no_match(pts):
        return None

    async def flat(points, urls, z=12):
        return [10.0] * len(points)
    monkeypatch.setattr(tracks, "osrm_match", no_match)
    monkeypatch.setattr(elevation, "heights", flat)
    r = asyncio.run(A.process_drives(now=T0 + timedelta(hours=2)))
    ds = A.list_drives()
    assert r["drives"] == 1 and len(ds) == 1 and 6 < ds[0]["km"] < 8 and ds[0]["matched"] == 0
    assert ds[0]["from_name"] == "Home"
    # processing again adds nothing
    assert asyncio.run(A.process_drives(now=T0 + timedelta(hours=3)))["drives"] == 0


def test_parked_phone_jitter_is_not_part_of_the_drive():
    import random
    rnd = random.Random(1)
    parked = [{"t": T0 + timedelta(minutes=3 * i), "lat": HOME[0] + rnd.uniform(-0.0007, 0.0007),
               "lon": HOME[1] + rnd.uniform(-0.0007, 0.0007), "speed_kmh": 0, "acc_m": rnd.choice([4, 60, 110])} for i in range(20)]
    drive = leg(HOME, SCHOOL, T0 + timedelta(minutes=61), 12)
    walk = [{"t": T0 + timedelta(minutes=90 + i), "lat": SCHOOL[0] + 0.0001 * i, "lon": SCHOOL[1], "speed_kmh": 4.0, "acc_m": 5}
            for i in range(20)]
    segs = tracks.segment(parked + drive + walk)
    assert len(segs) == 1
    assert segs[0][0]["t"] >= T0 + timedelta(minutes=57) and (segs[0][-1]["t"] - segs[0][0]["t"]).total_seconds() < 20 * 60


def test_app_upload_makes_a_drive_with_obd_fuel_and_wins_over_ha(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from fuelwise import phoneapp
    A.S.db, A.S.cfg, A.S.cache = DB(str(tmp_path / "a.db")), Config(timezone="Australia/Brisbane", maxspeed_url=""), {}
    A.S.maxspeed = A.maxspeed.MaxSpeed("")
    A.S.tstate = {}
    phoneapp.ensure_schema(A.S.db)
    fixes = leg(HOME, SCHOOL, T0, 12)
    body = {"device": "phone-1234", "trip": "t1", "vehicle_id": 1, "car": "Toyota Prado", "obd": "connected",
            "points": [{"t": tracks.iso(p["t"]), "lat": p["lat"], "lon": p["lon"], "speed_kmh": p["speed_kmh"], "acc_m": 5}
                       for p in fixes],
            "samples": [{"t": tracks.iso(T0 + timedelta(seconds=2 * i)), "fuel_rate_lph": 6.0, "speed_kmh": 40}
                        for i in range(int((fixes[-1]["t"] - T0).total_seconds() // 2) + 1)],
            "ended": False}
    c = TestClient(A.app)
    r = c.post("/api/app/upload", json=body)
    assert r.status_code == 200 and r.json()["points"] == len(fixes)
    # the same drive seen by an HA phone tracker is skipped
    A.S.db.set_settings({"track_sources": json.dumps([{"entity": "device_tracker.phone", "vehicle_id": None}])})
    for p in fixes[::10]:
        A.S.db.x("INSERT INTO drive_points(source, t, lat, lon, speed_kmh) VALUES (?,?,?,?,?)",
                 ("ha:device_tracker.phone", tracks.iso(p["t"] + timedelta(seconds=1)), p["lat"], p["lon"], p["speed_kmh"]))

    async def no_match(pts):
        return None

    async def flat(points, urls, z=12):
        return [10.0] * len(points)
    monkeypatch.setattr(tracks, "osrm_match", no_match)
    monkeypatch.setattr(elevation, "heights", flat)
    r = asyncio.run(A.process_drives(now=T0 + timedelta(hours=2)))
    ds = A.S.db.q("SELECT * FROM drives")
    assert r["drives"] == 1 and ds[0]["source"] == "app:phone-1234" and ds[0]["vehicle_id"] == 1
    hours = (tracks.parse_t(ds[0]["end_t"]) - tracks.parse_t(ds[0]["start_t"])).total_seconds() / 3600
    assert abs(ds[0]["obd_litres"] - 6.0 * hours) < 0.05 and ds[0]["obd_cover"] > 0.9
    assert c.post("/api/app/upload", json={**body, "device": "x"}).status_code == 400
