"""SQLite storage. Prices are stored in cents per litre."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS stations (
    id TEXT PRIMARY KEY,            -- '<provider>:<native id>'
    provider TEXT NOT NULL,
    name TEXT, brand TEXT, brand_key TEXT, address TEXT, postcode TEXT, state TEXT,
    lat REAL, lon REAL, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS stations_geo ON stations(lat, lon);
CREATE INDEX IF NOT EXISTS stations_brand ON stations(brand_key);

CREATE TABLE IF NOT EXISTS current_prices (
    station_id TEXT NOT NULL, fuel TEXT NOT NULL, price REAL NOT NULL,
    reported_at TEXT, seen_at TEXT NOT NULL,
    PRIMARY KEY (station_id, fuel)
);
CREATE TABLE IF NOT EXISTS price_history (
    station_id TEXT NOT NULL, fuel TEXT NOT NULL, price REAL NOT NULL, ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ph_lookup ON price_history(fuel, ts);
CREATE INDEX IF NOT EXISTS ph_station ON price_history(station_id, fuel, ts);

-- prices announced in advance (WA publishes tomorrow's prices at 2:30pm)
CREATE TABLE IF NOT EXISTS scheduled_prices (
    station_id TEXT NOT NULL, fuel TEXT NOT NULL, day TEXT NOT NULL, price REAL NOT NULL,
    PRIMARY KEY (station_id, fuel, day)
);

CREATE TABLE IF NOT EXISTS discounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'brand',   -- 'brand' | 'station' | 'any'
    brand TEXT, station_id TEXT,
    cents_off REAL NOT NULL DEFAULT 0,     -- c/L off
    percent_off REAL NOT NULL DEFAULT 0,   -- % off the pump price
    fixed_off REAL NOT NULL DEFAULT 0,     -- $ off the whole fill (e.g. "$5 off when you spend $50")
    min_spend REAL NOT NULL DEFAULT 0,     -- $ needed before the discount applies
    fuels TEXT,                            -- comma separated canonical fuel codes, blank = all
    min_litres REAL NOT NULL DEFAULT 0,
    max_litres REAL,                       -- discount only applies to the first N litres
    valid_from TEXT, valid_until TEXT,     -- YYYY-MM-DD inclusive
    weekdays TEXT,                         -- '0,1,2' (Mon=0), blank = every day
    uses_remaining INTEGER,                -- NULL = unlimited (membership); N = coupon / docket
    stackable INTEGER NOT NULL DEFAULT 0,  -- can combine with one other discount
    notes TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS trips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'regular',  -- 'regular' | 'special'
    vehicle_id INTEGER,                    -- NULL = any vehicle
    weekdays TEXT,                         -- regular: '0,1,2,3,4'
    date TEXT,                             -- special: YYYY-MM-DD (start)
    end_date TEXT,                         -- special: optional last day (multi-day trip)
    round_trip INTEGER NOT NULL DEFAULT 1,
    distance_km REAL,                      -- override; otherwise from waypoints x road factor
    waypoints TEXT NOT NULL DEFAULT '[]',  -- JSON [[lat, lon, "label"], ...]
    detour_km REAL NOT NULL DEFAULT 2.0,
    notes TEXT,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS vehicle_settings (
    vehicle_id INTEGER PRIMARY KEY,
    tank_litres REAL,
    reserve_litres REAL,
    fuels TEXT,                     -- acceptable fuels in preference order e.g. 'DL' or 'U91,E10'
    consumption_override REAL,      -- L/100km
    km_per_day_override REAL,
    level_litres REAL,              -- manual "tank now" reading ...
    level_odometer REAL,            -- ... at this odometer
    level_at TEXT,
    enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS locations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    lat REAL NOT NULL, lon REAL NOT NULL,
    address TEXT,
    is_home INTEGER NOT NULL DEFAULT 0,
    notes TEXT
);

-- A named route between two saved locations (optionally via points), with road geometry if fetched.
CREATE TABLE IF NOT EXISTS location_pairs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    from_id INTEGER NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
    to_id INTEGER NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
    via TEXT NOT NULL DEFAULT '[]',        -- JSON [[lat, lon, "label"], ...]
    geometry TEXT,                         -- JSON [[lat, lon], ...] road route from -> to (simplified)
    distance_km REAL,                      -- one way; road distance if geometry was fetched
    route_source TEXT,                     -- 'osrm' | 'manual' | NULL (straight line x road factor)
    detour_km REAL NOT NULL DEFAULT 1.5,
    notes TEXT
);

-- When the vehicle was towing (switched on/off in the UI). Fills in a period count as towing.
CREATE TABLE IF NOT EXISTS towing_periods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vehicle_id INTEGER NOT NULL,
    start_at TEXT NOT NULL,     -- ISO UTC
    end_at TEXT,                -- NULL = still towing
    factor REAL,                -- the estimate in force when switched on
    note TEXT
);

CREATE TABLE IF NOT EXISTS telemetry_config (
    vehicle_id INTEGER PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    mode TEXT NOT NULL DEFAULT 'ha',       -- 'ha' (WiCAN etc: read HA entities) | 'torque' (Torque Pro upload)
    fuel_entity TEXT,                      -- ha mode: sensor with fuel level
    fuel_unit TEXT,                        -- '%' or 'L'; empty = from HA unit / '%' for Torque
    odometer_entity TEXT,
    location_entity TEXT,                  -- device_tracker/person for position (fill pricing)
    torque_fuel_key TEXT,                  -- torque mode: PID key for fuel (default 2f)
    torque_odometer_key TEXT,
    sensor_capacity_litres REAL,           -- litres at 100 % on the sensor (default: tank size)
    auto_level INTEGER NOT NULL DEFAULT 1, -- use readings as the planner's fuel level
    publish_to_ha INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vehicle_id INTEGER NOT NULL,
    ts TEXT NOT NULL,
    source TEXT,
    fuel_litres REAL, fuel_pct REAL, odometer REAL, lat REAL, lon REAL, speed REAL
);
CREATE INDEX IF NOT EXISTS telemetry_v_ts ON telemetry(vehicle_id, ts);

CREATE TABLE IF NOT EXISTS torque_keys (
    key TEXT PRIMARY KEY, name TEXT, short TEXT, unit TEXT, value REAL, ts TEXT
);

CREATE TABLE IF NOT EXISTS detected_fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vehicle_id INTEGER NOT NULL,
    ts TEXT NOT NULL,
    litres_before REAL, litres_after REAL, litres REAL,
    odometer REAL, lat REAL, lon REAL,
    station_id TEXT, station TEXT, fuel TEXT, price REAL, cost REAL,
    full INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | logged | dismissed
    note TEXT
);

CREATE TABLE IF NOT EXISTS trailers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'other',     -- see energy.TRAILER_KINDS
    mass_kg REAL NOT NULL,                  -- usual loaded mass (ATM when full)
    width_m REAL, height_m REAL, length_m REAL,
    drag_area_m2 REAL,                      -- override; blank = estimated from kind and size
    notes TEXT, active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS provider_state (provider TEXT PRIMARY KEY, last_ok TEXT, last_error TEXT,
    last_error_at TEXT, stations INTEGER, prices INTEGER, data TEXT);
"""

DEFAULT_SETTINGS = {
    "home_lat": "", "home_lon": "", "home_radius_km": "8",
    "market_radius_km": "40",
    "horizon_days": "10",
    "stop_penalty": "1.50",        # $ cost of making a fuel stop (time/detour)
    "min_fill_litres": "15",
    "road_factor": "1.25",          # straight line -> road distance
    "max_price_age_days": "4",
    "drive_start_hour": "7", "drive_end_hour": "19",
    "roundabout_straight_deg": "10",  # navigator: "straight through" if you leave within this many degrees
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


DIESEL_FUELS = ("PDL", "DL", "B20")
PETROL_FUELS = ("P98", "P95", "U91", "E10", "E85", "LPG")


def fuel_list(vset: dict, is_diesel: bool | None = None) -> list[str]:
    """The vehicle's acceptable fuels, most preferred first."""
    default = "DL" if is_diesel else "U91,E10"
    return [f.strip().upper() for f in (vset.get("fuels") or default).split(",") if f.strip()]


def fuel_extra(vset: dict, fuels: list[str] | None = None) -> dict[str, float]:
    """Per fuel: how many c/L more you'll pay for it over the next fuel down your list.
    Stored as JSON in vehicle_settings.fuel_extra; older settings had one '% over the next'
    figure for the first fuel (fuel_tolerance_pct), which maps to about 2.2 c/L per %."""
    fuels = fuels if fuels is not None else fuel_list(vset)
    raw = vset.get("fuel_extra")
    if raw:
        try:
            d = json.loads(raw) if isinstance(raw, str) else dict(raw)
            return {f: max(0.0, float(d.get(f) or 0)) for f in fuels}
        except (ValueError, TypeError, AttributeError):
            pass
    pct = float(vset.get("fuel_tolerance_pct") or 0)     # nothing set: simply the cheapest
    return {f: (round(pct * 2.2, 1) if i == 0 and len(fuels) > 1 else 0.0) for i, f in enumerate(fuels)}


def fuel_bonus(vset: dict, fuels: list[str] | None = None) -> dict[str, float]:
    """c/L each fuel is 'worth' over the last one on the list: the extras added up from the bottom.
    E.g. P98 +5 over P95, P95 +3 over U91, U91 +2 over E10 -> E10 0, U91 2, P95 5, P98 10."""
    fuels = fuels if fuels is not None else fuel_list(vset)
    extra = fuel_extra(vset, fuels)
    out, acc = {}, 0.0
    for i in range(len(fuels) - 1, -1, -1):          # from the bottom of the list up
        if i < len(fuels) - 1:
            acc += extra.get(fuels[i], 0.0)
        out[fuels[i]] = acc
    return out


def choose_fuel(rows: list[dict], fuels: list[str], prefs) -> dict:
    """Of one station's acceptable fuels, the one you'd buy: the lowest price after taking off what
    each fuel is worth to you (`prefs`: {fuel: c/L bonus}, see fuel_bonus); ties go to the fuel
    higher on your list. A number instead of a dict is the old '% dearer' rule for the first fuel."""
    if not isinstance(prefs, dict):
        pct = float(prefs or 0)
        prefs = {f: (pct * 2.2 if i == 0 and len(fuels) > 1 else 0.0) for i, f in enumerate(fuels)}
    rank = {f: i for i, f in enumerate(fuels)}
    return min(rows, key=lambda r: (round(r["price"] - prefs.get(r["fuel"], 0.0), 3), rank.get(r["fuel"], 99)))


def fuel_tolerance(vset: dict) -> dict[str, float]:
    """What to pass as `prefer` to stations_in_bbox / route_check: this vehicle's fuel bonuses."""
    return fuel_bonus(vset)


def brand_key(brand: str | None) -> str:
    """Normalise a brand so '7-Eleven', '7 Eleven' and '7eleven' match."""
    return re.sub(r"[^a-z0-9]", "", (brand or "").lower())


class DB:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.lock = threading.RLock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            from .drivelog import SCHEMA as DRIVE_SCHEMA
            from .tracks import SCHEMA as TRACK_SCHEMA
            self.conn.executescript(DRIVE_SCHEMA)
            dcols = {r[1] for r in self.conn.execute("PRAGMA table_info(drive_points)")}
            for col, typ in (("source", "TEXT"), ("zone", "TEXT"), ("limit_kmh", "REAL")):
                if col not in dcols:
                    self.conn.execute(f"ALTER TABLE drive_points ADD COLUMN {col} {typ}")
            self.conn.execute("UPDATE drive_points SET source='nav:' || session WHERE source IS NULL")
            self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS drive_points_src_t ON drive_points(source, t)")
            self.conn.executescript(TRACK_SCHEMA)
            from .destinations import SCHEMA as DEST_SCHEMA
            self.conn.executescript(DEST_SCHEMA)
            lcols = {r[1] for r in self.conn.execute("PRAGMA table_info(locations)")}
            for col, typ in (("aliases", "TEXT"), ("icon", "TEXT"), ("pin", "TEXT NOT NULL DEFAULT 'auto'")):
                if col not in lcols:
                    self.conn.execute(f"ALTER TABLE locations ADD COLUMN {col} {typ}")
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(trips)")}
            if "towing" not in cols:
                self.conn.execute("ALTER TABLE trips ADD COLUMN towing INTEGER NOT NULL DEFAULT 0")
            vcols = {r[1] for r in self.conn.execute("PRAGMA table_info(vehicle_settings)")}
            for col, typ in (("towing", "INTEGER NOT NULL DEFAULT 0"), ("towing_factor", "REAL"), ("towing_since", "TEXT"),
                             ("level_source", "TEXT"), ("fuel_tolerance_pct", "REAL"),
                             ("mass_kg", "REAL"), ("drag_area_m2", "REAL"), ("trailer_id", "INTEGER"),
                             ("consumption_guess", "REAL"), ("fuel_extra", "TEXT")):
                if col not in vcols:
                    self.conn.execute(f"ALTER TABLE vehicle_settings ADD COLUMN {col} {typ}")
            trcols = {r[1] for r in self.conn.execute("PRAGMA table_info(trailers)")}
            for col in ("hill_drop_kmh", "steep_drop_kmh"):   # towing speed on hills (km/h below the limit)
                if col not in trcols:
                    self.conn.execute(f"ALTER TABLE trailers ADD COLUMN {col} REAL")
            tcols = {r[1] for r in self.conn.execute("PRAGMA table_info(towing_periods)")}
            if "trailer_id" not in tcols:
                self.conn.execute("ALTER TABLE towing_periods ADD COLUMN trailer_id INTEGER")
            if "pair_id" not in cols:
                self.conn.execute("ALTER TABLE trips ADD COLUMN pair_id INTEGER")
                self.conn.execute("ALTER TABLE trips ADD COLUMN reverse INTEGER NOT NULL DEFAULT 0")
            for k, v in DEFAULT_SETTINGS.items():
                self.conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))

    # ---- generic helpers -------------------------------------------------
    def q(self, sql: str, args: Iterable[Any] = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, tuple(args)).fetchall()]

    def q1(self, sql: str, args: Iterable[Any] = ()) -> dict | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql: str, args: Iterable[Any] = ()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, args if isinstance(args, dict) else tuple(args))
            return cur.lastrowid

    # ---- settings --------------------------------------------------------
    def settings(self) -> dict[str, str]:
        return {r["key"]: r["value"] for r in self.q("SELECT key, value FROM settings")}

    def set_settings(self, values: dict[str, Any]) -> None:
        with self.lock:
            for k, v in values.items():
                self.conn.execute("INSERT INTO settings(key, value) VALUES (?, ?) "
                                  "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                                  (k, "" if v is None else str(v)))

    # ---- locations -------------------------------------------------------
    def home(self) -> tuple[float, float] | None:
        """Home = the location flagged is_home, else the legacy home_lat/home_lon settings."""
        r = self.q1("SELECT lat, lon FROM locations WHERE is_home=1 LIMIT 1")
        if r:
            return (r["lat"], r["lon"])
        s = self.settings()
        try:
            return (float(s["home_lat"]), float(s["home_lon"]))
        except (KeyError, ValueError, TypeError):
            return None

    def pair_path(self, pair_id: int, reverse: bool = False) -> tuple[list[tuple[float, float]], float | None, dict] | None:
        """(path from -> to, road km one way or None, pair row)."""
        import json as _json
        p = self.q1("""SELECT p.*, a.name from_name, a.lat from_lat, a.lon from_lon,
                              b.name to_name, b.lat to_lat, b.lon to_lon
                       FROM location_pairs p JOIN locations a ON a.id=p.from_id JOIN locations b ON b.id=p.to_id
                       WHERE p.id=?""", (pair_id,))
        if not p:
            return None
        if p.get("geometry"):
            path = [tuple(x[:2]) for x in _json.loads(p["geometry"])]
        else:
            via = [tuple(map(float, v[:2])) for v in _json.loads(p.get("via") or "[]")]
            path = [(p["from_lat"], p["from_lon"])] + via + [(p["to_lat"], p["to_lon"])]
        if reverse:
            path = path[::-1]
        return path, p.get("distance_km") if p.get("route_source") else None, p

    # ---- price ingestion -------------------------------------------------
    def upsert_stations(self, stations: Iterable[dict]) -> int:
        now = iso(utcnow())
        n = 0
        with self.lock:
            self.conn.execute("BEGIN")
            try:
                for s in stations:
                    self.conn.execute(
                        """INSERT INTO stations(id, provider, name, brand, brand_key, address, postcode, state, lat, lon, updated_at)
                           VALUES (:id, :provider, :name, :brand, :brand_key, :address, :postcode, :state, :lat, :lon, :now)
                           ON CONFLICT(id) DO UPDATE SET name=excluded.name, brand=excluded.brand,
                             brand_key=excluded.brand_key, address=excluded.address, postcode=excluded.postcode,
                             state=excluded.state, lat=excluded.lat, lon=excluded.lon, updated_at=excluded.updated_at""",
                        {**{"address": None, "postcode": None, "state": None}, **s,
                         "brand_key": brand_key(s.get("brand")), "now": now})
                    n += 1
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return n

    def record_prices(self, prices: Iterable[dict]) -> int:
        """prices: dicts with station_id, fuel, price (c/L), reported_at (ISO, optional).
        Updates current_prices and appends to price_history only when the price changed."""
        now = iso(utcnow())
        changed = 0
        with self.lock:
            self.conn.execute("BEGIN")
            try:
                for p in prices:
                    if p.get("price") is None or not (30 <= p["price"] <= 900):
                        continue  # unavailable / junk (QLD uses 9999 for "not sold")
                    cur = self.conn.execute("SELECT price FROM current_prices WHERE station_id=? AND fuel=?",
                                            (p["station_id"], p["fuel"])).fetchone()
                    ts = p.get("reported_at") or now
                    if cur is None or abs(cur["price"] - p["price"]) > 0.049:
                        self.conn.execute("INSERT INTO price_history(station_id, fuel, price, ts) VALUES (?,?,?,?)",
                                          (p["station_id"], p["fuel"], p["price"], ts))
                        changed += 1
                    self.conn.execute(
                        """INSERT INTO current_prices(station_id, fuel, price, reported_at, seen_at) VALUES (?,?,?,?,?)
                           ON CONFLICT(station_id, fuel) DO UPDATE SET price=excluded.price,
                             reported_at=excluded.reported_at, seen_at=excluded.seen_at""",
                        (p["station_id"], p["fuel"], p["price"], ts, now))
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return changed

    def record_scheduled(self, prices: Iterable[dict]) -> None:
        with self.lock:
            for p in prices:
                self.conn.execute("INSERT OR REPLACE INTO scheduled_prices(station_id, fuel, day, price) VALUES (?,?,?,?)",
                                  (p["station_id"], p["fuel"], p["day"], p["price"]))

    def prune(self, history_days: int) -> None:
        cutoff = iso(utcnow() - timedelta(days=history_days))
        today = utcnow().date().isoformat()
        self.x("DELETE FROM price_history WHERE ts < ?", (cutoff,))
        self.x("DELETE FROM scheduled_prices WHERE day < ?", (today,))
        self.x("DELETE FROM telemetry WHERE ts < ?", (cutoff,))

    def provider_status(self, provider: str, ok: bool, error: str | None = None, **counts) -> None:
        now = iso(utcnow())
        if ok:
            self.x("""INSERT INTO provider_state(provider, last_ok, stations, prices) VALUES (?,?,?,?)
                      ON CONFLICT(provider) DO UPDATE SET last_ok=excluded.last_ok,
                      stations=excluded.stations, prices=excluded.prices""",
                   (provider, now, counts.get("stations"), counts.get("prices")))
        else:
            self.x("""INSERT INTO provider_state(provider, last_error, last_error_at) VALUES (?,?,?)
                      ON CONFLICT(provider) DO UPDATE SET last_error=excluded.last_error,
                      last_error_at=excluded.last_error_at""", (provider, (error or "")[:500], now))

    def provider_data(self, provider: str) -> dict:
        r = self.q1("SELECT data FROM provider_state WHERE provider=?", (provider,))
        return json.loads(r["data"]) if r and r["data"] else {}

    def set_provider_data(self, provider: str, data: dict) -> None:
        self.x("""INSERT INTO provider_state(provider, data) VALUES (?, ?)
                  ON CONFLICT(provider) DO UPDATE SET data=excluded.data""", (provider, json.dumps(data)))

    # ---- queries used by the planner -------------------------------------
    def stations_in_bbox(self, bbox: tuple[float, float, float, float], fuels: list[str],
                         max_age_days: float, prefer: dict | float | None = None) -> list[dict]:
        """Current prices for `fuels` in the box, one row per (station, fuel). With `prefer`
        it is one row per station: the fuel you'd actually buy there (see choose_fuel)."""
        rows = self._stations_in_bbox(bbox, fuels, max_age_days)
        if prefer is None:
            return rows
        by: dict[str, list[dict]] = {}
        for r in rows:
            by.setdefault(r["id"], []).append(r)
        return [choose_fuel(rs, fuels, prefer) for rs in by.values()]

    def _stations_in_bbox(self, bbox, fuels, max_age_days) -> list[dict]:
        min_lat, max_lat, min_lon, max_lon = bbox
        cutoff = iso(utcnow() - timedelta(days=max_age_days))
        marks = ",".join("?" * len(fuels))
        return self.q(
            f"""SELECT s.*, p.fuel, p.price, p.reported_at FROM stations s
                JOIN current_prices p ON p.station_id = s.id
                WHERE s.lat BETWEEN ? AND ? AND s.lon BETWEEN ? AND ? AND p.fuel IN ({marks})
                  AND COALESCE(p.reported_at, p.seen_at) >= ?""",
            [min_lat, max_lat, min_lon, max_lon, *fuels, cutoff])

    def history_for(self, station_ids: list[str], fuel: str, since: datetime) -> list[dict]:
        """History rows plus the last price before `since` for each station (so the series has a starting value)."""
        if not station_ids:
            return []
        out: list[dict] = []
        sid_marks = ",".join("?" * len(station_ids))
        out += self.q(f"""SELECT station_id, price, ts FROM price_history
                          WHERE fuel=? AND ts >= ? AND station_id IN ({sid_marks}) ORDER BY ts""",
                      [fuel, iso(since), *station_ids])
        out += self.q(f"""SELECT h.station_id, h.price, h.ts FROM price_history h
                          JOIN (SELECT station_id, MAX(ts) mts FROM price_history
                                WHERE fuel=? AND ts < ? AND station_id IN ({sid_marks}) GROUP BY station_id) m
                          ON m.station_id = h.station_id AND m.mts = h.ts
                          WHERE h.fuel=?""",
                      [fuel, iso(since), *station_ids, fuel])
        out.sort(key=lambda r: r["ts"])
        return out
