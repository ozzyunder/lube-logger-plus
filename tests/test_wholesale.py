import io
import zipfile
from datetime import date, timedelta

from fuelwise import wholesale as W
from fuelwise.db import DB
from fuelwise.forecast import Forecaster


def _xlsx(rows_by_sheet):
    """Minimal AIP-shaped workbook: sheets with a header row of cities and Excel-serial dates."""
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        sheets = "".join(f'<sheet name="{n}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, n in enumerate(rows_by_sheet))
        z.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                   f'<sheets>{sheets}</sheets></workbook>')
        rels = "".join(f'<Relationship Id="rId{i + 1}" Target="worksheets/sheet{i + 1}.xml" Type="x"/>'
                       for i in range(len(rows_by_sheet)))
        z.writestr("xl/_rels/workbook.xml.rels",
                   f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{rels}</Relationships>')
        strings = ["AVERAGE DIESEL TGPS", "Sydney", "Brisbane"]
        z.writestr("xl/sharedStrings.xml", '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
                   "".join(f"<si><t>{t}</t></si>" for t in strings) + "</sst>")
        for i, (name, rows) in enumerate(rows_by_sheet.items()):
            xml = ['<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c></row>']
            for j, (d, syd, bne) in enumerate(rows, start=2):
                serial = (d - date(1899, 12, 30)).days
                xml.append(f'<row r="{j}"><c r="A{j}"><v>{serial}</v></c><c r="B{j}"><v>{syd}</v></c><c r="C{j}"><v>{bne}</v></c></row>')
            z.writestr(f"xl/worksheets/sheet{i + 1}.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                       f'<sheetData>{"".join(xml)}</sheetData></worksheet>')
    return b.getvalue()


def test_parse_tgp_xlsx():
    data = _xlsx({"NOTES": [], "Diesel TGP": [(date(2026, 12, 17), 221.4, 221.3), (date(2026, 12, 18), 220.2, 220.3)]})
    rows = W.parse_tgp_xlsx(data)
    assert ("2026-12-18", "diesel", "Brisbane", 220.3) in rows and len(rows) == 4


def test_parse_refuses_dtd():
    data = _xlsx({"Diesel TGP": [(date(2026, 12, 18), 1, 2)]})
    b = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(b, "w") as dst:
        for n in src.namelist():
            raw = src.read(n)
            if n == "xl/workbook.xml":
                raw = b'<!DOCTYPE x [<!ENTITY a "b">]>' + raw
            dst.writestr(n, raw)
    try:
        W.parse_tgp_xlsx(b.getvalue())
        assert False, "should refuse"
    except ValueError:
        pass


def _synthetic(db, days=900, shock_at=None):
    """Crude random walk; TGP follows crude with a one-week lag, so the model should learn it."""
    import random
    rnd = random.Random(1)
    d0 = date(2024, 1, 1)
    crude, tgp = [], []
    c = 70.0
    for i in range(days):
        c += rnd.gauss(0, 1.2)
        if shock_at is not None and i >= days - shock_at:
            c += 1.5          # crude rising hard in the last days
        crude.append(c)
    for i in range(days):
        tgp.append(120 + crude[max(0, i - 8)])
    with db.lock:
        db.conn.executescript(W.SCHEMA)
        for i in range(days):
            d = (d0 + timedelta(days=i)).isoformat()
            db.conn.execute("INSERT INTO tgp VALUES (?, 'diesel', 'Brisbane', ?)", (d, tgp[i]))
            # store crude as Brent with AUD/USD = 1 so crude c/L incl GST = brent/158.987*100*1.1
            db.conn.execute("INSERT INTO crude VALUES (?, ?, 1.0)", (d, crude[i] / 100 / 1.1 * W.LITRES_PER_BBL))
        db.conn.commit()
    return d0 + timedelta(days=days - 1)


def test_fit_learns_lagged_crude_and_outlook_points_up():
    db = DB(":memory:")
    last = _synthetic(db, shock_at=8)
    o = W.outlook(db, "diesel", "Brisbane", today=last)
    m = o["model"]
    assert m["ok"] and m["coef"][1] > 0.5 and m["direction_hit_rate"] > 0.8
    assert o["direction"] == "up" and o["tgp_next_7d"] > 5 and o["pump_next_7d"] > 3
    assert o["series"] and o["stale_days"] == 0


def test_forecaster_applies_drift_without_market():
    db = DB(":memory:")
    fc = Forecaster(db, "Australia/Brisbane", 10, drift={("QLD", "DL"): 7.0})
    st = {"id": "s", "price": 200.0, "state": "QLD"}
    assert fc.station_price(st, "DL", 0, None) == 200
    assert fc.station_price(st, "DL", 3, None) == 203
    assert fc.station_price(st, "DL", 9, None) == 207
    assert fc.station_price({**st, "state": "NSW"}, "DL", 9, None) == 200


def test_product_and_city_mapping():
    assert W.product_for("PDL") == "diesel" and W.product_for("E10") == "ulp" and W.product_for("LPG") is None
    assert W.city_for("qld") == "Brisbane" and W.city_for("ACT") == "Sydney"


def test_state_at():
    pts = {(-27.47, 153.02): "QLD", (-33.87, 151.21): "NSW", (-35.71, 150.18): "NSW", (-37.81, 144.96): "VIC",
           (-34.93, 138.6): "SA", (-31.95, 115.86): "WA", (-12.46, 130.84): "NT", (-42.88, 147.33): "TAS",
           (-28.2, 153.54): "NSW", (-35.28, 149.13): "NSW", (-36.08, 146.92): "NSW",
           (-36.12, 146.89): "VIC", (-36.9, 149.24): "NSW", (-37.57, 149.92): "VIC", (-37.83, 147.63): "VIC"}
    assert {p: W.state_at(*p) for p in pts} == pts


def test_eia_weekly_rows_and_fx_history():
    html = """<tr>\n <td class='B6'>&nbsp;&nbsp;2026 Dec-28 to Jan- 1</td>\n <td class='B3'>84.28</td>\n
    <td class='B3'>83.33</td>\n <td class='B3'></td>\n <td class='B3'>85.10</td>\n <td class='B3'></td>\n </tr>"""
    from fuelwise import wholesale
    b = wholesale.parse_eia_weekly(html)
    assert b == {"2026-12-28": 84.28, "2026-12-29": 83.33, "2026-12-31": 85.10}
    fx = wholesale.parse_fx_history({"rates": {"2026-12-18": {"AUD": 1.6}, "2026-12-17": {"AUD": 0}}})
    assert fx == {"2026-12-18": 0.625}


def test_nearest_capital():
    assert W.nearest_city(-27.97, 153.40) == "Brisbane"        # Gold Coast
    assert W.nearest_city(-34.42, 150.89) == "Sydney"        # Wollongong
    assert W.nearest_city(-36.0, 146.9) == "Melbourne"       # Albury
    assert "PDL" not in W.OUTLOOK_FUELS
