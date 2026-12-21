"""Read vehicles and fuel history from LubeLogger's API and derive what the planner needs:
consumption (L/100km), typical km/day, and an estimate of the fuel in the tank right now."""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from typing import Any

import httpx

from .config import Config


def _num(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _bool(v) -> bool:
    return str(v).strip().lower() in ("true", "1", "yes")


def parse_date(s: str, fmt: str) -> date | None:
    for f in (fmt, "%d/%m/%Y", "%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.strip(), f).date()
        except (ValueError, AttributeError):
            continue
    return None


@dataclass
class VehicleProfile:
    id: int
    name: str
    is_diesel: bool
    is_electric: bool
    odometer: float | None
    odometer_date: date | None
    consumption: float | None           # L/100km
    consumption_samples: int = 0
    km_per_day: float | None = None
    last_full_fill: dict | None = None
    level_estimate: float | None = None  # litres, given a tank size
    level_basis: str = ""
    brands_used: dict = field(default_factory=dict)
    anomalies: list = field(default_factory=list)
    towing_consumption: float | None = None   # L/100km measured on fills tagged towing
    towing_samples: int = 0
    towing_km: float = 0.0

    @property
    def towing_factor_learned(self) -> float | None:
        if self.consumption and self.towing_consumption:
            return self.towing_consumption / self.consumption
        return None
    fills: list[dict] = field(default_factory=list)


class LubeLogger:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        auth = (cfg.lubelogger_user, cfg.lubelogger_password) if cfg.lubelogger_user else None
        self.client = httpx.AsyncClient(base_url=cfg.lubelogger_url, auth=auth, timeout=20)

    async def _get(self, path: str, **params):
        r = await self.client.get(path, params=params)
        r.raise_for_status()
        return r.json()

    async def vehicles(self) -> list[dict]:
        return await self._get("/api/vehicles")

    async def gas_records(self, vid: int) -> list[dict]:
        return await self._get("/api/vehicle/gasrecords", vehicleId=vid)

    async def reminders(self, vid: int) -> list[dict]:
        """Service / part reminders with LubeLogger's urgency (NotUrgent, Urgent, VeryUrgent, PastDue)."""
        return await self._get("/api/vehicle/reminders", vehicleId=vid)

    async def odometer_records(self, vid: int) -> list[dict]:
        try:
            return await self._get("/api/vehicle/odometerrecords", vehicleId=vid)
        except httpx.HTTPError:
            return []

    async def add_gas_record(self, vid: int, record: dict) -> Any:
        """POST /api/vehicle/gasrecords/add (LubeLogger 1.7: JSON body, ISO date)."""
        r = await self.client.post("/api/vehicle/gasrecords/add", params={"vehicleId": vid}, json=record)
        r.raise_for_status()
        try:
            return r.json()
        except ValueError:
            return r.text

    async def add_vehicle(self, vehicle: dict) -> Any:
        """POST /api/vehicles/add. fuelType is Gasoline, Diesel or Electric."""
        r = await self.client.post("/api/vehicles/add", json=vehicle)
        r.raise_for_status()
        try:
            return r.json()
        except ValueError:
            return r.text

    async def add_record(self, kind: str, vid: int, body: dict) -> int | None:
        """POST /api/vehicle/{kind}/add (servicerecords, repairrecords, upgraderecords, taxrecords)."""
        r = await self.client.post(f"/api/vehicle/{kind}/add", params={"vehicleId": vid}, json=body)
        r.raise_for_status()
        j = r.json()
        if not j.get("success", True):
            raise httpx.HTTPError(j.get("message") or "LubeLogger refused the record")
        return (j.get("additionalData") or {}).get("recordId")

    async def update_record(self, kind: str, rid: int, body: dict) -> None:
        r = await self.client.put(f"/api/vehicle/{kind}/update", json={"id": rid, **body})
        r.raise_for_status()
        j = r.json()
        if not j.get("success", True):
            raise httpx.HTTPError(j.get("message") or "LubeLogger refused the update")

    async def delete_record(self, kind: str, rid: int) -> None:
        r = await self.client.delete(f"/api/vehicle/{kind}/delete", params={"id": rid})
        r.raise_for_status()

    async def profile(self, v: dict, towing_periods=()) -> VehicleProfile:
        vid = int(v["id"])
        gas = await self.gas_records(vid)
        odo = await self.odometer_records(vid)
        return analyse(v, gas, odo, self.cfg.lubelogger_date_format, towing_periods=towing_periods)

    async def close(self):
        await self.client.aclose()


def analyse(v: dict, gas: list[dict], odo: list[dict], date_fmt: str = "%d/%m/%Y",
            today: date | None = None, towing_periods: list[tuple[date, date | None]] = ()) -> VehicleProfile:
    """towing_periods: (start, end) dates when the vehicle was towing. A fill dated after the start day
    and up to the end day closes a towing leg (hitching up and filling the same day doesn't count)."""
    today = today or date.today()
    fills = []
    for g in gas:
        d = parse_date(g.get("date", ""), date_fmt)
        fills.append({
            "date": d, "odometer": _num(g.get("odometer")), "litres": _num(g.get("fuelConsumed")),
            "cost": _num(g.get("cost")), "full": _bool(g.get("isFillToFull")),
            "missed": _bool(g.get("missedFuelUp")), "tags": g.get("tags") or "",
            "towing": "tow" in str(g.get("tags") or "").lower() or "tow" in str(g.get("notes") or "").lower().split(),
        })
    for f in fills:
        if f["date"] and any(st < f["date"] <= (en or date.max) for st, en in towing_periods):
            f["towing"] = True
    fills.sort(key=lambda f: (f["odometer"], f["date"] or date.min))

    # Consumption: litres between consecutive full fills / km, skipping segments with a missed fuel-up.
    # A segment counts as towing if any fill in it is tagged towing (tag contains "tow").
    segments = []  # (end_date, km, litres, towing)
    seg_start = None
    acc = 0.0
    bad = False
    tow = False
    for f in fills:
        if seg_start is not None:
            acc += f["litres"]
            bad = bad or f["missed"]
            tow = tow or f["towing"]
        if f["full"]:
            if seg_start is not None and not bad:
                km = f["odometer"] - seg_start["odometer"]
                if km > 20 and acc > 0:
                    segments.append((f["date"], km, acc, tow))
            seg_start, acc, bad, tow = f, 0.0, False, False

    anomalies = []

    def clean(segs, med_ref=None, hi=1.8):
        """Drop segments wildly off the median: almost always an unlogged fill or a wrong odometer."""
        if not segs:
            return segs
        rates = sorted(100 * s[2] / s[1] for s in segs)
        med = med_ref or (rates[len(rates) // 2] if len(segs) >= 3 else None)
        if not med:
            return segs
        good = []
        for s in segs:
            r = 100 * s[2] / s[1]
            if 0.55 * med <= r <= hi * med:
                good.append(s)
            else:
                anomalies.append(f"{s[0]}: {r:.1f} L/100km over {s[1]:.0f} km looks wrong (missed fuel-up?)")
        return good

    def rate(segs, max_km=3000):
        recent, km_sum = [], 0.0
        for s in reversed(segs):  # distance-weighted over the most recent ~3000 km
            recent.append(s)
            km_sum += s[1]
            if km_sum >= max_km:
                break
        c = 100 * sum(s[2] for s in recent) / sum(s[1] for s in recent)
        return c if 2 <= c <= 60 else None

    normal = clean([s for s in segments if not s[3]])
    towing_raw = [s for s in segments if s[3]]
    consumption = rate(normal) if normal else None
    # towing: judge outliers against its own median when there's enough, else against normal (wider band)
    towing = clean(towing_raw) if len(towing_raw) >= 3 else clean(towing_raw, consumption, hi=3.0)
    towing_consumption = rate(towing, 10**9) if towing else None
    segments = normal
    if consumption is None and towing_consumption is None and len(fills) >= 2:
        # No full-to-full pairs: total fuel bought (minus the last fill) over total distance.
        km = fills[-1]["odometer"] - fills[0]["odometer"]
        litres = sum(f["litres"] for f in fills[:-1])
        if km > 200:
            consumption = 100 * litres / km

    # Odometer timeline (gas + odometer records) -> km/day over the last ~90 days.
    pts = [(f["date"], f["odometer"]) for f in fills if f["date"]]
    for o in odo:
        d = parse_date(o.get("date", ""), date_fmt)
        m = _num(o.get("odometer"), None)
        if d and m:
            pts.append((d, m))
    pts.sort()
    km_per_day = None
    latest_odo, latest_date = (pts[-1][1], pts[-1][0]) if pts else (None, None)
    if len(pts) >= 2:
        window_start = latest_date - timedelta(days=90)
        early = next((p for p in pts if p[0] >= window_start), pts[0])
        days = (latest_date - early[0]).days
        if days >= 7:
            km_per_day = max(0.0, (latest_odo - early[1]) / days)

    brands: dict[str, int] = {}
    for f in fills:
        for t in str(f["tags"]).replace(";", ",").split(","):
            if t.strip():
                brands[t.strip()] = brands.get(t.strip(), 0) + 1

    last_full = next((f for f in reversed(fills) if f["full"]), None)
    return VehicleProfile(
        id=int(v["id"]), name=f'{v.get("year", "")} {v.get("make", "")} {v.get("model", "")}'.strip(),
        is_diesel=bool(v.get("isDiesel")), is_electric=bool(v.get("isElectric")),
        odometer=latest_odo, odometer_date=latest_date, consumption=consumption,
        consumption_samples=len(segments), km_per_day=km_per_day, last_full_fill=last_full,
        brands_used=dict(sorted(brands.items(), key=lambda kv: -kv[1])), fills=fills,
        anomalies=anomalies, towing_consumption=towing_consumption, towing_samples=len(towing),
        towing_km=sum(t[1] for t in towing),
    )


def estimate_level(p: VehicleProfile, tank: float, consumption: float, km_per_day: float,
                   manual: dict | None = None, today: date | None = None,
                   recent_consumption: float | None = None,
                   tow_consumption: float | None = None) -> tuple[float, str]:
    """Fuel in the tank now. Anchors on the newest of: a manual reading, or the last full fill;
    adds later partial fills, subtracts distance driven (logged odometer, then km/day since)."""
    today = today or date.today()
    anchor_odo, level, basis = None, None, ""
    since = p.odometer_date  # driving after this date isn't in the odometer yet
    if p.last_full_fill:
        anchor_odo, level = p.last_full_fill["odometer"], tank
        basis = f"full fill at {int(anchor_odo)} km"
    if manual and manual.get("level_litres") is not None and manual.get("level_odometer") is not None:
        if anchor_odo is None or manual["level_odometer"] >= anchor_odo:
            anchor_odo, level = float(manual["level_odometer"]), float(manual["level_litres"])
            basis = (f"OBD2 reading at {int(anchor_odo)} km" if manual.get("level_source") == "obd"
                     else f"manual reading at {int(anchor_odo)} km")
            if manual.get("level_at"):
                try:
                    at = datetime.fromisoformat(str(manual["level_at"]).replace("Z", "+00:00")).date()
                    since = max(since, at) if since else at
                except ValueError:
                    pass
    if anchor_odo is None:
        return tank * 0.5, "no full fill logged; assuming half a tank"

    odo = anchor_odo
    for f in p.fills:
        if f["odometer"] <= anchor_odo:
            continue
        leg_c = tow_consumption if (f.get("towing") and tow_consumption) else consumption
        level -= (f["odometer"] - odo) * leg_c / 100
        level = min(tank, max(0.0, level) + f["litres"])
        odo = f["odometer"]
    if p.odometer and p.odometer > odo:
        level -= (p.odometer - odo) * consumption / 100
        odo = p.odometer
    if since and km_per_day:
        days = max(0, (today - since).days)
        if days:
            level -= days * km_per_day * (recent_consumption or consumption) / 100
            basis += f", +{days} d at {km_per_day:.0f} km/d since last odometer"
    return max(0.0, min(tank, level)), basis


def median_or(values, default):
    vals = [v for v in values if v is not None]
    return statistics.median(vals) if vals else default
