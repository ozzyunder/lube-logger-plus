from fuelwise.navplan import Candidate, build_steps, fuel_profile, instruction, plan_stops


def C(sid, km, price, off=0.2):
    return Candidate(sid, sid, "X", None, 0, 0, "DL", price, km, off)


def test_no_stop_when_range_is_enough():
    r = plan_stops(100, [C("a", 50, 200)], start_litres=60, tank=80, reserve=10, cons_l_100km=10,
                   arrive_min_litres=10, ref_price=200)
    assert r["feasible"] and r["stops"] == []
    assert abs(r["arrival_litres"] - 50) < 0.01


def test_cheap_later_station_buys_just_enough_early():
    # 400 km at 10 L/100 = 40 L needed; start with 15 L (reserve 10): must stop early-ish.
    cands = [C("dear", 40, 230), C("cheap", 200, 180)]
    r = plan_stops(400, cands, start_litres=15, tank=80, reserve=10, cons_l_100km=10,
                   arrive_min_litres=10, ref_price=200)
    names = [s["candidate"].station_id for s in r["stops"]]
    assert names == ["dear", "cheap"]
    dear, cheap = r["stops"]
    assert dear["buy_litres"] <= 20          # only enough to reach the cheap one
    assert cheap["buy_litres"] > dear["buy_litres"]


def test_reserve_respected_along_the_way():
    cands = [C("s%d" % k, k, 200) for k in range(20, 600, 40)]
    r = plan_stops(600, cands, start_litres=30, tank=60, reserve=8, cons_l_100km=12,
                   arrive_min_litres=8, ref_price=200)
    assert r["feasible"]
    prof = fuel_profile([{"km": s["candidate"].km, "buy_litres": s["buy_litres"]} for s in r["stops"]],
                        600, 30, 12, 8, 60)
    assert min(p["litres"] for p in prof["points"]) >= 8 - 1.0
    assert prof["arrival_litres"] >= 8 - 1.0


def test_rounding_does_not_accumulate_over_many_skipped_stations():
    cands = [C("s%d" % k, k * 1.3, 250) for k in range(1, 150)]
    r = plan_stops(200, cands, start_litres=50, tank=150, reserve=10, cons_l_100km=10,
                   arrive_min_litres=10, ref_price=200)
    assert r["stops"] == []
    assert abs(r["arrival_litres"] - 30) < 0.01


def test_infeasible_when_no_fuel_anywhere():
    r = plan_stops(500, [], start_litres=20, tank=60, reserve=5, cons_l_100km=10,
                   arrive_min_litres=5, ref_price=200)
    assert not r["feasible"]


def test_instructions():
    assert instruction({"maneuver": {"type": "turn", "modifier": "left"}, "name": "Pacific Hwy"}) == "Turn left onto Pacific Hwy"
    assert instruction({"maneuver": {"type": "roundabout", "exit": 2}, "name": "M1"}).startswith("At the roundabout, take the 2nd exit")
    assert instruction({"maneuver": {"type": "depart", "bearing_after": 90}, "name": ""}) == "Head east"
    assert instruction({"maneuver": {"type": "arrive", "modifier": "right"}}, "Shell Heathcote") == "Arrive at Shell Heathcote, on the right"
    assert "towards Sydney" in instruction({"maneuver": {"type": "off ramp", "modifier": "left"}, "destinations": "Sydney"})


def test_build_steps_cumulative_and_waypoints():
    route = {"legs": [
        {"steps": [{"maneuver": {"type": "depart", "location": [151, -33]}, "distance": 1000, "name": "A"},
                   {"maneuver": {"type": "arrive", "location": [151.1, -33]}, "distance": 0, "name": "A"}]},
        {"steps": [{"maneuver": {"type": "depart", "location": [151.1, -33]}, "distance": 500, "name": "B"},
                   {"maneuver": {"type": "turn", "modifier": "right", "location": [151.2, -33]}, "distance": 2000, "name": "C"},
                   {"maneuver": {"type": "arrive", "location": [151.3, -33]}, "distance": 0, "name": "C"}]}]}
    st = build_steps(route, ["Fuel stop"], "Home")
    assert [s["km"] for s in st] == [0.0, 1.0, 1.5, 3.5]
    assert st[1]["waypoint"] and st[1]["text"].startswith("Arrive at Fuel stop")
    assert st[-1]["text"] == "Arrive at Home" and not st[-1]["waypoint"]


def test_dense_stations_do_not_multiply_reserve_penalty():
    # Start just under reserve, 300 km trip, cheap station at 24 km, pricey ones packed before it.
    pricey = [C("p%d" % k, k * 0.8, 240, off=1.5) for k in range(1, 28)]
    cheap = C("cheap", 24, 200, off=0.2)
    r = plan_stops(300, pricey + [cheap], start_litres=15, tank=150, reserve=20, cons_l_100km=12.8,
                   arrive_min_litres=20, ref_price=230)
    assert [s["candidate"].station_id for s in r["stops"]] == ["cheap"]


def test_ramp_wording_drops_slight():
    t = instruction({"maneuver": {"type": "off ramp", "modifier": "slight left"}, "destinations": "A22: Bankstown"})
    assert t == "Take the exit on the left towards A22: Bankstown"


def _rb_leg(exit_no, before, after, name="First St", with_exit_step=True, approach="Main Rd"):
    steps = [{"maneuver": {"type": "depart", "location": [151, -33]}, "distance": 500, "name": approach},
             {"maneuver": {"type": "roundabout", "modifier": "straight", "exit": exit_no, "bearing_before": before,
                           "bearing_after": (before + 300) % 360, "location": [151.005, -33]}, "distance": 30, "name": name}]
    if with_exit_step:
        steps.append({"maneuver": {"type": "exit roundabout", "exit": exit_no, "bearing_before": 0, "bearing_after": after,
                                   "location": [151.0055, -33]}, "distance": 700, "name": name})
    steps.append({"maneuver": {"type": "arrive", "location": [151.01, -33]}, "distance": 0, "name": name})
    return {"legs": [{"steps": steps}]}


def test_roundabout_wording_detailed_then_short():
    st = build_steps(_rb_leg(3, 90, 180), [], "Home")
    rb = [s for s in st if s.get("roundabout")]
    assert len(rb) == 1 and not any(s["type"] == "exit roundabout" for s in st)     # exit step merged
    assert rb[0]["text"] == "At the roundabout, 3rd exit onto First St" and rb[0]["short"] == "3rd exit"
    assert [s["km"] for s in st] == [0.0, 0.5, 1.23]
    st = build_steps(_rb_leg(2, 90, 97, name="Main Rd"), [], "Home")                   # within 10 deg: straight
    rb = next(s for s in st if s.get("roundabout"))
    assert rb["text"] == "At the roundabout, straight through the 2nd exit" and rb["short"] == "Straight through"
    st = build_steps(_rb_leg(2, 90, 105, name="Main Rd"), [], "Home")                  # 15 deg: not straight
    assert next(s for s in st if s.get("roundabout"))["short"] == "2nd exit"
    st = build_steps(_rb_leg(5, 90, 200), [], "Home")                                  # 5th exit: old wording
    s5 = next(s for s in st if s["type"] == "roundabout")
    assert s5["text"] == "At the roundabout, take the 5th exit onto First St" and "roundabout" not in s5


def test_mini_roundabout_uses_geometry_for_exit_direction():
    leg = _rb_leg(2, 90, 0, name="Main Rd", with_exit_step=False)
    # goes round a small circle then continues due east (bearing 90) along the exit road
    leg["legs"][0]["steps"][1]["geometry"] = {"coordinates": [[151.005, -33], [151.0051, -33.0001], [151.0052, -33],
                                                             [151.007, -33], [151.01, -33]]}
    rb = next(s for s in build_steps(leg, [], "Home") if s.get("roundabout"))
    assert rb["roundabout"]["straight"] and rb["short"] == "Straight through"


def test_straight_through_tolerance_is_configurable():
    leg = _rb_leg(2, 90, 105, name="Main Rd")                     # leaves 15 deg off the approach
    assert next(s for s in build_steps(leg, [], "Home") if s.get("roundabout"))["short"] == "2nd exit"
    assert next(s for s in build_steps(leg, [], "Home", straight_deg=20) if s.get("roundabout"))["short"] == "Straight through"
