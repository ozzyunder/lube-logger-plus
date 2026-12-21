"""Uploads from the Fuelwise Android app: GPS fixes and OBD2 readings for a trip, recorded in the background
while the phone is connected to a car's Bluetooth (head unit). Fixes go into drive_points (source
`app:<device>`), so the drive log builds drives from them like any other source; OBD readings go into
obd_samples, and the fuel level / odometer into the usual telemetry pipeline."""
from __future__ import annotations

from datetime import datetime

SCHEMA = """
CREATE TABLE IF NOT EXISTS obd_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vehicle_id INTEGER, device TEXT, trip TEXT, t TEXT NOT NULL,
    speed_kmh REAL, rpm REAL, fuel_pct REAL, fuel_litres REAL, fuel_rate_lph REAL, maf_gps REAL,
    load_pct REAL, coolant_c REAL, intake_c REAL, map_kpa REAL, odometer REAL, voltage REAL,
    UNIQUE(device, t)
);
CREATE INDEX IF NOT EXISTS obd_samples_v_t ON obd_samples(vehicle_id, t);
CREATE TABLE IF NOT EXISTS app_devices (
    device TEXT PRIMARY KEY, name TEXT, last_seen TEXT, last_vehicle INTEGER, app_version TEXT,
    last_trip TEXT, obd TEXT
);
"""
OBD_COLS = ["speed_kmh", "rpm", "fuel_pct", "fuel_litres", "fuel_rate_lph", "maf_gps", "load_pct", "coolant_c",
            "intake_c", "map_kpa", "odometer", "voltage"]
MAX_GAP_S = 30          # fuel-rate readings further apart than this don't count as covering the gap


def ensure_schema(db) -> None:
    with db.lock:
        db.conn.executescript(SCHEMA)
        cols = {r[1] for r in db.conn.execute("PRAGMA table_info(drives)")}
        for col in ("obd_litres", "obd_cover"):
            if col not in cols:
                db.conn.execute(f"ALTER TABLE drives ADD COLUMN {col} REAL")
        db.conn.commit()


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def fuel_used(samples: list[dict], start: str, end: str) -> tuple[float | None, float]:
    """Litres burnt between start and end from the fuel-rate PID (trapezoid), and the share of the time
    the readings cover (0-1). None when the car doesn't report fuel rate."""
    rows = [s for s in samples if s.get("fuel_rate_lph") is not None and start <= s["t"] <= end]
    if len(rows) < 2:
        return None, 0.0
    total, covered = 0.0, 0.0
    for a, b in zip(rows, rows[1:]):
        dt = (_t(b["t"]) - _t(a["t"])).total_seconds()
        if 0 < dt <= MAX_GAP_S:
            total += (a["fuel_rate_lph"] + b["fuel_rate_lph"]) / 2 * dt / 3600
            covered += dt
    span = (_t(end) - _t(start)).total_seconds()
    return (round(total, 3) if covered else None), (round(min(1.0, covered / span), 2) if span > 0 else 0.0)
