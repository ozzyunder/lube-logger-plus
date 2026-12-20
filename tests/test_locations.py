import json
from datetime import datetime, timedelta, timezone

from fuelwise.db import DB, iso
from fuelwise.geo import locate_on_polyline, simplify
from fuelwise.routecheck import route_check
from fuelwise.planner import load_trips


def test_locate_and_simplify():
    line = [(-33.0, 151.0), (-33.5, 151.0), (-34.0, 151.0)]
    off, along = locate_on_polyline((-33.5, 151.01), line)
    assert off < 1.0 and 54 < along < 57
    wiggly = [(-33.0 - i * 0.001, 151.0 + (0.00001 if i % 2 else 0)) for i in range(500)]
    assert len(simplify(wiggly, 0.05)) == 2


def db_with_route():
    db = DB(":memory:")
    a = db.x("INSERT INTO locations(name, lat, lon, is_home) VALUES ('Parramatta', -33.815, 151.003, 1)")
    b = db.x("INSERT INTO locations(name, lat, lon) VALUES ('Beach house', -35.708, 150.175)")
    pid = db.x("INSERT INTO location_pairs(from_id, to_id, via, detour_km) VALUES (?, ?, ?, 2)",
               (a, b, json.dumps([[-34.05, 150.99, "Lucas Heights"], [-34.42, 150.87, "Wollongong"]])))
    now = iso(datetime.now(timezone.utc) - timedelta(hours=1))
    st = [("nsw:1", "Near home", -33.82, 151.01, 230.0), ("nsw:2", "Lucas Hts", -34.05, 151.0, 225.0),
          ("nsw:3", "Wollongong", -34.42, 150.875, 215.0), ("nsw:4", "Off route", -33.0, 152.0, 150.0)]
    db.upsert_stations([{"id": i, "provider": "nsw", "name": n, "brand": "X", "state": "NSW", "lat": la, "lon": lo}
                        for i, n, la, lo, _ in st])
    db.record_prices([{"station_id": i, "fuel": "DL", "price": p, "reported_at": now} for i, _, _, _, p in st])
    return db, pid


def test_home_from_locations():
    db, _ = db_with_route()
    assert db.home() == (-33.815, 151.003)


def test_route_check_picks_cheapest_reachable_and_flags_cheaper_beyond():
    db, pid = db_with_route()
    path, km, pair = db.pair_path(pid)
    r = route_check(db, path, km, ["DL"], range_km=100, litres=100, discount_rows=[])
    names = [s["station"] for s in r["stations"]]
    assert "Off route" not in names and names[0] == "Near home"
    assert r["best"]["station"] == "Lucas Hts"                 # Wollongong is ~100 km+: beyond safe range
    assert "past your safe range" in r["recommendation"]
    assert any(g["length_km"] >= 40 for g in r["gaps"])         # long empty stretch to the beach house
    r2 = route_check(db, path, km, ["DL"], range_km=300, litres=100, discount_rows=[])
    assert r2["best"]["station"] == "Wollongong"


def test_reverse_pair_and_trip_resolution():
    db, pid = db_with_route()
    fwd, _, _ = db.pair_path(pid)
    rev, _, _ = db.pair_path(pid, reverse=True)
    assert fwd[0] == rev[-1]
    trips = load_trips([{"id": 1, "name": "Coast", "kind": "special", "date": "2026-12-20", "round_trip": 1,
                         "_path": fwd, "_km": 240.0, "detour_km": 2, "waypoints": "[]"}], db.home(), 1.25)
    assert trips[0].km_total == 480.0 and trips[0].path[0] == trips[0].path[-1]
