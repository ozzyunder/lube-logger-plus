"""Running costs other than fuel: servicing, repairs, tyres, registration, CTP, insurance, ...

Each cost is an invoice/receipt with line items (parts, labour, fees) and optional attachments.
Fuelwise is the record of truth for these; every cost is also mirrored into LubeLogger as a
service / repair / upgrade / tax record (total + line items in the notes) so LubeLogger's own
views and backups stay complete.
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, datetime, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS costs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vehicle_id INTEGER NOT NULL,
    date TEXT NOT NULL,                 -- YYYY-MM-DD (invoice / payment date)
    odometer REAL,
    category TEXT NOT NULL,
    title TEXT,                         -- e.g. "180,000 km service"
    vendor TEXT,
    reference TEXT,                     -- invoice / policy / rego number
    total REAL NOT NULL,                -- incl. GST
    gst REAL,
    period_start TEXT, period_end TEXT, -- for registration, CTP, insurance, ...
    notes TEXT,
    ll_kind TEXT, ll_id INTEGER, ll_error TEXT,
    created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS costs_vehicle_date ON costs(vehicle_id, date);
CREATE TABLE IF NOT EXISTS cost_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cost_id INTEGER NOT NULL REFERENCES costs(id) ON DELETE CASCADE,
    sort INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'part',  -- part | labour | fee | other
    description TEXT NOT NULL,
    part_no TEXT,
    qty REAL, unit_price REAL,
    amount REAL NOT NULL                -- line total incl. GST
);
CREATE TABLE IF NOT EXISTS attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cost_id INTEGER,                    -- NULL while a scanned file waits to be saved with a cost
    filename TEXT, mime TEXT, size INTEGER, path TEXT NOT NULL,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS notify_settings (key TEXT PRIMARY KEY, value TEXT);
-- one row per renewal (cost + cover end) per reminder step per channel: sent (email/ha) or dismissed (popup)
CREATE TABLE IF NOT EXISTS reminder_log (
    cost_id INTEGER NOT NULL, period_end TEXT NOT NULL, lead INTEGER NOT NULL, channel TEXT NOT NULL,
    at TEXT, PRIMARY KEY (cost_id, period_end, lead, channel)
);
"""

NOTIFY_DEFAULTS = {"remind_days": "30,7,1", "popup": "1", "email_to": "", "ha_targets": "", "send_hour": "9", "app_url": ""}

# category -> (label, LubeLogger record type, "renewal" (has a cover period))
CATEGORIES: dict[str, tuple[str, str, bool]] = {
    "service": ("Service", "servicerecords", False),
    "repair": ("Repair", "repairrecords", False),
    "tyres": ("Tyres", "servicerecords", False),
    "parts": ("Parts & DIY", "repairrecords", False),
    "upgrade": ("Accessories / upgrade", "upgraderecords", False),
    "registration": ("Registration", "taxrecords", True),
    "ctp": ("CTP (green slip)", "taxrecords", True),
    "insurance": ("Insurance", "taxrecords", True),
    "roadside": ("Roadside assistance", "taxrecords", True),
    "inspection": ("Inspection / pink slip / RWC", "taxrecords", False),
    "tolls": ("Tolls", "taxrecords", False),
    "parking": ("Parking", "taxrecords", False),
    "cleaning": ("Cleaning / detailing", "servicerecords", False),
    "finance": ("Finance / loan", "taxrecords", False),
    "fines": ("Fines", "taxrecords", False),
    "other": ("Other", "taxrecords", False),
}
ITEM_KINDS = ("part", "labour", "fee", "other")
LL_WITH_ODOMETER = {"servicerecords", "repairrecords", "upgraderecords"}


def ensure_schema(db) -> None:
    with db.lock:
        db.conn.executescript(SCHEMA)
        cols = {r[1] for r in db.conn.execute("PRAGMA table_info(costs)")}
        if "remind_days" not in cols:   # per-renewal reminder steps, e.g. "60,14,2"; NULL = the default
            db.conn.execute("ALTER TABLE costs ADD COLUMN remind_days TEXT")
        db.conn.commit()


def parse_days(s) -> list[int]:
    """'30, 7,1' -> [30, 7, 1]; raises ValueError on junk."""
    out = set()
    for part in str(s or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        d = int(part)
        if not 0 <= d <= 365:
            raise ValueError("reminder days must be 0-365")
        out.add(d)
    return sorted(out, reverse=True)


def notify_settings(db) -> dict:
    s = dict(NOTIFY_DEFAULTS)
    s.update({r["key"]: r["value"] for r in db.q("SELECT key, value FROM notify_settings")})
    return s


def due_reminders(db, today: date, default_days: list[int]) -> list[dict]:
    """Renewals that have crossed a reminder step. `lead` is the step crossed most recently
    (days before expiry; -1 once expired), so each step notifies once."""
    out = []
    for r in renewals(db, None, today):
        try:
            steps = parse_days(r.get("remind_days")) or default_days
        except ValueError:
            steps = default_days
        left = r["days_left"]
        if left < 0:
            lead = -1
        else:
            crossed = [d for d in steps if left <= d]
            if not crossed:
                continue
            lead = min(crossed)
        when = ("expired " + (f"{-left} days ago" if left < -1 else "yesterday") if left < 0
                else "expires today" if left == 0 else "expires tomorrow" if left == 1 else f"expires in {left} days")
        out.append({**r, "lead": lead, "when": when})
    return out


def reminder_done(db, r: dict, channel: str) -> bool:
    return bool(db.q1("SELECT 1 FROM reminder_log WHERE cost_id=? AND period_end=? AND lead=? AND channel=?",
                      (r["cost_id"], r["period_end"], r["lead"], channel)))


def mark_reminder(db, r: dict, channel: str, at: str) -> None:
    db.x("INSERT OR IGNORE INTO reminder_log(cost_id, period_end, lead, channel, at) VALUES (?,?,?,?,?)",
         (r["cost_id"], r["period_end"], r["lead"], channel, at))


def label(cat: str) -> str:
    return CATEGORIES.get(cat, (cat.title(), "", False))[0]


def is_renewal(cat: str) -> bool:
    return CATEGORIES.get(cat, ("", "", False))[2]


def get_cost(db, cid: int) -> dict | None:
    c = db.q1("SELECT * FROM costs WHERE id=?", (cid,))
    if not c:
        return None
    c["items"] = db.q("SELECT * FROM cost_items WHERE cost_id=? ORDER BY sort, id", (cid,))
    c["attachments"] = db.q("SELECT id, filename, mime, size, created_at FROM attachments WHERE cost_id=?", (cid,))
    c["category_label"] = label(c["category"])
    return c


def list_costs(db, vehicle_id: int | None = None, since: str | None = None, until: str | None = None,
               category: str | None = None) -> list[dict]:
    sql, args = "SELECT * FROM costs WHERE 1=1", []
    for cond, val in (("vehicle_id=?", vehicle_id), ("date>=?", since), ("date<=?", until), ("category=?", category)):
        if val is not None:
            sql += " AND " + cond
            args.append(val)
    rows = db.q(sql + " ORDER BY date DESC, id DESC", args)
    counts = {r["cost_id"]: r["n"] for r in db.q("SELECT cost_id, COUNT(*) n FROM cost_items GROUP BY cost_id")}
    files = {r["cost_id"]: r["n"] for r in db.q("SELECT cost_id, COUNT(*) n FROM attachments WHERE cost_id IS NOT NULL GROUP BY cost_id")}
    for r in rows:
        r["category_label"] = label(r["category"])
        r["items_count"] = counts.get(r["id"], 0)
        r["files_count"] = files.get(r["id"], 0)
    return rows


def save_items(db, cid: int, items: list[dict]) -> None:
    db.x("DELETE FROM cost_items WHERE cost_id=?", (cid,))
    for i, it in enumerate(items):
        db.x("""INSERT INTO cost_items(cost_id, sort, kind, description, part_no, qty, unit_price, amount)
                VALUES (?,?,?,?,?,?,?,?)""",
             (cid, i, it.get("kind") or "part", it["description"], it.get("part_no"), it.get("qty"),
              it.get("unit_price"), it["amount"]))


# ---------------------------------------------------------------- LubeLogger mirror
def ll_payload(c: dict, items: list[dict]) -> dict:
    lines = [f"{it['description']}" + (f" [{it['part_no']}]" if it.get("part_no") else "") +
             (f" {it['qty']:g} x ${it['unit_price']:.2f}" if it.get("qty") and it.get("unit_price") is not None else "") +
             f" = ${it['amount']:.2f}" for it in items]
    head = [x for x in (c.get("vendor"), c.get("reference") and f"Ref {c['reference']}") if x]
    if c.get("period_start") or c.get("period_end"):
        head.append(f"Cover {c.get('period_start') or '?'} to {c.get('period_end') or '?'}")
    notes = "\n".join(head + lines + ([c["notes"]] if c.get("notes") else []) +
                      [f"(Fuelwise cost #{c['id']}, line items and invoice in Fuelwise)"])
    desc = c.get("title") or " ".join(x for x in (label(c["category"]), c.get("vendor") and f"- {c['vendor']}") if x)
    body = {"date": c["date"], "description": desc[:200], "cost": round(float(c["total"]), 2), "notes": notes,
            "tags": c["category"]}
    kind = CATEGORIES.get(c["category"], ("", "taxrecords", False))[1]
    if kind in LL_WITH_ODOMETER:
        body["odometer"] = int(c["odometer"] or 0)
    return {"kind": kind, "body": body}


# ---------------------------------------------------------------- renewals
def renewals(db, vehicle_ids: list[int] | None = None, today: date | None = None, warn_days: int = 30) -> list[dict]:
    """Latest cover per (vehicle, renewal category) with days left."""
    today = today or date.today()
    rows = db.q("""SELECT * FROM costs WHERE period_end IS NOT NULL AND period_end != ''
                   ORDER BY period_end DESC""")
    seen, out = set(), []
    for r in rows:
        if vehicle_ids is not None and r["vehicle_id"] not in vehicle_ids:
            continue
        key = (r["vehicle_id"], r["category"])
        if key in seen or not is_renewal(r["category"]):
            continue
        seen.add(key)
        try:
            end = date.fromisoformat(r["period_end"])
        except ValueError:
            continue
        left = (end - today).days
        out.append({"cost_id": r["id"], "vehicle_id": r["vehicle_id"], "category": r["category"],
                    "label": label(r["category"]), "vendor": r["vendor"], "period_end": r["period_end"],
                    "days_left": left, "last_cost": r["total"], "remind_days": r.get("remind_days"),
                    "reference": r["reference"], "period_start": r["period_start"],
                    "status": "expired" if left < 0 else "due" if left <= warn_days else "ok"})
    return sorted(out, key=lambda x: x["days_left"])


# ---------------------------------------------------------------- reports
def _month(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def _spread(total: float, start: date, end: date) -> dict[str, float]:
    """Split an amount across months in proportion to days covered."""
    days = (end - start).days + 1
    if days <= 0:
        return {_month(start): total}
    out: dict[str, float] = defaultdict(float)
    d = start
    while d <= end:
        last = date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])
        seg_end = min(last, end)
        out[_month(d)] += total * ((seg_end - d).days + 1) / days
        d = seg_end + timedelta(days=1)
    return out


def report(costs: list[dict], fuel: list[dict], since: date, until: date, spread_renewals: bool = True,
           km: float | None = None, categories: set[str] | None = None) -> dict:
    """Totals by month and category. `fuel`: [{date: date, cost: float, litres: float}].
    Renewals (rego, CTP, insurance...) are spread over their cover period when asked, so a yearly
    bill counts 1/12 a month."""
    months = []
    d = date(since.year, since.month, 1)
    while d <= until:
        months.append(_month(d))
        d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    grid: dict[str, dict[str, float]] = {m: defaultdict(float) for m in months}

    def add(m: str, cat: str, amt: float):
        if m in grid:
            grid[m][cat] += amt

    want = (lambda cat: True) if not categories else (lambda cat: cat in categories)
    entries = []
    for c in costs:
        if not want(c["category"]):
            continue
        try:
            cd = date.fromisoformat(c["date"])
        except ValueError:
            continue
        if since <= cd <= until:
            entries.append({"type": "cost", "id": c["id"], "date": c["date"], "category": c["category"],
                            "label": label(c["category"]), "title": c.get("title"), "vendor": c.get("vendor"),
                            "odometer": c.get("odometer"), "total": round(float(c["total"]), 2),
                            "vehicle_id": c.get("vehicle_id"), "period_end": c.get("period_end"),
                            "files": c.get("files_count") or 0, "ll_error": c.get("ll_error")})
        if spread_renewals and is_renewal(c["category"]) and c.get("period_start") and c.get("period_end"):
            try:
                ps, pe = date.fromisoformat(c["period_start"]), date.fromisoformat(c["period_end"])
            except ValueError:
                ps = pe = None
            if ps and pe and pe >= ps:
                cs, ce = max(ps, since), min(pe, until)     # only the part of the cover inside the period
                if ce >= cs:
                    part = float(c["total"]) * ((ce - cs).days + 1) / ((pe - ps).days + 1)
                    for m, amt in _spread(part, cs, ce).items():
                        add(m, c["category"], amt)
                continue
        if since <= cd <= until:
            add(_month(cd), c["category"], float(c["total"]))
    for f in fuel if want("fuel") else []:
        if since <= f["date"] <= until:
            add(_month(f["date"]), "fuel", float(f["cost"] or 0))
            entries.append({"type": "fuel", "id": f.get("id"), "date": f["date"].isoformat(), "category": "fuel", "label": "Fuel",
                            "odometer": f.get("odometer"), "litres": round(float(f.get("litres") or 0), 2),
                            "total": round(float(f["cost"] or 0), 2), "vehicle_id": f.get("vehicle_id"),
                            "price_cpl": round(100 * f["cost"] / f["litres"], 1) if f.get("litres") else None,
                            "full": f.get("full"), "missed": f.get("missed"), "tags": f.get("tags") or ""})
    entries.sort(key=lambda e: (e["date"], e.get("odometer") or 0), reverse=True)
    by_cat: dict[str, float] = defaultdict(float)
    for m in months:
        for cat, v in grid[m].items():
            by_cat[cat] += v
    total = sum(by_cat.values())
    fixed = sum(v for k, v in by_cat.items() if is_renewal(k) or k == "finance")
    n_months = max(1.0, ((until - since).days + 1) / 30.4375)   # a quarter = 3, a custom fortnight counts as one
    return {
        "months": [{"month": m, "total": round(sum(grid[m].values()), 2),
                    "by_category": {k: round(v, 2) for k, v in grid[m].items() if abs(v) >= 0.005}} for m in months],
        "by_category": sorted(({"category": k, "label": "Fuel" if k == "fuel" else label(k), "total": round(v, 2),
                                "share": round(100 * v / total, 1) if total else 0} for k, v in by_cat.items()),
                              key=lambda x: -x["total"]),
        "total": round(total, 2), "fuel": round(by_cat.get("fuel", 0.0), 2),
        "fixed": round(fixed, 2), "per_month": round(total / n_months, 2),
        "km": round(km) if km else None, "per_km": round(total / km, 3) if km else None,
        "fuel_litres": round(sum(f.get("litres") or 0 for f in fuel if since <= f["date"] <= until), 1) if want("fuel") else 0,
        "days": (until - since).days + 1,
        "entries": entries,
    }
