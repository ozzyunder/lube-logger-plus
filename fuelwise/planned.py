"""Planned drives: one-off journeys entered ahead of time (Sydney → Newcastle tomorrow and back,
Sydney → Brisbane next week) so the planner can say where and how much to fill before and during them.
The road route is fetched once when the drive is saved and stored on the row (see app.py)."""
from __future__ import annotations

SCHEMA = """
CREATE TABLE IF NOT EXISTS planned_drives (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vehicle_id INTEGER,
    date TEXT NOT NULL,                 -- YYYY-MM-DD, local
    depart TEXT,                        -- HH:MM, optional
    from_name TEXT, from_lat REAL NOT NULL, from_lon REAL NOT NULL,
    to_name TEXT, to_lat REAL NOT NULL, to_lon REAL NOT NULL,
    round_trip INTEGER NOT NULL DEFAULT 0,
    return_date TEXT, return_depart TEXT,
    towing INTEGER NOT NULL DEFAULT 0,
    detour_km REAL NOT NULL DEFAULT 3,
    notes TEXT,
    route TEXT,                         -- {"out": {path, km, min, factor}, "back": {...}}
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS planned_drives_date ON planned_drives(date);
"""


def ensure_schema(db) -> None:
    with db.lock:
        db.conn.executescript(SCHEMA)
        db.conn.commit()


def upcoming(db, vid: int | None, today: str) -> list[dict]:
    """Drives that haven't finished yet (the return leg counts), soonest first."""
    return db.q("""SELECT * FROM planned_drives
                   WHERE (vehicle_id IS NULL OR vehicle_id = ? OR ? IS NULL)
                     AND MAX(date, COALESCE(return_date, date)) >= ?
                   ORDER BY date, COALESCE(depart, '08:00')""", (vid, vid, today))
