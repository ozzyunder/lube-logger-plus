"""Wholesale ("refinery") price trend: which way pump prices are likely to move next week.

Australian pump prices follow the *terminal gate price* (TGP), the wholesale price at the
fuel terminal, with a lag of about a week. The TGP in turn follows Singapore refined-product
prices, which follow crude oil. We use the free daily series:

* AIP average TGPs for diesel and unleaded per capital city (daily spreadsheet, since 2004),
* Brent crude (US$/bbl) and the AUD/USD rate from FRED, latest AUD rate from Frankfurter (ECB),

and fit, per city and product, a small linear model of the TGP change over the next 7 days from
the last 7 days' change in crude (converted to Australian cents a litre incl. GST) and in the
TGP itself. Fitted on 2012-2023, it called the direction of the next week's TGP move right about
79 % of the time on 2024-2026 when both moves were at least 1 c/L.

The pump-price outlook adds how far the local retail margin over TGP sits from its usual level
(a squeezed margin tends to be restored), when we have enough of our own price history.
"""
from __future__ import annotations

import csv
import io
import logging
import re
import statistics
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, timedelta, timezone

import httpx

from . import user_agent

from .db import DB

log = logging.getLogger("fuelwise.wholesale")

AIP_PAGE = "https://aip.com.au/resources/historical-ulp-and-diesel-tgp-data/"
FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={}&cosd=2011-11-01"
FX_LATEST = "https://api.frankfurter.dev/v1/latest?base=USD&symbols=AUD"
# Brent daily spot (the series FRED republishes): EIA's weekly-row table, no key needed. FRED's CSV
# download now answers 403 to scripts (Dec 2026), so it is only tried as a fallback.
EIA_BRENT = "https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s=RBRTE&f=D"
FX_HISTORY = "https://api.frankfurter.dev/v1/{start}..?from=USD&to=AUD"
_MONTHS = {m: i for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}
MAX_XLSX = 15 * 1024 * 1024
LITRES_PER_BBL = 158.987
GST = 1.1
HORIZON = 7
FIT_FROM = date(2012, 1, 1)
THRESHOLD = 1.5          # c/L: smaller expected moves are "steady"

CITIES = ["Sydney", "Melbourne", "Brisbane", "Adelaide", "Perth", "Darwin", "Hobart"]
CITY_POS = {"Sydney": (-33.87, 151.21), "Melbourne": (-37.81, 144.96), "Brisbane": (-27.47, 153.03),
            "Adelaide": (-34.93, 138.60), "Perth": (-31.95, 115.86), "Darwin": (-12.46, 130.84), "Hobart": (-42.88, 147.33)}
# Fuels with a wholesale outlook. Premium diesel isn't listed: it tracks diesel move for move (NSW, Dec 2026:
# daily moves correlate 0.93, premium a steady +3 c/L), so the diesel card covers it and quotes the premium.
OUTLOOK_FUELS = ["DL", "U91", "E10", "P95", "P98"]


def nearest_city(lat: float, lon: float) -> str:
    from .geo import haversine_km
    return min(CITIES, key=lambda c: haversine_km(lat, lon, *CITY_POS[c]))
STATE_CITY = {"NSW": "Sydney", "ACT": "Sydney", "VIC": "Melbourne", "QLD": "Brisbane", "SA": "Adelaide",
              "WA": "Perth", "NT": "Darwin", "TAS": "Hobart"}
SHEETS = {"Petrol TGP": "ulp", "Diesel TGP": "diesel"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS tgp (day TEXT NOT NULL, product TEXT NOT NULL, city TEXT NOT NULL, price REAL NOT NULL,
                                PRIMARY KEY (day, product, city));
CREATE TABLE IF NOT EXISTS crude (day TEXT PRIMARY KEY, brent_usd REAL, audusd REAL);
"""


def product_for(fuel: str) -> str | None:
    """AIP series a retail fuel tracks: diesel for DL/PDL/B20, unleaded for petrol grades."""
    f = (fuel or "").upper()
    if f in ("DL", "PDL", "B20"):
        return "diesel"
    if f in ("U91", "E10", "P95", "P98", "E85"):
        return "ulp"
    return None


def state_at(lat: float, lon: float) -> str:
    """Rough Australian state for a point (good enough to pick the capital-city TGP series)."""
    if lat < -39.3:
        return "TAS"
    if lon < 129:
        return "WA"
    if lon < 138:
        return "NT" if lat > -26 else "SA"
    if lon < 141:
        return "QLD" if lat > -26 else "SA"
    if lat > -28.17 or (lon < 151.6 and lat > -29.0):
        return "QLD"
    if lon >= 148.2:   # straight border from near Corryong to Cape Howe
        return "VIC" if lat < -36.8 - (lon - 148.2) * 0.4 else "NSW"
    if lat < -36.1 or (lon < 144.5 and lat < -34.0):   # roughly the Murray
        return "VIC"
    return "NSW"


def city_for(state: str | None) -> str | None:
    return STATE_CITY.get((state or "").upper())


# ------------------------------------------------------------------ parsing
_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _xml(z: zipfile.ZipFile, name: str) -> ET.Element:
    """Parse one part of the workbook; spreadsheet XML never needs a DTD, so refuse any (no entity tricks)."""
    raw = z.read(name)
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise ValueError(f"unexpected DTD in {name}")
    return ET.fromstring(raw)
_RELNS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def parse_tgp_xlsx(data: bytes) -> list[tuple[str, str, str, float]]:
    """(day ISO, product, city, c/L) rows from the AIP spreadsheet, using only the standard library."""
    z = zipfile.ZipFile(io.BytesIO(data))
    strings: list[str] = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in _xml(z, "xl/sharedStrings.xml").findall("m:si", _NS):
            strings.append("".join(t.text or "" for t in si.iter("{%s}t" % _NS["m"])))
    wb = _xml(z, "xl/workbook.xml")
    rels = _xml(z, "xl/_rels/workbook.xml.rels")
    target = {r.get("Id"): r.get("Target") for r in rels}
    out = []
    for sh in wb.find("m:sheets", _NS):
        product = SHEETS.get(sh.get("name", ""))
        if not product:
            continue
        path = target[sh.get(_RELNS)].lstrip("/")
        path = path if path.startswith("xl/") else "xl/" + path
        header: dict[str, str] = {}
        for row in _xml(z, path).find("m:sheetData", _NS).findall("m:row", _NS):
            cells = {}
            for c in row.findall("m:c", _NS):
                v = c.find("m:v", _NS)
                if v is None or v.text is None:
                    continue
                val = strings[int(v.text)] if c.get("t") == "s" else v.text
                cells[re.sub(r"\d", "", c.get("r", ""))] = val
            if not header:
                header = {col: v.strip() for col, v in cells.items() if v.strip() in CITIES}
                continue
            try:
                day = date(1899, 12, 30) + timedelta(days=int(float(cells["A"])))
            except (KeyError, ValueError):
                continue
            for col, city in header.items():
                try:
                    out.append((day.isoformat(), product, city, float(cells[col])))
                except (KeyError, ValueError):
                    pass
    return out


def parse_fred(text: str) -> dict[str, float]:
    out = {}
    for row in csv.reader(io.StringIO(text)):
        if len(row) == 2:
            try:
                date.fromisoformat(row[0])
                out[row[0]] = float(row[1])
            except ValueError:
                pass
    return out


def parse_eia_weekly(html: str) -> dict[str, float]:
    """EIA 'daily' history page: one row per week ("2026 Dec-14 to Dec-18") with Monday..Friday prices."""
    out: dict[str, float] = {}
    for m in re.finditer(r"<td class='B6'>(?:&nbsp;)*\s*(\d{4})\s+([A-Z][a-z]{2})-\s*(\d{1,2})\s+to[^<]*</td>(.*?)</tr>", html, re.S):
        year, mon, day, cells = int(m.group(1)), _MONTHS.get(m.group(2)), int(m.group(3)), m.group(4)
        if not mon:
            continue
        try:
            start = date(year, mon, day)
        except ValueError:
            continue
        for i, v in enumerate(re.findall(r"<td class='B3'>([^<]*)</td>", cells)[:5]):
            try:
                out[(start + timedelta(days=i)).isoformat()] = float(v)
            except ValueError:
                pass
    return out


def parse_fx_history(j: dict) -> dict[str, float]:
    """Frankfurter USD->AUD history as AUD/USD (US$ per A$), the way FRED's DEXUSAL quotes it."""
    out = {}
    for d, r in (j.get("rates") or {}).items():
        try:
            out[d] = round(1 / float(r["AUD"]), 5)
        except (KeyError, ValueError, ZeroDivisionError):
            pass
    return out


# ------------------------------------------------------------------ refresh
def ensure_schema(db: DB) -> None:
    with db.lock:
        db.conn.executescript(SCHEMA)


async def refresh(db: DB, client: httpx.AsyncClient) -> dict:
    """Download whatever is new. Returns counts; raises on total failure."""
    ensure_schema(db)
    state = db.provider_data("wholesale")
    res = {"tgp_rows": 0, "crude_days": 0, "errors": []}

    try:
        page = (await client.get(AIP_PAGE, headers={"User-Agent": user_agent()}, follow_redirects=True)).text
        links = re.findall(r'https://aip\.com\.au/wp-content/uploads/[^"\']*AIP_TGP_Data_[^"\']+\.xlsx', page)
        if not links:
            raise ValueError("no AIP_TGP_Data spreadsheet link on the AIP page")
        link = links[0]
        if link != state.get("aip_link"):
            r = await client.get(link, headers={"User-Agent": user_agent()}, follow_redirects=True)
            r.raise_for_status()
            if len(r.content) > MAX_XLSX:
                raise ValueError(f"AIP spreadsheet unexpectedly large ({len(r.content)} bytes)")
            rows = parse_tgp_xlsx(r.content)
            if not rows:
                raise ValueError("AIP spreadsheet had no TGP rows")
            with db.lock:
                db.conn.executemany("INSERT OR REPLACE INTO tgp(day, product, city, price) VALUES (?,?,?,?)", rows)
                db.conn.commit()
            state["aip_link"] = link
            res["tgp_rows"] = len(rows)
    except Exception as e:   # keep going with the other sources
        res["errors"].append(f"AIP TGP: {type(e).__name__}: {e}")

    try:
        ua = {"User-Agent": user_agent()}
        brent = {}
        try:
            r = await client.get(EIA_BRENT, headers=ua, follow_redirects=True, timeout=60)
            r.raise_for_status()
            brent = parse_eia_weekly(r.text)
        except Exception as e:
            res["errors"].append(f"EIA Brent: {type(e).__name__}: {e}")
        if not brent:
            brent = parse_fred((await client.get(FRED.format("DCOILBRENTEU"), headers=ua, follow_redirects=True)).text)
        try:
            r = await client.get(FX_HISTORY.format(start="2011-11-01"), headers=ua, follow_redirects=True, timeout=60)
            r.raise_for_status()
            fx = parse_fx_history(r.json())
        except Exception as e:
            res["errors"].append(f"AUD history: {type(e).__name__}: {e}")
            fx = parse_fred((await client.get(FRED.format("DEXUSAL"), headers=ua, follow_redirects=True)).text)
        try:
            j = (await client.get(FX_LATEST, headers={"User-Agent": user_agent()}, follow_redirects=True)).json()
            fx[j["date"]] = round(1 / float(j["rates"]["AUD"]), 5)    # AUD/USD
        except Exception as e:
            res["errors"].append(f"latest AUD rate: {type(e).__name__}: {e}")
        days = sorted(set(brent) | set(fx))
        if not brent:
            raise ValueError("no Brent data (EIA or FRED)")
        with db.lock:
            db.conn.executemany(
                """INSERT INTO crude(day, brent_usd, audusd) VALUES (?,?,?)
                   ON CONFLICT(day) DO UPDATE SET brent_usd=COALESCE(excluded.brent_usd, brent_usd),
                                                  audusd=COALESCE(excluded.audusd, audusd)""",
                [(d, brent.get(d), fx.get(d)) for d in days])
            db.conn.commit()
        res["crude_days"] = len(days)
    except Exception as e:
        res["errors"].append(f"crude/FX: {type(e).__name__}: {e}")

    state["last_refresh"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if res["tgp_rows"] or res["crude_days"]:
        state.pop("fits", None)    # refit with the new data
    db.set_provider_data("wholesale", state)
    if res["errors"] and not (res["tgp_rows"] or res["crude_days"]) and not db.q1("SELECT 1 FROM tgp LIMIT 1"):
        raise RuntimeError("; ".join(res["errors"]))
    return res


# ------------------------------------------------------------------ model
def _ffill(series: dict[date, float], d: date, back: int = 8) -> float | None:
    for k in range(back):
        v = series.get(d - timedelta(days=k))
        if v is not None:
            return v
    return None


def load_series(db: DB, product: str, city: str, since: date = FIT_FROM) -> tuple[dict[date, float], dict[date, float]]:
    """(TGP c/L by day, crude in AUD c/L incl. GST by day)."""
    tgp = {date.fromisoformat(r["day"]): r["price"] for r in
           db.q("SELECT day, price FROM tgp WHERE product=? AND city=? AND day>=? ORDER BY day",
                (product, city, since.isoformat()))}
    brent, fx = {}, {}
    for r in db.q("SELECT * FROM crude WHERE day>=? ORDER BY day", ((since - timedelta(days=30)).isoformat(),)):
        d = date.fromisoformat(r["day"])
        if r["brent_usd"] is not None:
            brent[d] = r["brent_usd"]
        if r["audusd"] is not None:
            fx[d] = r["audusd"]
    crude = {}
    if brent:
        d, end = min(brent), max(max(brent), max(fx) if fx else max(brent))
        while d <= end:
            b, f = _ffill(brent, d), _ffill(fx, d)
            if b and f:
                crude[d] = b / f / LITRES_PER_BBL * 100 * GST
            d += timedelta(days=1)
    return tgp, crude


def _features(tgp: dict[date, float], crude: dict[date, float], d: date) -> tuple[float, float] | None:
    t0, t7 = tgp.get(d), _ffill(tgp, d - timedelta(days=HORIZON))
    c0, c7 = _ffill(crude, d - timedelta(days=1)), _ffill(crude, d - timedelta(days=1 + HORIZON))
    if None in (t0, t7, c0, c7):
        return None
    return c0 - c7, t0 - t7


def _solve(X: list[tuple[float, ...]], Y: list[float]) -> list[float]:
    n = len(X[0])
    A = [[sum(x[i] * x[j] for x in X) for j in range(n)] for i in range(n)]
    v = [sum(x[i] * y for x, y in zip(X, Y)) for i in range(n)]
    for i in range(n):
        p = max(range(i, n), key=lambda r: abs(A[r][i]))
        A[i], A[p], v[i], v[p] = A[p], A[i], v[p], v[i]
        if abs(A[i][i]) < 1e-12:
            return [0.0] * n
        for r in range(n):
            if r != i:
                f = A[r][i] / A[i][i]
                A[r] = [a - f * b for a, b in zip(A[r], A[i])]
                v[r] -= f * v[i]
    return [v[i] / A[i][i] for i in range(n)]


def fit(tgp: dict[date, float], crude: dict[date, float], test_from: date | None = None) -> dict:
    """Least squares: next-7-day TGP change ~ const + crude 7-day change + TGP 7-day change.
    Fitted on days before `test_from` (default: the last 2 years are held out) and scored after it."""
    days = sorted(tgp)
    if len(days) < 400:
        return {"ok": False, "why": "not enough wholesale history"}
    last = days[-1]
    # hold out the most recent 2 years (or 30 % of a shorter history) to score the model
    test_from = test_from or last - timedelta(days=min(730, int(0.3 * (last - days[0]).days)))
    rows = []
    for d in days:
        f = _features(tgp, crude, d)
        y_day = d + timedelta(days=HORIZON)
        if f is None or y_day > last:
            continue
        y = _ffill(tgp, y_day)
        if y is not None:
            rows.append((d, f, y - tgp[d]))
    train = [r for r in rows if r[0] < test_from]
    test = [r for r in rows if r[0] >= test_from]
    if len(train) < 300:
        return {"ok": False, "why": "not enough overlapping crude/TGP history"}
    w = _solve([(1.0, *f) for _, f, _ in train], [y for *_, y in train])
    hit = n = 0
    err, base = [], []
    for _, f, y in test:
        p = w[0] + w[1] * f[0] + w[2] * f[1]
        err.append(abs(p - y))
        base.append(abs(y))
        if abs(p) >= 1 and abs(y) >= 1:
            n += 1
            hit += (p > 0) == (y > 0)
    # the live model uses everything up to now
    w_all = _solve([(1.0, *f) for _, f, _ in rows], [y for *_, y in rows])
    return {"ok": True, "coef": [round(c, 4) for c in w_all], "train_days": len(train), "test_days": len(test),
            "test_from": test_from.isoformat(),
            "direction_hit_rate": round(hit / n, 3) if n else None, "direction_cases": n,
            "mae": round(statistics.mean(err), 2) if err else None,
            "mae_no_change": round(statistics.mean(base), 2) if base else None}


def typical_margin(db: DB, fuel: str, state: str, tgp: dict[date, float], days: int = 90) -> dict | None:
    """Median of (daily median retail price in the state - TGP) over our own price history."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = db.q("""SELECT substr(h.ts, 1, 10) AS day, h.price FROM price_history h JOIN stations s ON s.id = h.station_id
                   WHERE h.fuel=? AND s.state=? AND h.ts>=?""", (fuel, state, since))
    by_day: dict[str, list[float]] = {}
    for r in rows:
        by_day.setdefault(r["day"], []).append(r["price"])
    margins = []
    for d, ps in by_day.items():
        t = _ffill(tgp, date.fromisoformat(d), 5)
        if t is not None and len(ps) >= 5:
            margins.append(statistics.median(ps) - t)
    cur = db.q("""SELECT p.price FROM current_prices p JOIN stations s ON s.id = p.station_id
                  WHERE p.fuel=? AND s.state=? AND COALESCE(p.reported_at, p.seen_at) >= ?""",
               (fuel, state, (datetime.now(timezone.utc) - timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ")))
    if not cur or not tgp:
        return None
    now_retail = statistics.median(r["price"] for r in cur)
    out = {"retail_median": round(now_retail, 1), "margin_now": round(now_retail - tgp[max(tgp)], 1),
           "history_days": len(margins), "stations": len(cur)}
    if len(margins) >= 10:
        out["margin_typical"] = round(statistics.median(margins), 1)
    return out


def outlook(db: DB, product: str, city: str, fuel: str | None = None, state: str | None = None,
            today: date | None = None) -> dict:
    """Where the TGP (and so the pump price) is likely to head over the next week."""
    ensure_schema(db)
    tgp, crude = load_series(db, product, city)
    if not tgp:
        return {"ok": False, "product": product, "city": city, "why": "no wholesale data yet"}
    st = db.provider_data("wholesale")
    fits = st.get("fits") or {}
    key = f"{product}:{city}:{max(tgp).isoformat()}"
    m = fits.get(key)
    if m is None:
        m = fit(tgp, crude)
        fits = {k: v for k, v in fits.items() if not k.startswith(f"{product}:{city}:")}
        fits[key] = m
        st["fits"] = fits
        db.set_provider_data("wholesale", st)
    last = max(tgp)
    today = today or date.today()
    out = {"ok": True, "product": product, "city": city, "tgp": tgp[last], "tgp_day": last.isoformat(),
           "stale_days": (today - last).days, "model": m}
    f = _features(tgp, crude, last)
    if f is not None:
        out["tgp_change_7d"] = round(f[1], 1)
        out["crude_change_7d"] = round(f[0], 1)
        cday = max(d for d in crude if d <= last) if crude else None
        out["crude_cpl"] = round(crude[cday], 1) if cday else None
    if m.get("ok") and f is not None:
        w = m["coef"]
        pred = w[0] + w[1] * f[0] + w[2] * f[1]
        out["tgp_next_7d"] = round(pred, 1)
    pump = out.get("tgp_next_7d")
    if pump is not None:
        # wholesale moves reach the pump over about a week: half of the last week's TGP move is
        # usually still to come, plus most of next week's.
        pump = 0.5 * out.get("tgp_change_7d", 0.0) + 0.6 * pump
        if fuel and state:
            mg = typical_margin(db, fuel, state, tgp)
            if mg:
                out["retail"] = mg
                if "margin_typical" in mg:
                    pump += 0.4 * (mg["margin_typical"] - mg["margin_now"])
        out["pump_next_7d"] = round(pump, 1)
        out["direction"] = "up" if pump >= THRESHOLD else "down" if pump <= -THRESHOLD else "steady"
        hr = m.get("direction_hit_rate") or 0
        out["confidence"] = ("high" if abs(pump) >= 4 and hr >= 0.75 else
                             "medium" if abs(pump) >= THRESHOLD and hr >= 0.65 else "low")
        if out["stale_days"] > 5:
            out["confidence"] = "low"
    out["series"] = [{"day": d.isoformat(), "tgp": tgp[d], "crude": round(crude[d], 1) if d in crude else None}
                     for d in sorted(tgp) if d >= last - timedelta(days=120)]
    return out


def drift_for(db: DB, state: str | None, fuel: str) -> float | None:
    """Expected pump-price change (c/L) over the next week for a fuel in a state, or None."""
    product, city = product_for(fuel), city_for(state)
    if not product or not city:
        return None
    try:
        o = outlook(db, product, city, fuel, state)
    except Exception as e:   # never break planning over the outlook
        log.warning("wholesale outlook failed: %s", e)
        return None
    if not o.get("ok") or o.get("pump_next_7d") is None or o.get("stale_days", 99) > 5 or o.get("confidence") == "low":
        return None
    return o["pump_next_7d"]
