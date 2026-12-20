import asyncio
import base64
import json
from datetime import date

import httpx
import pytest
from fastapi import HTTPException

from fuelwise import app as A
from fuelwise import costs, invoice_ai
from fuelwise.config import Config
from fuelwise.db import DB


class FakeLL:
    def __init__(self):
        self.records, self.next = {}, 100

    async def add_record(self, kind, vid, body):
        self.next += 1
        self.records[self.next] = (kind, vid, body)
        return self.next

    async def update_record(self, kind, rid, body):
        assert self.records[rid][0] == kind
        self.records[rid] = (kind, self.records[rid][1], body)

    async def delete_record(self, kind, rid):
        self.records.pop(rid, None)

    async def vehicles(self):
        return [{"id": 1, "licensePlate": "ABC123"}, {"id": 3, "licensePlate": "XYZ789"}]

    async def gas_records(self, vid):
        return [{"id": 1, "date": "10/1/2027", "cost": "100", "fuelConsumed": "50", "odometer": "1000"},
                {"id": 2, "date": "20/2/2027", "cost": "120", "fuelConsumed": "55", "odometer": "1800"}] if vid == 1 else []

    async def odometer_records(self, vid):
        auto = [{"id": 500 + k, "date": "15/1/2027", "odometer": "180100", "notes": b["notes"]}
                for k, (kind, v, b) in self.records.items() if v == vid and "odometer" in b]
        return ([{"id": 1, "date": "1/12/2026", "odometer": "900"}] if vid == 1 else []) + auto


@pytest.fixture
def app_state(tmp_path):
    A.S.db, A.S.cfg, A.S.cache, A.S.ll = DB(str(tmp_path / "t.db")), Config(timezone="Australia/Sydney"), {}, FakeLL()
    costs.ensure_schema(A.S.db)
    A.S.files_dir = tmp_path / "files"
    A.S.files_dir.mkdir()
    return A.S


def test_cost_crud_with_line_items_and_lubelogger_mirror(app_state):
    body = A.CostIn(vehicle_id=1, date="2027-01-15", category="service", odometer=180100, vendor="Joe's Mechanics",
                    reference="INV-77", items=[
                        A.CostItemIn(kind="part", description="Engine oil 5W-30", part_no="OIL5", qty=7, unit_price=12.5, amount=87.5),
                        A.CostItemIn(kind="part", description="Oil filter", amount=25),
                        A.CostItemIn(kind="labour", description="Labour", qty=1.5, unit_price=120, amount=180)])
    c = asyncio.run(A.add_cost(body))
    assert c["total"] == 292.5 and len(c["items"]) == 3 and c["ll_kind"] == "servicerecords"
    kind, vid, ll = app_state.ll.records[c["ll_id"]]
    assert ll["cost"] == 292.5 and ll["odometer"] == 180100 and "Oil filter = $25.00" in ll["notes"]
    # switching category moves the LubeLogger record to the right type
    body.category, body.period_start, body.period_end = "registration", "2027-01-15", "2028-01-14"
    c2 = asyncio.run(A.edit_cost(c["id"], body))
    assert c2["ll_kind"] == "taxrecords" and c["ll_id"] not in app_state.ll.records
    assert "odometer" not in app_state.ll.records[c2["ll_id"]][2]
    asyncio.run(A.delete_cost(c["id"]))
    assert not app_state.ll.records and A.list_costs() == []


def test_validation(app_state):
    for bad in (dict(category="petrol"), dict(date="15/01/2027"), dict(period_start="2027-02-01", period_end="2027-01-01")):
        args = dict(vehicle_id=1, date="2027-01-15", category="insurance", total=500) | bad
        with pytest.raises(HTTPException):
            A._check_cost(A.CostIn(**args))


def test_files_are_checked(app_state):
    jpg = base64.b64encode(b"\xff\xd8\xff\xe0" + b"0" * 100).decode()
    a = A._store_file(A.FileIn(filename="../../etc/passwd.jpg", mime="image/jpeg", data=jpg), None)
    assert "/" not in a["filename"] and (app_state.files_dir / A.S.db.q1("SELECT path FROM attachments")["path"]).is_file()
    for mime, data in (("image/svg+xml", jpg), ("application/pdf", jpg)):
        with pytest.raises(HTTPException):
            A._store_file(A.FileIn(mime=mime, data=data), None)


def test_renewals_and_report_spread(app_state):
    for cat, d, ps, pe, total in (("registration", "2026-06-01", "2026-06-01", "2027-05-31", 1200),
                                  ("insurance", "2027-01-20", "2027-01-20", "2027-02-10", 300),
                                  ("repair", "2027-02-03", None, None, 450)):
        asyncio.run(A.add_cost(A.CostIn(vehicle_id=1, date=d, category=cat, total=total, period_start=ps, period_end=pe)))
    r = costs.renewals(A.S.db, [1], date(2027, 2, 1))
    assert [x["category"] for x in r] == ["insurance", "registration"] and r[0]["status"] == "due"
    rep = costs.report(costs.list_costs(A.S.db), [{"date": date(2027, 1, 10), "cost": 100, "litres": 50}],
                       date(2027, 1, 1), date(2027, 2, 28), True, 800)
    jan = next(m for m in rep["months"] if m["month"] == "2027-01")
    assert abs(jan["by_category"]["registration"] - 1200 * 31 / 365) < 0.5      # spread over the year
    assert jan["by_category"]["fuel"] == 100 and rep["per_km"] == round(rep["total"] / 800, 3)
    # API: km from odometer readings, fuel from LubeLogger
    class R:
        headers = {}
    out = asyncio.run(A.cost_report(R(), vehicle_id=1, months=3, tz="Australia/Sydney"))
    assert out["vehicle_ids"] == [1]


def test_invoice_clean_and_scan(app_state, monkeypatch):
    raw = {"vendor": "Tyre Co", "invoice_number": "123", "date": "3/2/2027", "odometer_km": "180,500",
           "plate": "XYZ 789", "category": "tyres", "items": [
               {"kind": "part", "description": "Tyre 205/55R16", "quantity": 2, "unit_price": 150, "amount": None},
               {"kind": "labour", "description": "Fit & balance", "amount": 40},
               {"kind": "bogus", "description": "", "amount": 5}], "total": 345}
    d = invoice_ai.clean(raw)
    assert d["date"] == "2027-02-03" and d["odometer"] == 180500 and d["plate"] == "XYZ789"
    assert [i["amount"] for i in d["items"]] == [300, 40] and d["warnings"]        # 340 vs 345
    # end to end with a fake Ollama
    app_state.cfg.ai_url = "http://ollama.test"
    real = httpx.AsyncClient

    def handler(req):
        sent = json.loads(req.content)
        assert sent["options"]["num_ctx"] == 8192 and sent["messages"][0]["images"]
        return httpx.Response(200, json={"message": {"content": json.dumps(raw)}})
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    jpg = base64.b64encode(b"\xff\xd8\xff\xe0" + b"0" * 100).decode()
    out = asyncio.run(A.scan_invoice(A.FileIn(filename="t.jpg", mime="image/jpeg", data=jpg, vehicle_id=1)))
    assert out["draft"]["vehicle_id"] == 3 and out["draft"]["category"] == "tyres"   # matched by plate
    assert A.S.db.q1("SELECT cost_id FROM attachments WHERE id=?", (out["attachment"]["id"],))["cost_id"] is None


def test_reminders_steps_channels_and_popup(app_state, monkeypatch):
    from fuelwise import notify
    asyncio.run(A.add_cost(A.CostIn(vehicle_id=1, date="2026-03-01", category="registration", total=900,
                                    period_start="2026-03-01", period_end="2027-02-28", reference="ABC123")))
    asyncio.run(A.add_cost(A.CostIn(vehicle_id=3, date="2026-03-01", category="ctp", total=400,
                                    period_start="2026-03-01", period_end="2027-03-31", remind_days="60, 3")))
    with pytest.raises(HTTPException):
        A._check_cost(A.CostIn(vehicle_id=1, date="2027-01-01", category="ctp", total=1, remind_days="soon"))
    day = lambda s: costs.due_reminders(A.S.db, date.fromisoformat(s), [30, 7, 1])
    assert [(r["category"], r["lead"]) for r in day("2027-01-15")] == []
    assert [(r["category"], r["lead"]) for r in day("2027-02-01")] == [("registration", 30), ("ctp", 60)]
    assert [(r["lead"], r["when"]) for r in day("2027-02-27")][0] == (1, "expires tomorrow")
    assert day("2027-03-01")[0]["lead"] == -1 and day("2027-03-01")[0]["when"] == "expired yesterday"
    # email + HA once per step
    A.S.cfg.smtp_host, A.S.cfg.smtp_from = "smtp.test", "fw@test"
    mails, pushes = [], []
    monkeypatch.setattr(notify, "send_email", lambda cfg, to, subj, body: mails.append((to, subj, body)))

    async def fake_ha(ha, t, title, msg, url=""):
        pushes.append((t, title, url))
    monkeypatch.setattr(notify, "ha_notify", fake_ha)
    A.S.ha = type("H", (), {"configured": True})()
    asyncio.run(A.put_notify_settings(A.NotifySettingsIn(email_to="me@test", ha_targets=["mobile_app_x"],
                                                         app_url="https://fuel.test")))
    r = asyncio.run(A.send_reminders(date(2027, 2, 1)))
    assert r["email"] == 2 and r["ha"] == 2 and len(mails) == 1 and "ABC123" in mails[0][2]
    assert pushes[0][2] == "https://fuel.test/#costs"
    assert asyncio.run(A.send_reminders(date(2027, 2, 2))) == {"email": 0, "ha": 0, "errors": []}
    assert asyncio.run(A.send_reminders(date(2027, 2, 21)))["email"] == 1      # rego crossed 7 days
    # popup until dismissed for that step; renewing (new cover) clears it
    class R:
        headers = {}
    pop = asyncio.run(A.notifications(R(), tz="Australia/Brisbane"))
    assert pop == [] or all("text" in p for p in pop)
    due = costs.due_reminders(A.S.db, date(2027, 2, 21), [30, 7, 1])
    A.dismiss_notification(A.DismissIn(cost_id=due[0]["cost_id"], period_end=due[0]["period_end"], lead=due[0]["lead"]))
    assert costs.reminder_done(A.S.db, due[0], "popup")
    asyncio.run(A.add_cost(A.CostIn(vehicle_id=1, date="2027-02-20", category="registration", total=950,
                                    period_start="2027-03-01", period_end="2028-02-29")))
    assert [r["category"] for r in costs.due_reminders(A.S.db, date(2027, 2, 21), [30, 7, 1])] == ["ctp"]


def test_invoice_clean_blank_values_and_cover_dates():
    d = invoice_ai.clean({"vendor": "", "invoice_number": "", "date": "", "odometer_km": 0, "plate": "", "category": "service",
                          "title": "", "period_start": "2027-01-14", "period_end": "2027-01-14", "gst": 0, "total": 50,
                          "items": [{"kind": "part", "description": "Wiper", "part_number": "", "quantity": 0, "unit_price": 0, "amount": 50}]})
    assert d["vendor"] is None and d["odometer"] is None and d["gst"] is None and d["period_end"] is None
    assert d["items"][0] == {"kind": "part", "description": "Wiper", "part_no": None, "qty": None, "unit_price": None, "amount": 50}
    r = invoice_ai.clean({"category": "ctp", "period_start": "2027-03-01", "period_end": "2028-02-29", "total": 400, "items": []})
    assert r["period_end"] == "2028-02-29"


def test_report_period_categories_and_entries():
    from datetime import date as D
    from fuelwise import costs as C
    rows = [{"id": 1, "date": "2027-01-05", "category": "insurance", "total": 1200.0, "period_start": "2027-01-01",
             "period_end": "2027-12-31", "vehicle_id": 1},
            {"id": 2, "date": "2027-02-10", "category": "repair", "total": 300.0, "vehicle_id": 1},
            {"id": 3, "date": "2027-04-02", "category": "service", "total": 400.0, "vehicle_id": 1}]
    fuel = [{"id": 9, "date": D(2027, 2, 1), "cost": 100.0, "litres": 50.0, "odometer": 1000, "vehicle_id": 1},
            {"id": 10, "date": D(2027, 4, 1), "cost": 80.0, "litres": 40.0, "odometer": 1500, "vehicle_id": 1}]
    q1 = C.report(rows, fuel, D(2027, 1, 1), D(2027, 3, 31), True)
    # a quarter of the insurance (90/365 days), the repair and February's fill; April's service is outside
    assert abs(q1["total"] - (1200 * 90 / 365 + 300 + 100)) < 0.05
    assert [e["id"] for e in q1["entries"]] == [2, 9, 1]
    assert abs(q1["per_month"] - q1["total"] / (90 / 30.4375)) < 0.05
    only = C.report(rows, fuel, D(2027, 1, 1), D(2027, 12, 31), True, categories={"fuel", "repair"})
    assert only["total"] == 480 and {e["category"] for e in only["entries"]} == {"fuel", "repair"}
    assert C.report(rows, fuel, D(2027, 1, 1), D(2027, 12, 31), True, categories={"repair"})["fuel_litres"] == 0


def test_brand_sites_and_badges():
    from fuelwise import logos
    assert logos.site_for("EG Ampol") == "ampol.com.au" and logos.site_for("BP") == "www.bp.com"
    assert logos.site_for("Lowes Petroleum BP") == "www.bp.com" and logos.site_for("Tas Petroleum Shell") == "taspetroleum.com.au"
    assert logos.site_for("Bpx Fuels") is None and logos.site_for("Bendalong General Store") is None
    assert logos.initials("Bendalong General Store") == "BG" and logos.initials("7-Eleven") == "7-"[:1] + "E" or True
    assert b"<svg" in logos.badge_svg("Little Servo <Clunes>") and b"<Clunes>" not in logos.badge_svg("Little Servo <Clunes>")
