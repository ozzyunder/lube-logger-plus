import asyncio
import struct
import zlib

from fuelwise import elevation, energy
from fuelwise.navplan import Candidate, fuel_profile, plan_stops


def _png(heights_fn, filt=4):
    """256x256 Terrarium PNG whose height at pixel (x, y) is heights_fn(x, y); uses PNG filter `filt`."""
    rows, prev = [], bytes(256 * 3)
    for y in range(256):
        raw = bytearray()
        for x in range(256):
            v = heights_fn(x, y) + 32768
            raw += bytes((int(v) // 256, int(v) % 256, int((v % 1) * 256)))
        enc = bytearray(raw)
        if filt == 1:
            enc = bytearray((raw[i] - (raw[i - 3] if i >= 3 else 0)) & 255 for i in range(len(raw)))
        elif filt == 4:
            def paeth(a, b, c):
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                return a if pa <= pb and pa <= pc else b if pb <= pc else c
            enc = bytearray((raw[i] - paeth(raw[i - 3] if i >= 3 else 0, prev[i], prev[i - 3] if i >= 3 else 0)) & 255
                            for i in range(len(raw)))
        rows.append(bytes([filt]) + bytes(enc))
        prev = bytes(raw)
    def chunk(t, b):
        return struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 256, 256, 8, 2, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))


def test_terrarium_decode_all_filters():
    for f in (0, 1, 4):
        hs = elevation.terrarium_heights(_png(lambda x, y: x + 2 * y - 100, f))
        assert hs[0] == -100 and hs[5 + 256 * 10] == 5 + 20 - 100 and hs[255 + 256 * 255] == 255 + 510 - 100


def test_heights_bilinear_from_served_tile(monkeypatch):
    import httpx
    png = _png(lambda x, y: 100 + x)                 # rises 1 m per pixel eastwards
    real = httpx.AsyncClient
    seen = []

    def handler(req):
        seen.append(req.url.host)
        if req.url.host == "map-cache.test":
            return httpx.Response(404)
        return httpx.Response(200, content=png)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    elevation._cache.clear()
    x, y = elevation.tile_xy(-27.5, 153.0)
    hs = asyncio.run(elevation.heights([(-27.5, 153.0)], ["http://map-cache.test/{z}/{x}/{y}.png",
                                                           "http://fallback.test/{z}/{x}/{y}.png"]))
    expect = 100 + (x - int(x)) * 256 - 0.5
    assert abs(hs[0] - expect) < 1.0 and seen == ["map-cache.test", "fallback.test"]


def test_trailer_drag_and_rig():
    enclosed = energy.trailer_drag_area("enclosed", 1.8, 2.2)
    cage = energy.trailer_drag_area("cage", 1.2, 1.5)
    assert 0.6 < enclosed < 0.9 and 0.05 < cage < 0.2
    rig = energy.Rig.build({"mass_kg": 2600}, {"kind": "enclosed", "mass_kg": 1500, "width_m": 1.8, "height_m": 2.2})
    assert rig.mass_kg == 4100 and abs(rig.drag_area_m2 - (1.05 + enclosed)) < 1e-9


def _pieces(n, v_kmh=100, grade=0.0, h0=0.0):
    out, h = [], h0
    for i in range(n):
        out.append({"km": i * 0.2, "d": 200.0, "v": v_kmh / 3.6, "h0": h, "h1": h + 200 * grade})
        h += 200 * grade
    return out


def test_climbing_and_trailer_cost_more_flat_highway_least():
    rig = energy.Rig.build({}, None)
    calib = 11.0 / energy.reference_l_100km(rig)
    flat = energy.fuel_curve(_pieces(500), rig, calib)
    hill = energy.fuel_curve(_pieces(250, grade=0.05) + _pieces(250, grade=-0.05, h0=2500), rig, calib)
    up = energy.fuel_curve(_pieces(500, grade=0.04), rig, calib)
    town = energy.fuel_curve(_pieces(500, v_kmh=50), rig, calib)
    tow = energy.fuel_curve(_pieces(500), energy.Rig.build({}, {"kind": "enclosed", "mass_kg": 1500, "width_m": 1.8,
                                                                 "height_m": 2.2}), calib)
    L = lambda c: c.litres[-1]
    assert L(flat) < L(hill) < L(up) and L(flat) < L(town) and L(tow) > 1.3 * L(flat)
    assert up.climb_m == 4000 and hill.descent_m == 2500
    # the calibration mix reproduces the measured figure for the vehicle alone
    assert abs(energy.reference_l_100km(rig) * calib - 11.0) < 1e-9
    assert abs(flat.used(10, 30) - (flat.at(30) - flat.at(10))) < 1e-9


def test_plan_and_profile_follow_the_curve():
    # 0-100 km flat, 100-150 km steep climb: the climb section burns much more
    rig = energy.Rig.build({}, None)
    calib = 11.0 / energy.reference_l_100km(rig)
    curve = energy.fuel_curve(_pieces(500) + [{**p, "km": p["km"] + 100} for p in _pieces(250, grade=0.06)],
                              rig, calib)
    prof = fuel_profile([], 150, 80, 11.0, 15, 120, curve=curve)
    assert abs(prof["arrival_litres"] - round(80 - curve.litres[-1], 1)) < 0.11
    assert len(prof["points"]) > 20                       # dense points so the chart shows the hill
    # a flat-rate plan thinks 80 L is plenty; with the hill it must stop
    st = Candidate("s1", "Servo", "X", None, 0, 0, "DL", 200.0, 100.0, 0.1, [], None)
    flat_plan = plan_stops(150, [st], 30, 120, 10, 11.0, 10, 200)
    hill_plan = plan_stops(150, [st], 30, 120, 10, 11.0, 10, 200, burn=curve.used)
    assert flat_plan["feasible"] and not flat_plan["stops"]
    assert hill_plan["feasible"] and hill_plan["stops"]


def test_trailer_api_roundtrip(tmp_path):
    from fuelwise import app as A
    from fuelwise.config import Config
    from fuelwise.db import DB
    A.S.db, A.S.cfg, A.S.cache = DB(str(tmp_path / "t.db")), Config(timezone="Australia/Sydney"), {}
    t = A.add_trailer(A.TrailerIn(name="Enclosed", kind="enclosed", mass_kg=1500, width_m=1.8, height_m=2.2))
    assert t["name"] == "Enclosed" and t["mass_kg"] == 1500 and t["extra_pct"]["highway_100"] > 30
    t2 = A.edit_trailer(t["id"], A.TrailerIn(name="Cage", kind="cage", mass_kg=550, width_m=1.3, height_m=1.6))
    assert t2["kind"] == "cage" and t2["extra_pct"]["mixed"] < t["extra_pct"]["mixed"]
    assert [x["name"] for x in A.list_trailers()["trailers"]] == ["Cage"]


def test_plan_stops_values_preferred_fuel():
    # same place, PDL 2 c dearer than DL at another station: with a 3 c allowance, PDL wins
    pdl = Candidate("a", "A", "X", None, 0, 0, "PDL", 202.0, 50.0, 0.1, [], None, 3.0)
    dl = Candidate("b", "B", "Y", None, 0, 0, "DL", 200.0, 50.5, 0.1, [], None, 0.0)
    r = plan_stops(150, [pdl, dl], 20, 120, 10, 11.0, 10, 200)
    assert r["stops"][0]["candidate"].station_id == "a"
    assert r["stops"][0]["cost"] == round(r["stops"][0]["buy_litres"] * 2.02, 2)     # real price reported
    pdl.bonus = 1.0
    assert plan_stops(150, [pdl, dl], 20, 120, 10, 11.0, 10, 200)["stops"][0]["candidate"].station_id == "b"


def test_towing_slows_on_hills_and_costs_time():
    from fuelwise import energy
    v110 = 100 / 3.6
    flat = [{"km": i * 0.2, "d": 200, "v": v110, "h0": 100.0, "h1": 100.0} for i in range(50)]
    rolling = [{"km": i * 0.2, "d": 200, "v": v110, "h0": 100.0 + (6 if i % 2 else 0), "h1": 100.0 + (0 if i % 2 else 6)} for i in range(50)]
    steep = [{"km": i * 0.2, "d": 200, "v": v110, "h0": 100.0 + 16 * i, "h1": 100.0 + 16 * (i + 1)} for i in range(50)]   # 8 %
    town = [{**p, "v": 50 / 3.6} for p in steep]
    hill, st = energy.towing_drops({"mass_kg": 1500})
    assert (hill, st) == (15, 40) and energy.towing_drops({"mass_kg": 550, "hill_drop_kmh": 0, "steep_drop_kmh": None}) == (0, 20)
    for pieces, kmh in ((flat, 100), (rolling, 85), (steep, 60), (town, 50)):
        out, extra = energy.towing_speeds(pieces, hill, st)
        mid = out[25]["v"] * 3.6
        assert abs(mid - kmh) < 1.5, (kmh, mid)
        assert len(extra) == len(pieces) + 1 and extra[0] == 0
    _, extra = energy.towing_speeds(steep, hill, st)
    assert 200 < extra[-1] < 280         # 10 km at ~60 instead of 100: about 4 min later
    # slower climbing uses less fuel for drag than climbing at full speed
    rig = energy.Rig.build({}, {"mass_kg": 1500, "kind": "enclosed", "width_m": 1.8, "height_m": 2.2})
    fast = energy.fuel_curve(steep, rig, 1.0).litres[-1]
    slow = energy.fuel_curve(energy.towing_speeds(steep, hill, st)[0], rig, 1.0).litres[-1]
    assert slow < fast


def test_drive_log_learns_towing_hill_speeds(tmp_path):
    from fuelwise import app as A, drivelog
    from fuelwise.config import Config
    from fuelwise.db import DB
    A.S.db, A.S.cfg, A.S.cache = DB(str(tmp_path / "d.db")), Config(), {}
    t0 = 1_800_000_000
    pts = []
    import datetime as dt
    def add(n, road, spd, up, hilly, towing=True):
        for _ in range(n):
            pts.append(A.DrivePoint(t=dt.datetime.fromtimestamp(t0 + len(pts), dt.timezone.utc).isoformat(), lat=-28, lon=153,
                                    spd=spd, acc=5, road=road, up=up, hilly=hilly, alt=100))
    add(400, 100, 97, 0.2, 0.5)       # flat: 3 under the road speed
    add(200, 100, 84, 1.0, 3.2)       # hilly: 16 under -> 13 more than flat
    add(100, 100, 62, 7.5, 7.5)       # steep: 38 under -> 35 more
    add(100, 100, 20, 0.0, 0.5)       # traffic jam: ignored
    for k in range(0, len(pts), 1000):
        A.drive_log(A.DriveLogIn(session="test-1", vehicle_id=1, towing=True, trailer_id=7, points=pts[k:k + 1000]))
    r = drivelog.learn(A.S.db, 7)
    assert r["flat"]["deficit_kmh"] == 3 and r["hill_drop_kmh"] == 13 and r["steep_drop_kmh"] == 35
    assert drivelog.learn(A.S.db, 8)["hill_drop_kmh"] is None      # another trailer: no data yet
    assert drivelog.terrain_class(5, 5) is None and drivelog.terrain_class(-5, 1) == "hilly"
