from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fuelwise import destinations as D
from fuelwise.db import DB
from fuelwise.tracks import iso

TZ = ZoneInfo("Australia/Brisbane")
HOME = (-27.4705, 153.0260)
SCHOOL = (-27.4100, 153.0000)
GYM = (-27.5000, 153.0700)          # Mondays 18:00
MARKET = (-27.4400, 153.0700)       # Wednesdays 10:00


def local(y, m, d, h, mi):
    return datetime(y, m, d, h, mi, tzinfo=TZ)


def setup():
    db = DB(":memory:")
    ids = {}
    for name, (lat, lon), home in (("Home", HOME, 1), ("School", SCHOOL, 0), ("Gym", GYM, 0), ("Market", MARKET, 0)):
        ids[name] = db.x("INSERT INTO locations(name, lat, lon, is_home, aliases) VALUES (?,?,?,?,?)",
                         (name, lat, lon, home, "Gran's place" if name == "Market" else None))

    def drive(t, a, b):
        db.x("""INSERT INTO drives(source, start_t, end_t, start_lat, start_lon, end_lat, end_lon, km, duration_s)
                VALUES ('ha:x', ?, ?, ?, ?, ?, ?, 10, 900)""",
             (iso(t), iso(t + timedelta(minutes=15)), a[0], a[1], b[0] + 0.0008, b[1]))   # parked ~90 m off
    day = local(2027, 2, 1, 0, 0)            # a Monday
    for k in range(21):
        d = day + timedelta(days=k)
        if d.weekday() < 5:
            drive(d.replace(hour=8, minute=10), HOME, SCHOOL)
            drive(d.replace(hour=8, minute=40), SCHOOL, HOME)
            drive(d.replace(hour=14, minute=50), HOME, SCHOOL)
            drive(d.replace(hour=15, minute=20), SCHOOL, HOME)
        if d.weekday() == 0:
            drive(d.replace(hour=18), HOME, GYM)
        if d.weekday() == 2:
            drive(d.replace(hour=10), HOME, MARKET)
    return db, ids


def names(s):
    return [x["name"] for x in s]


def test_suggestions_follow_day_and_time_and_skip_where_you_are():
    db, _ = setup()
    mon_morning = D.suggest(db, TZ, local(2027, 2, 22, 8, 5), *HOME)
    assert mon_morning[0]["name"] == "School" and "Home" not in names(mon_morning)
    assert mon_morning[0]["reason"].startswith("Weekdays ~8:")
    assert names(D.suggest(db, TZ, local(2027, 2, 22, 17, 55), *HOME))[0] == "Gym"
    assert names(D.suggest(db, TZ, local(2027, 2, 24, 9, 50), *HOME))[0] == "Market"
    # at school: home is the obvious one, school isn't offered
    at_school = D.suggest(db, TZ, local(2027, 2, 23, 8, 35), *SCHOOL)
    assert at_school[0]["name"] == "Home" and "School" not in names(at_school)


def test_pins():
    db, ids = setup()
    db.x("UPDATE locations SET pin='never' WHERE id=?", (ids["School"],))
    db.x("UPDATE locations SET pin='always' WHERE id=?", (ids["Market"],))
    s = D.suggest(db, TZ, local(2027, 2, 22, 8, 5), *HOME)
    assert "School" not in names(s) and s[0]["name"] == "Market"


def test_search_by_prefix_alias_initials_and_typo():
    db, _ = setup()
    assert D.search(db, "sch", TZ)[0]["name"] == "School"
    assert D.search(db, "gran", TZ)[0]["name"] == "Market"
    assert D.search(db, "scool", TZ)[0]["name"] == "School"
    assert D.search(db, "zzz", TZ) == []
    assert D.match_score("rss", "Riverside State School") > 0.5
