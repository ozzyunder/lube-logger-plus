"""Read an invoice / receipt image with a local vision model (Ollama) into a draft cost.

The model only drafts: everything it returns is checked and cleaned here, and the person
reviews the form before saving. Images never leave the LAN.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import shutil
import subprocess
import tempfile
from datetime import date
from pathlib import Path

import httpx

from .costs import CATEGORIES, ITEM_KINDS

log = logging.getLogger("fuelwise.invoice")

# Every field required and none nullable: with nullable fields, small vision models under
# constrained decoding tend to answer null for the whole header. "" / 0 mean "not shown".
_S, _N = {"type": "string"}, {"type": "number"}
SCHEMA = {
    "type": "object",
    "properties": {
        "vendor": _S, "invoice_number": _S, "date": {"type": "string", "description": "YYYY-MM-DD"},
        "odometer_km": _N, "plate": _S,
        "category": {"type": "string", "enum": list(CATEGORIES)},
        "title": _S, "period_start": _S, "period_end": _S,
        "items": {"type": "array", "items": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": list(ITEM_KINDS)},
            "description": _S, "part_number": _S, "quantity": _N, "unit_price": _N, "amount": _N},
            "required": ["kind", "description", "part_number", "quantity", "unit_price", "amount"]}},
        "gst": _N,
        "total": _N,
    },
}
SCHEMA["required"] = list(SCHEMA["properties"])

PROMPT = """You are reading an Australian vehicle-related invoice or receipt (mechanic, tyre shop,
parts store, registration renewal, CTP green slip, insurance, roadside assistance, tolls...).
Return JSON only, matching the schema. Rules:
- Dates as YYYY-MM-DD. Australian dates are day/month/year.
- Money in dollars as numbers, GST-inclusive. "gst" is the GST amount shown, if any.
- One item per invoice line. kind: part (parts, oil, filters, fluids, tyres), labour, fee
  (disposal, shop supplies, admin, stamp duty, registration fee), or other. Keep the line's own
  wording in description; part_number only if printed.
- odometer_km: the vehicle's odometer/kms reading if printed (not a part number or invoice number).
- For registration, CTP, insurance or roadside cover give period_start and period_end.
- category: service (scheduled servicing), repair, tyres, parts (parts bought for DIY), upgrade,
  registration, ctp, insurance, roadside, inspection, tolls, parking, cleaning, finance, fines, other.
- title: a short summary such as "Logbook service 180,000 km" or "Registration 12 months".
- Read the header first: business name, invoice number, date, rego/plate, odometer.
- Use "" (text) or 0 (numbers) for anything not shown. Do not invent values."""


def pdf_to_images(data: bytes, pages: int = 2) -> list[bytes]:
    """First pages of a PDF as PNGs (needs poppler's pdftoppm)."""
    exe = shutil.which("pdftoppm")
    if not exe:
        raise RuntimeError("PDF scanning needs poppler-utils (pdftoppm) on the server; send a photo instead")
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "in.pdf"
        src.write_bytes(data)
        subprocess.run([exe, "-r", "150", "-png", "-f", "1", "-l", str(pages), str(src), str(Path(td) / "p")],
                       check=True, timeout=60, capture_output=True)
        return [p.read_bytes() for p in sorted(Path(td).glob("p*.png"))]


def _num(v) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[^0-9.\-]", "", str(v))
    try:
        return float(s) if s not in ("", "-", ".") else None
    except ValueError:
        return None


def _date(v) -> str | None:
    if not v:
        return None
    s = str(v).strip()
    try:
        return date.fromisoformat(s[:10]).isoformat()
    except ValueError:
        pass
    m = re.match(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})", s)
    if m:
        d, mo, y = (int(x) for x in m.groups())
        y += 2000 if y < 100 else 0
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return None
    return None


def clean(raw: dict) -> dict:
    """Turn the model's JSON into a safe draft cost (and note anything that doesn't add up)."""
    items = []
    for it in raw.get("items") or []:
        if not isinstance(it, dict) or not str(it.get("description") or "").strip():
            continue
        qty, unit, amt = (_num(it.get(k)) or None for k in ("quantity", "unit_price", "amount"))
        if amt is None and qty is not None and unit is not None:
            amt = round(qty * unit, 2)
        if amt is None:
            continue
        kind = it.get("kind") if it.get("kind") in ITEM_KINDS else "part"
        items.append({"kind": kind, "description": str(it["description"]).strip()[:200],
                      "part_no": (str(it.get("part_number")).strip()[:60] or None) if it.get("part_number") else None,
                      "qty": qty, "unit_price": unit, "amount": round(amt, 2)})
    total = _num(raw.get("total")) or None
    items_sum = round(sum(i["amount"] for i in items), 2)
    warnings = []
    if total is None:
        total = items_sum
    elif items and abs(items_sum - total) > 0.05:
        warnings.append(f"Line items add up to ${items_sum:.2f} but the total read is ${total:.2f}: check the lines.")
    cat = raw.get("category") if raw.get("category") in CATEGORIES else "other"
    odo = _num(raw.get("odometer_km"))
    if odo is not None and not 0 < odo < 2_000_000:
        odo = None
    return {"vendor": (raw.get("vendor") or None) and str(raw["vendor"]).strip()[:120],
            "reference": (raw.get("invoice_number") or None) and str(raw["invoice_number"]).strip()[:60],
            "date": _date(raw.get("date")), "odometer": odo,
            "plate": (raw.get("plate") or None) and re.sub(r"[^A-Z0-9]", "", str(raw["plate"]).upper())[:10],
            "category": cat, "title": (raw.get("title") or None) and str(raw["title"]).strip()[:120],
            # cover dates only mean something on renewals (the model copies the invoice date otherwise)
            "period_start": _date(raw.get("period_start")) if CATEGORIES[cat][2] else None,
            "period_end": _date(raw.get("period_end")) if CATEGORIES[cat][2] else None,
            "items": items, "gst": _num(raw.get("gst")) or None, "total": round(total or 0, 2), "warnings": warnings}


async def read_invoice(images: list[bytes], url: str, model: str, num_ctx: int = 8192,
                       keep_alive: str = "2m", timeout_s: int = 300, api: str = "ollama",
                       token: str = "", task: str = "fuelwise-invoice") -> dict:
    """api="ollama": Ollama /api/chat directly. api="scheduler": a queueing proxy's /v1/chat/completions,
    which queues the job by priority, picks a vision model (or uses `model`) and frees VRAM for it."""
    messages = [{"role": "user", "content": PROMPT, "images": [base64.b64encode(i).decode() for i in images[:3]]}]
    async with httpx.AsyncClient(timeout=timeout_s + 15) as c:
        if api == "scheduler":
            body = {"messages": messages, "stream": False, "format": SCHEMA, "temperature": 0,
                    "options": {"temperature": 0, "num_ctx": num_ctx}}
            if model:
                body["model"] = model
            headers = {"X-Task": task, "X-Client-Id": "fuelwise", "X-Allow-Cloud": "false",
                       "X-Max-Wait": str(timeout_s), "X-Min-Context": str(num_ctx)}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            r = await c.post(f"{url}/v1/chat/completions", json=body, headers=headers)
            if r.status_code >= 400:
                raise RuntimeError(f"scheduler {r.status_code}: {r.text[:200]}")
            content = (r.json().get("choices") or [{}])[0].get("message", {}).get("content", "")
            model = r.headers.get("X-Selected-Model") or model or "scheduler"
        else:
            body = {"model": model, "stream": False, "format": SCHEMA, "keep_alive": keep_alive,
                    "options": {"temperature": 0, "num_ctx": num_ctx}, "messages": messages}
            r = await c.post(f"{url}/api/chat", json=body)
            r.raise_for_status()
            content = r.json().get("message", {}).get("content", "")
    try:
        raw = json.loads(content)
    except ValueError:
        m = re.search(r"\{.*\}", content, re.S)
        if not m:
            raise ValueError("the model did not return JSON")
        raw = json.loads(m.group(0))
    out = clean(raw if isinstance(raw, dict) else {})
    out["model"] = model
    return out
