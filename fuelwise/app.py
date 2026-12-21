"""FastAPI app: REST API + static UI + background price polling."""
from __future__ import annotations

import asyncio
import json
import math
import re
import smtplib
import logging
import statistics
import time
from contextlib import asynccontextmanager
from datetime import date as date_cls, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

from . import config as config_mod
from .db import DB, iso, utcnow, fuel_tolerance
from .discounts import Discount, best_fill_cost
from .forecast import Forecaster
from .lubelogger import LubeLogger
from .planner import plan
from .providers import CANONICAL_FUELS, REGISTRY
import fuelwise as fuelwise_pkg
from . import configure as configure_client, user_agent
from . import costs, destinations, drivelog, logos, elevation, energy, invoice_ai, maxspeed, notify, tracks
from . import hadash, phoneapp, planned, wholesale
from .telemetry import (SAMPLE_EVERY_S, HomeAssistant, detect_fill, ha_fuel, ha_location, ha_odometer,
                        measured_consumption, parse_torque, parse_ts, settled_level, torque_sample)

log = logging.getLogger("fuelwise")
STATIC = Path(__file__).parent / "static"


class State:
    cfg: config_mod.Config
    db: DB
    ll: LubeLogger
    providers: dict
    tasks: list
    cache: dict


S = State()


async def poll_loop(name: str, provider, minutes: int):
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        while True:
            try:
                await provider.poll(client)
                S.cache.clear()
            except Exception as e:  # keep polling; surface the error in /api/status
                log.warning("%s poll failed: %s", name, e)
                S.db.provider_status(name, False, error=f"{type(e).__name__}: {e}")
            await asyncio.sleep(max(5, minutes) * 60)


async def housekeeping():
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            S.db.prune(S.cfg.history_days)
            drivelog.prune(S.db, iso(utcnow() - timedelta(days=S.cfg.history_days)))
        except Exception as e:
            log.warning("prune failed: %s", e)
        try:   # scanned files never saved with a cost
            cutoff = iso(utcnow() - timedelta(days=2))
            for a in S.db.q("SELECT * FROM attachments WHERE cost_id IS NULL AND created_at < ?", (cutoff,)):
                (S.files_dir / a["path"]).unlink(missing_ok=True)
                S.db.x("DELETE FROM attachments WHERE id=?", (a["id"],))
        except Exception as e:
            log.warning("attachment cleanup failed: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    S.cfg = config_mod.load()
    configure_client(S.cfg.source_url, S.cfg.contact, S.cfg.geocoder_url)
    S.db = DB(S.cfg.db_path)
    S.ll = LubeLogger(S.cfg)
    S.cache = {}
    S.providers = {}
    S.tasks = []
    for name, pc in S.cfg.providers.items():
        cls = REGISTRY.get(name)
        if not cls or not pc.enabled:
            continue
        prov = cls(pc.options, S.db)
        if not prov.configured:
            S.db.provider_status(name, False, error="enabled but credentials missing in config")
            continue
        S.providers[name] = prov
        S.tasks.append(asyncio.create_task(poll_loop(name, prov, pc.poll_minutes or cls.default_poll_minutes)))
    S.tasks.append(asyncio.create_task(housekeeping()))
    S.tasks.append(asyncio.create_task(reminder_loop()))
    S.tasks.append(asyncio.create_task(ha_sensors_loop()))
    S.tasks.append(asyncio.create_task(drives_loop()))
    S.ha = HomeAssistant([S.cfg.ha_url, S.cfg.ha_fallback_url], S.cfg.ha_token)
    S.maxspeed = maxspeed.MaxSpeed(S.cfg.maxspeed_url)
    S.tstate = {}
    S.tasks.append(asyncio.create_task(ha_poll_loop()))
    wholesale.ensure_schema(S.db)
    drivelog.ensure_schema(S.db)
    costs.ensure_schema(S.db)
    phoneapp.ensure_schema(S.db)
    planned.ensure_schema(S.db)
    S.files_dir = Path(S.cfg.files_dir or Path(S.cfg.db_path).parent / "files")
    S.files_dir.mkdir(parents=True, exist_ok=True)
    S.logos = logos.Logos(Path(S.cfg.db_path).parent / "logos")
    S.tasks.append(asyncio.create_task(wholesale_loop()))
    yield
    for t in S.tasks:
        t.cancel()
    await S.ll.close()


cfg_preview = config_mod.load()
app = FastAPI(title="Fuelwise", lifespan=lifespan, root_path=cfg_preview.root_path)
app.add_middleware(CORSMiddleware, allow_origins=cfg_preview.cors_origins, allow_methods=["*"], allow_headers=["*"])


def zone_for(request: Request | None, tz: str | None = None) -> ZoneInfo:
    """Time zone for "now"/"today": ?tz=, else the browser's X-Timezone header, else the config default."""
    for name in (tz, request.headers.get("x-timezone") if request else None):
        if name:
            try:
                return ZoneInfo(name)
            except Exception:  # unknown/garbage zone name: ignore it
                pass
    return ZoneInfo(S.cfg.timezone)


# ---------------------------------------------------------------- UI / widget
@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/widget.js", include_in_schema=False)
def widget_js():
    return Response((STATIC / "widget.js").read_text(), media_type="application/javascript",
                    headers={"Cache-Control": "no-cache"})


# ---------------------------------------------------------------- status/settings
@app.get("/api/status")
def status():
    provs = {r["provider"]: r for r in S.db.q("SELECT provider, last_ok, last_error, last_error_at, stations, prices FROM provider_state")}
    out = {}
    for name, pc in S.cfg.providers.items():
        out[name] = {"enabled": pc.enabled, "running": name in S.providers, **provs.get(name, {})}
    out["wholesale"] = {"enabled": True, "running": True, **provs.get("wholesale", {})}
    counts = S.db.q1("SELECT (SELECT COUNT(*) FROM stations) stations, (SELECT COUNT(*) FROM current_prices) prices, "
                     "(SELECT COUNT(*) FROM price_history) history, (SELECT MIN(ts) FROM price_history) history_since")
    return {"providers": out, **counts, "lubelogger": S.cfg.lubelogger_url, "fuels": CANONICAL_FUELS,
            "timezone": S.cfg.timezone, "version": fuelwise_pkg.__version__, "source_url": S.cfg.source_url,
            "maps": {"tile_url": S.cfg.tile_url, "fallback_tile_url": S.cfg.fallback_tile_url,
                     "attribution": S.cfg.tile_attribution}}


@app.get("/api/health", include_in_schema=False)
def health():
    return {"ok": True, "version": fuelwise_pkg.__version__}


@app.get("/api/settings")
def get_settings():
    return S.db.settings()


@app.put("/api/settings")
def put_settings(values: dict[str, Any]):
    S.db.set_settings(values)
    S.cache.clear()
    return S.db.settings()


@app.post("/api/poll/{name}")
async def poll_now(name: str):
    prov = S.providers.get(name)
    if not prov:
        raise HTTPException(404, f"provider {name} not running")
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        try:
            res = await prov.poll(client)
        except Exception as e:
            S.db.provider_status(name, False, error=f"{type(e).__name__}: {e}")
            raise HTTPException(502, f"{type(e).__name__}: {e}")
    S.cache.clear()
    return res


# ---------------------------------------------------------------- vehicles
class VehicleSettings(BaseModel):
    tank_litres: Optional[float] = None
    reserve_litres: Optional[float] = None
    fuels: Optional[str] = None
    consumption_override: Optional[float] = None
    km_per_day_override: Optional[float] = None
    towing_factor: Optional[float] = None   # e.g. 1.2 = 20 % more fuel when towing
    fuel_tolerance_pct: Optional[float] = None   # buy the first-listed fuel if within this % (default 2)
    consumption_guess: Optional[float] = None    # typical L/100km, used until fill-ups measure it
    fuel_extra: Optional[dict[str, float]] = None  # {fuel: c/L more you'll pay over the next fuel down `fuels`}
    mass_kg: Optional[float] = None              # as usually driven (kerb + people + gear)
    drag_area_m2: Optional[float] = None         # Cd x frontal area
    enabled: bool = True


def towing_periods(vid: int) -> list:
    """Towing periods as local dates for LubeLogger fill matching."""
    tz = ZoneInfo(S.cfg.timezone)
    out = []
    for r in S.db.q("SELECT start_at, end_at FROM towing_periods WHERE vehicle_id=?", (vid,)):
        st = datetime.fromisoformat(r["start_at"].replace("Z", "+00:00")).astimezone(tz).date()
        en = datetime.fromisoformat(r["end_at"].replace("Z", "+00:00")).astimezone(tz).date() if r["end_at"] else None
        out.append((st, en))
    return out


async def vprofile(v: dict):
    return await S.ll.profile(v, towing_periods(int(v["id"])))


def vsettings(vid: int) -> dict:
    return S.db.q1("""SELECT vs.*, t.name AS trailer_name FROM vehicle_settings vs
                      LEFT JOIN trailers t ON t.id = vs.trailer_id WHERE vs.vehicle_id=?""", (vid,)) or {"vehicle_id": vid}


@app.get("/api/vehicles")
async def vehicles():
    try:
        vs = await S.ll.vehicles()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"LubeLogger unreachable: {e}")
    out = []
    for v in vs:
        p = await vprofile(v)
        out.append({"id": p.id, "name": p.name, "plate": v.get("licensePlate"), "is_diesel": p.is_diesel,
                    "is_electric": p.is_electric, "odometer": p.odometer,
                    "consumption": round(p.consumption, 2) if p.consumption else None,
                    "consumption_samples": p.consumption_samples,
                    "km_per_day": round(p.km_per_day, 1) if p.km_per_day else None,
                    "brands_used": p.brands_used, "settings": vsettings(p.id),
                    "towing_consumption": round(p.towing_consumption, 2) if p.towing_consumption else None,
                    "towing_km": round(p.towing_km), "towing_fills": p.towing_samples,
                    "towing_periods": S.db.q("SELECT * FROM towing_periods WHERE vehicle_id=? ORDER BY start_at DESC", (p.id,))})
    return out


class NewVehicleIn(BaseModel):
    year: int
    make: str
    model: str
    plate: Optional[str] = None
    fuel: str = "petrol"                       # petrol | diesel
    tank_litres: float
    fuels: Optional[str] = None                # e.g. "U91,E10"; default from fuel
    consumption_guess: Optional[float] = None  # typical L/100km until fill-ups measure it
    reserve_litres: Optional[float] = None
    mass_kg: Optional[float] = None            # default: 1,500 petrol / 2,400 diesel


@app.post("/api/vehicles")
async def add_vehicle(body: NewVehicleIn):
    """Create the vehicle in LubeLogger (so fill-ups are logged there) plus its Fuelwise settings."""
    if body.fuel not in ("petrol", "diesel"):
        raise HTTPException(400, "fuel must be petrol or diesel")
    if not 1950 <= body.year <= 2100 or not body.make.strip() or not body.model.strip():
        raise HTTPException(400, "year, make and model are needed")
    if not 10 <= body.tank_litres <= 400:
        raise HTTPException(400, "tank size should be 10-400 L")
    if body.consumption_guess is not None and not 2 <= body.consumption_guess <= 40:
        raise HTTPException(400, "typical consumption should be 2-40 L/100km")
    before = {int(v["id"]) for v in await S.ll.vehicles()}
    try:
        await S.ll.add_vehicle({"year": body.year, "make": body.make.strip(), "model": body.model.strip(),
                                "identifier": "LicensePlate", "licensePlate": (body.plate or "").strip().upper(),
                                "fuelType": "Diesel" if body.fuel == "diesel" else "Gasoline"})
    except httpx.HTTPError as e:
        raise HTTPException(502, f"LubeLogger refused the vehicle: {e}")
    new = [v for v in await S.ll.vehicles() if int(v["id"]) not in before]
    if not new:
        raise HTTPException(502, "LubeLogger did not create the vehicle")
    vid = int(new[0]["id"])
    fuels, _ = check_fuels(body.fuels or ("DL" if body.fuel == "diesel" else "U91,E10"), None)
    from .db import DIESEL_FUELS
    if (fuels.split(",")[0] in DIESEL_FUELS) != (body.fuel == "diesel"):
        raise HTTPException(400, f"{fuels} doesn't suit a {body.fuel} engine")
    mass = body.mass_kg or (2400.0 if body.fuel == "diesel" else 1500.0)
    cda = 1.0 if mass >= 2000 else 0.75
    S.db.x("""INSERT INTO vehicle_settings(vehicle_id, tank_litres, reserve_litres, fuels, consumption_guess, mass_kg,
              drag_area_m2, enabled) VALUES (?,?,?,?,?,?,?,1) ON CONFLICT(vehicle_id) DO UPDATE SET
              tank_litres=excluded.tank_litres, reserve_litres=excluded.reserve_litres, fuels=excluded.fuels,
              consumption_guess=excluded.consumption_guess, mass_kg=excluded.mass_kg, drag_area_m2=excluded.drag_area_m2""",
           (vid, body.tank_litres, body.reserve_litres, fuels.upper(), body.consumption_guess, mass, cda))
    S.cache.clear()
    return {"id": vid, "name": f"{body.year} {body.make.strip()} {body.model.strip()}", "settings": vsettings(vid)}


def check_fuels(fuels: str | None, extra: dict | None) -> tuple[str | None, str | None]:
    """Validate an ordered fuel list (no diesel/petrol mix) and per-fuel extras; returns DB values."""
    from .db import DIESEL_FUELS
    lst = [f.strip().upper() for f in (fuels or "").split(",") if f.strip()]
    if not lst:
        return None, None
    bad = [f for f in lst if f not in CANONICAL_FUELS]
    if bad:
        raise HTTPException(400, f"unknown fuel {', '.join(bad)}; use {', '.join(CANONICAL_FUELS)}")
    if len(set(lst)) != len(lst):
        raise HTTPException(400, "a fuel is listed twice")
    if any(f in DIESEL_FUELS for f in lst) and any(f not in DIESEL_FUELS for f in lst):
        raise HTTPException(400, "diesel and petrol fuels can't both be accepted by one vehicle")
    ex = None
    if extra is not None:
        ex = {}
        for f, v in extra.items():
            f = f.upper()
            if f in lst and v is not None:
                if not 0 <= float(v) <= 50:
                    raise HTTPException(400, f"extra for {f} should be 0-50 c/L")
                ex[f] = round(float(v), 1)
        ex = json.dumps(ex)
    return ",".join(lst), ex


@app.put("/api/vehicles/{vid}/settings")
def put_vehicle_settings(vid: int, body: VehicleSettings):
    d = body.model_dump()
    d["fuels"], d["fuel_extra"] = check_fuels(d["fuels"], d["fuel_extra"])
    if d["fuel_extra"] is None:   # not sent: keep what's stored
        d["fuel_extra"] = vsettings(vid).get("fuel_extra")
    if d["towing_factor"] is not None and not 1.0 <= d["towing_factor"] <= 3.0:
        raise HTTPException(400, "towing factor should be between 1.0 and 3.0 (1.2 = +20 %)")
    S.db.x("""INSERT INTO vehicle_settings(vehicle_id, tank_litres, reserve_litres, fuels, consumption_override,
              km_per_day_override, towing_factor, fuel_tolerance_pct, mass_kg, drag_area_m2, consumption_guess,
              fuel_extra, enabled)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(vehicle_id) DO UPDATE SET tank_litres=excluded.tank_litres,
              reserve_litres=excluded.reserve_litres, fuels=excluded.fuels,
              consumption_override=excluded.consumption_override,
              km_per_day_override=excluded.km_per_day_override, towing_factor=excluded.towing_factor,
              fuel_tolerance_pct=excluded.fuel_tolerance_pct, mass_kg=excluded.mass_kg,
              drag_area_m2=excluded.drag_area_m2, consumption_guess=excluded.consumption_guess,
              fuel_extra=excluded.fuel_extra, enabled=excluded.enabled""",
           (vid, d["tank_litres"], d["reserve_litres"], d["fuels"],
            d["consumption_override"], d["km_per_day_override"], d["towing_factor"], d["fuel_tolerance_pct"],
            d["mass_kg"], d["drag_area_m2"], d["consumption_guess"], d["fuel_extra"], int(d["enabled"])))
    S.cache.clear()
    return vsettings(vid)


class TowingIn(BaseModel):
    on: bool
    factor: Optional[float] = None
    note: Optional[str] = None
    trailer_id: Optional[int] = None


@app.post("/api/vehicles/{vid}/towing")
def set_towing(vid: int, body: TowingIn):
    """Switch towing on/off. Records a towing period so later fills can measure the real penalty."""
    now = iso(utcnow())
    if body.factor is not None and not 1.0 <= body.factor <= 3.0:
        raise HTTPException(400, "towing factor should be between 1.0 and 3.0")
    S.db.x("INSERT OR IGNORE INTO vehicle_settings(vehicle_id) VALUES (?)", (vid,))
    open_p = S.db.q1("SELECT id FROM towing_periods WHERE vehicle_id=? AND end_at IS NULL", (vid,))
    if body.on:
        if body.factor is not None:
            S.db.x("UPDATE vehicle_settings SET towing_factor=? WHERE vehicle_id=?", (body.factor, vid))
        if body.trailer_id is not None:
            if body.trailer_id and not S.db.q1("SELECT 1 FROM trailers WHERE id=?", (body.trailer_id,)):
                raise HTTPException(404, "trailer not found")
            S.db.x("UPDATE vehicle_settings SET trailer_id=? WHERE vehicle_id=?", (body.trailer_id or None, vid))
            if open_p:   # changed trailer mid-period: close it and start a new one
                S.db.x("UPDATE towing_periods SET end_at=? WHERE id=?", (now, open_p["id"]))
                open_p = None
        if not open_p:
            vs_ = S.db.q1("SELECT towing_factor, trailer_id FROM vehicle_settings WHERE vehicle_id=?", (vid,))
            S.db.x("INSERT INTO towing_periods(vehicle_id, start_at, factor, note, trailer_id) VALUES (?,?,?,?,?)",
                   (vid, now, vs_["towing_factor"], body.note, vs_["trailer_id"]))
        S.db.x("UPDATE vehicle_settings SET towing=1, towing_since=COALESCE(towing_since, ?) WHERE vehicle_id=?", (now, vid))
    else:
        if open_p:
            S.db.x("UPDATE towing_periods SET end_at=? WHERE id=?", (now, open_p["id"]))
        S.db.x("UPDATE vehicle_settings SET towing=0, towing_since=NULL WHERE vehicle_id=?", (vid,))
    S.cache.clear()
    return {**vsettings(vid), "periods": S.db.q("SELECT * FROM towing_periods WHERE vehicle_id=? ORDER BY start_at DESC", (vid,))}


# ---------------------------------------------------------------- trailers
class TrailerIn(BaseModel):
    name: str
    kind: str = "other"
    mass_kg: float
    width_m: Optional[float] = None
    height_m: Optional[float] = None
    length_m: Optional[float] = None
    drag_area_m2: Optional[float] = None
    hill_drop_kmh: Optional[float] = None    # km/h below the limit on hilly road while towing it
    steep_drop_kmh: Optional[float] = None   # ... on the steepest climbs
    notes: Optional[str] = None
    active: bool = True


def _check_trailer(t: TrailerIn) -> dict:
    d = t.model_dump()
    if d["kind"] not in energy.TRAILER_KINDS:
        raise HTTPException(400, f"kind must be one of {', '.join(energy.TRAILER_KINDS)}")
    if not 0 < d["mass_kg"] <= 10000:
        raise HTTPException(400, "mass_kg should be between 0 and 10,000")
    for k, hi in (("width_m", 3.5), ("height_m", 4.5), ("length_m", 20), ("drag_area_m2", 6),
                  ("hill_drop_kmh", 60), ("steep_drop_kmh", 80)):
        if d[k] is not None and not 0 <= d[k] <= hi:
            raise HTTPException(400, f"{k} looks wrong")
    d["active"] = int(d["active"])
    return d


def trailer_view(t: dict, vset: dict | None = None, fuel: str = "diesel") -> dict:
    """A trailer plus its estimated drag and what it does to fuel use behind this vehicle."""
    vset = vset or {}
    auto = energy.trailer_drag_area(t["kind"], t.get("width_m") or 1.8, t.get("height_m") or 1.5,
                                    energy.DEFAULT_VEHICLE["height_m"])
    alone, rig = energy.Rig.build(vset, None, fuel), energy.Rig.build(vset, t, fuel)
    hw = lambda r: energy.piece_fuel(r, 100_000, 100 / 3.6, 0, 100 / 3.6)
    town = lambda r: energy.piece_fuel(r, 100_000, 50 / 3.6, 0, 50 / 3.6, stops=100 * energy.URBAN_STOPS_PER_KM)
    climb = lambda r: energy.piece_fuel(r, 10_000, 80 / 3.6, 500, 80 / 3.6)   # 5 % grade
    hill, steep = energy.towing_drops(t)
    return {**t, "drag_area_auto": auto, "hill_drop_auto": hill, "steep_drop_auto": steep,
            "learned_speeds": drivelog.learn(S.db, t["id"]) if t.get("id") else None, "kind_label": energy.TRAILER_KINDS.get(t["kind"], {}).get("label"),
            "extra_pct": {"highway_100": round(100 * (hw(rig) / hw(alone) - 1)),
                          "town_50": round(100 * (town(rig) / town(alone) - 1)),
                          "climb_5pct": round(100 * (climb(rig) / climb(alone) - 1)),
                          "mixed": round(100 * (energy.reference_l_100km(rig) / energy.reference_l_100km(alone) - 1))}}


def fuel_kind(fuels: list[str]) -> str:
    return "diesel" if any(f in ("DL", "PDL", "B20") for f in fuels) else "petrol"


def current_trailer(vset: dict) -> dict | None:
    tid = vset.get("trailer_id")
    return S.db.q1("SELECT * FROM trailers WHERE id=?", (tid,)) if tid else None


@app.get("/api/trailers")
def list_trailers(vehicle_id: Optional[int] = None):
    vs = vsettings(vehicle_id) if vehicle_id else {}
    fuels = [f.strip().upper() for f in (vs.get("fuels") or "DL").split(",") if f.strip()]
    return {"kinds": {k: v["label"] for k, v in energy.TRAILER_KINDS.items()},
            "current": vs.get("trailer_id"),
            "trailers": [trailer_view(t, vs, fuel_kind(fuels)) for t in S.db.q("SELECT * FROM trailers ORDER BY name")]}


@app.post("/api/trailers")
def add_trailer(t: TrailerIn):
    d = _check_trailer(t)
    tid = S.db.x("""INSERT INTO trailers(name, kind, mass_kg, width_m, height_m, length_m, drag_area_m2, hill_drop_kmh,
                    steep_drop_kmh, notes, active)
                    VALUES (:name, :kind, :mass_kg, :width_m, :height_m, :length_m, :drag_area_m2, :hill_drop_kmh,
                    :steep_drop_kmh, :notes, :active)""", d)
    S.cache.clear()
    return trailer_view(S.db.q1("SELECT * FROM trailers WHERE id=?", (tid,)))


@app.put("/api/trailers/{tid}")
def edit_trailer(tid: int, t: TrailerIn):
    d = _check_trailer(t)
    if not S.db.q1("SELECT 1 FROM trailers WHERE id=?", (tid,)):
        raise HTTPException(404, "trailer not found")
    S.db.x("""UPDATE trailers SET name=:name, kind=:kind, mass_kg=:mass_kg, width_m=:width_m, height_m=:height_m,
              length_m=:length_m, drag_area_m2=:drag_area_m2, hill_drop_kmh=:hill_drop_kmh, steep_drop_kmh=:steep_drop_kmh,
              notes=:notes, active=:active WHERE id=:id""", {**d, "id": tid})
    S.cache.clear()
    return trailer_view(S.db.q1("SELECT * FROM trailers WHERE id=?", (tid,)))


@app.delete("/api/trailers/{tid}")
def delete_trailer(tid: int):
    S.db.x("UPDATE vehicle_settings SET trailer_id=NULL WHERE trailer_id=?", (tid,))
    S.db.x("DELETE FROM trailers WHERE id=?", (tid,))
    S.cache.clear()
    return {"ok": True}


@app.delete("/api/towing-periods/{pid}")
def delete_towing_period(pid: int):
    S.db.x("DELETE FROM towing_periods WHERE id=?", (pid,))
    S.cache.clear()
    return {"ok": True}


class LevelReading(BaseModel):
    litres: Optional[float] = None
    percent: Optional[float] = None
    odometer: Optional[float] = None


@app.post("/api/vehicles/{vid}/level")
async def set_level(vid: int, body: LevelReading):
    vs = vsettings(vid)
    litres = body.litres
    if litres is None and body.percent is not None:
        if not vs.get("tank_litres"):
            raise HTTPException(400, "set the tank size first")
        litres = vs["tank_litres"] * body.percent / 100
    if litres is None:
        raise HTTPException(400, "litres or percent required")
    odo = body.odometer
    if odo is None:
        v = next((v for v in await S.ll.vehicles() if int(v["id"]) == vid), None)
        if not v:
            raise HTTPException(404, "vehicle not found")
        odo = (await vprofile(v)).odometer
    S.db.x("""INSERT INTO vehicle_settings(vehicle_id, level_litres, level_odometer, level_at, level_source)
              VALUES (?,?,?,?, 'manual')
              ON CONFLICT(vehicle_id) DO UPDATE SET level_litres=excluded.level_litres,
              level_odometer=excluded.level_odometer, level_at=excluded.level_at, level_source='manual'""",
           (vid, litres, odo, iso(utcnow())))
    S.cache.clear()
    return vsettings(vid)


# ---------------------------------------------------------------- discounts
class DiscountIn(BaseModel):
    name: str
    scope: str = "brand"
    brand: Optional[str] = None
    station_id: Optional[str] = None
    cents_off: float = 0
    percent_off: float = 0
    fixed_off: float = 0
    min_spend: float = 0
    fuels: Optional[str] = None
    min_litres: float = 0
    max_litres: Optional[float] = None
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None
    weekdays: Optional[str] = None
    uses_remaining: Optional[int] = None
    stackable: bool = False
    notes: Optional[str] = None
    active: bool = True


DISCOUNT_COLS = list(DiscountIn.model_fields)


def _clean_discount(d: DiscountIn) -> dict:
    v = d.model_dump()
    if v["scope"] not in ("brand", "station", "any"):
        raise HTTPException(400, "scope must be brand, station or any")
    if v["scope"] == "brand" and not v["brand"]:
        raise HTTPException(400, "brand required for a brand discount")
    if v["scope"] == "station" and not v["station_id"]:
        raise HTTPException(400, "station_id required for a station discount")
    for k in ("valid_from", "valid_until", "weekdays", "fuels", "brand", "station_id", "notes"):
        v[k] = v[k] or None
    v["stackable"], v["active"] = int(v["stackable"]), int(v["active"])
    return v


@app.get("/api/discounts")
def list_discounts():
    return S.db.q("""SELECT d.*, s.name AS station_name, s.address AS station_address FROM discounts d
                     LEFT JOIN stations s ON s.id = d.station_id ORDER BY d.active DESC, d.name""")


@app.post("/api/discounts")
def add_discount(d: DiscountIn):
    v = _clean_discount(d)
    cols = ",".join(DISCOUNT_COLS)
    rid = S.db.x(f"INSERT INTO discounts({cols}, created_at) VALUES ({','.join('?' * len(DISCOUNT_COLS))}, ?)",
                 [v[c] for c in DISCOUNT_COLS] + [iso(utcnow())])
    S.cache.clear()
    return S.db.q1("SELECT * FROM discounts WHERE id=?", (rid,))


@app.put("/api/discounts/{did}")
def update_discount(did: int, d: DiscountIn):
    v = _clean_discount(d)
    S.db.x(f"UPDATE discounts SET {','.join(c + '=?' for c in DISCOUNT_COLS)} WHERE id=?",
           [v[c] for c in DISCOUNT_COLS] + [did])
    S.cache.clear()
    return S.db.q1("SELECT * FROM discounts WHERE id=?", (did,))


@app.post("/api/discounts/{did}/use")
def use_discount(did: int):
    """Mark a coupon/docket as used once (decrements uses_remaining, deactivates at 0)."""
    S.db.x("""UPDATE discounts SET uses_remaining = MAX(0, uses_remaining - 1),
              active = CASE WHEN uses_remaining - 1 <= 0 THEN 0 ELSE active END
              WHERE id=? AND uses_remaining IS NOT NULL""", (did,))
    S.cache.clear()
    return S.db.q1("SELECT * FROM discounts WHERE id=?", (did,))


@app.delete("/api/discounts/{did}")
def delete_discount(did: int):
    S.db.x("DELETE FROM discounts WHERE id=?", (did,))
    S.cache.clear()
    return {"ok": True}


# ---------------------------------------------------------------- trips
class TripIn(BaseModel):
    name: str
    kind: str = "regular"
    pair_id: Optional[int] = None
    reverse: bool = False
    towing: bool = False
    vehicle_id: Optional[int] = None
    weekdays: Optional[str] = None
    date: Optional[str] = None
    end_date: Optional[str] = None
    round_trip: bool = True
    distance_km: Optional[float] = None
    waypoints: list[list[Any]] = []
    detour_km: float = 2.0
    notes: Optional[str] = None
    active: bool = True


def _trip_vals(t: TripIn) -> list:
    import json
    if t.kind not in ("regular", "special"):
        raise HTTPException(400, "kind must be regular or special")
    if t.kind == "regular" and not t.weekdays:
        raise HTTPException(400, "regular trips need weekdays")
    if t.kind == "special" and not t.date:
        raise HTTPException(400, "special trips need a date")
    if not t.waypoints and not t.distance_km and not t.pair_id:
        raise HTTPException(400, "pick a location pair, or give waypoints or a distance")
    if t.pair_id and not S.db.q1("SELECT id FROM location_pairs WHERE id=?", (t.pair_id,)):
        raise HTTPException(400, "unknown location pair")
    wps = []
    for w in t.waypoints:
        try:
            wps.append([float(w[0]), float(w[1])] + ([str(w[2])] if len(w) > 2 else []))
        except (ValueError, IndexError, TypeError):
            raise HTTPException(400, f"bad waypoint {w!r}; expected [lat, lon, label]")
    return [t.name, t.kind, t.vehicle_id, t.weekdays or None, t.date or None, t.end_date or None,
            int(t.round_trip), t.distance_km, json.dumps(wps), t.detour_km, t.notes, int(t.active),
            t.pair_id, int(t.reverse), int(t.towing)]


TRIP_COLS = ("name, kind, vehicle_id, weekdays, date, end_date, round_trip, distance_km, waypoints, detour_km, "
             "notes, active, pair_id, reverse, towing")
N_TRIP_COLS = len(TRIP_COLS.split(","))


@app.get("/api/trips")
def list_trips():
    import json
    rows = S.db.q("""SELECT t.*, p.name pair_name, a.name from_name, b.name to_name FROM trips t
                     LEFT JOIN location_pairs p ON p.id = t.pair_id
                     LEFT JOIN locations a ON a.id = p.from_id LEFT JOIN locations b ON b.id = p.to_id
                     ORDER BY t.kind, COALESCE(t.date, ''), t.name""")
    for r in rows:
        r["waypoints"] = json.loads(r["waypoints"] or "[]")
    return rows


def resolve_trip_rows(rows: list[dict]) -> list[dict]:
    """Attach the road path of a trip's location pair for the planner."""
    out = []
    for r in rows:
        if r.get("pair_id"):
            res = S.db.pair_path(r["pair_id"], bool(r.get("reverse")))
            if not res:
                continue  # pair deleted
            path, km, pair = res
            r = {**r, "_path": path, "_km": km, "detour_km": r.get("detour_km") or pair["detour_km"]}
        out.append(r)
    return out


@app.post("/api/trips")
def add_trip(t: TripIn):
    rid = S.db.x(f"INSERT INTO trips({TRIP_COLS}) VALUES ({','.join('?' * N_TRIP_COLS)})", _trip_vals(t))
    S.cache.clear()
    return {"id": rid}


@app.put("/api/trips/{tid}")
def update_trip(tid: int, t: TripIn):
    sets = ",".join(f"{c.strip()}=?" for c in TRIP_COLS.split(","))
    S.db.x(f"UPDATE trips SET {sets} WHERE id=?", _trip_vals(t) + [tid])
    S.cache.clear()
    return {"id": tid}


@app.delete("/api/trips/{tid}")
def delete_trip(tid: int):
    S.db.x("DELETE FROM trips WHERE id=?", (tid,))
    S.cache.clear()
    return {"ok": True}


# ---------------------------------------------------------------- locations
class LocationIn(BaseModel):
    name: str
    lat: float
    lon: float
    address: Optional[str] = None
    is_home: bool = False
    notes: Optional[str] = None
    aliases: Optional[str] = None      # other names to find it by, comma-separated ("Gran's, Nan's place")
    icon: Optional[str] = None         # one emoji for the navigator chips
    pin: str = "auto"                  # auto (suggest when likely) | always | never (searchable only)


def _loc_vals(l: LocationIn) -> list:
    if not (-90 <= l.lat <= 90 and -180 <= l.lon <= 180):
        raise HTTPException(400, "latitude/longitude out of range")
    if not l.name.strip():
        raise HTTPException(400, "name required")
    if l.pin not in ("auto", "always", "never"):
        raise HTTPException(400, "pin must be auto, always or never")
    return [l.name.strip()[:80], l.lat, l.lon, l.address or None, int(l.is_home), l.notes or None,
            (l.aliases or "").strip()[:200] or None, (l.icon or "").strip()[:8] or None, l.pin]


def _set_home(lid: int, is_home: bool) -> None:
    if is_home:
        S.db.x("UPDATE locations SET is_home = CASE WHEN id=? THEN 1 ELSE 0 END", (lid,))


@app.get("/api/locations")
def list_locations():
    return S.db.q("SELECT * FROM locations ORDER BY is_home DESC, name")


@app.post("/api/locations")
def add_location(l: LocationIn):
    first = S.db.q1("SELECT COUNT(*) n FROM locations")["n"] == 0
    lid = S.db.x("INSERT INTO locations(name, lat, lon, address, is_home, notes, aliases, icon, pin) VALUES (?,?,?,?,?,?,?,?,?)",
                 _loc_vals(l))
    _set_home(lid, l.is_home or first)  # the first location becomes home unless you say otherwise
    S.cache.clear()
    return S.db.q1("SELECT * FROM locations WHERE id=?", (lid,))


@app.put("/api/locations/{lid}")
def update_location(lid: int, l: LocationIn):
    S.db.x("UPDATE locations SET name=?, lat=?, lon=?, address=?, is_home=?, notes=?, aliases=?, icon=?, pin=? WHERE id=?",
           _loc_vals(l) + [lid])
    _set_home(lid, l.is_home)
    # moving an endpoint invalidates fetched road geometry
    S.db.x("""UPDATE location_pairs SET geometry=NULL, distance_km=NULL, route_source=NULL
              WHERE (from_id=? OR to_id=?) AND route_source='osrm'""", (lid, lid))
    S.cache.clear()
    return S.db.q1("SELECT * FROM locations WHERE id=?", (lid,))


@app.get("/api/destinations/suggest")
def suggest_destinations(request: Request, lat: Optional[float] = None, lon: Optional[float] = None, limit: int = 6,
                         tz: Optional[str] = None):
    """Likely destinations right now (time of day, weekday, where you are, history); not where you already are."""
    return destinations.suggest(S.db, zone_for(request, tz), lat=lat, lon=lon, limit=max(1, min(20, limit)))


@app.get("/api/destinations/search")
def search_destinations(request: Request, q: str, lat: Optional[float] = None, lon: Optional[float] = None,
                        tz: Optional[str] = None):
    """Type-ahead over saved locations (name, aliases, address) and visited places; local only."""
    return destinations.search(S.db, q[:80], zone_for(request, tz), lat=lat, lon=lon)


class ChoiceIn(BaseModel):
    lat: float
    lon: float
    name: Optional[str] = None
    location_id: Optional[int] = None
    origin: Optional[list[float]] = None


@app.post("/api/destinations/chosen")
def destination_chosen(c: ChoiceIn):
    """The navigator started a trip here: one more data point for suggestions."""
    o = c.origin if c.origin and len(c.origin) == 2 else [None, None]
    S.db.x("INSERT INTO nav_choices(t, lat, lon, name, location_id, origin_lat, origin_lon) VALUES (?,?,?,?,?,?,?)",
           (iso(utcnow()), c.lat, c.lon, (c.name or "")[:120] or None, c.location_id, o[0], o[1]))
    return {"ok": True}


@app.delete("/api/locations/{lid}")
def delete_location(lid: int):
    used = S.db.q1("SELECT COUNT(*) n FROM location_pairs WHERE from_id=? OR to_id=?", (lid, lid))["n"]
    if used:
        raise HTTPException(409, f"used by {used} location pair(s); delete those first")
    S.db.x("DELETE FROM locations WHERE id=?", (lid,))
    S.cache.clear()
    return {"ok": True}


@app.get("/api/geocode")
async def geocode(q: str):
    """Address search via OpenStreetMap Nominatim (only called when you press Search)."""
    async with httpx.AsyncClient(timeout=15, headers={"User-Agent": user_agent()}) as c:
        r = await c.get(f"{fuelwise_pkg.geocoder_url}/search",
                        params={"q": q, "format": "jsonv2", "limit": 6, "countrycodes": "au"})
        if r.status_code != 200:
            raise HTTPException(502, f"geocoder returned {r.status_code}")
        return [{"name": x.get("display_name"), "lat": float(x["lat"]), "lon": float(x["lon"])} for x in r.json()]


class PairIn(BaseModel):
    name: Optional[str] = None
    from_id: int
    to_id: int
    via: list[list[Any]] = []
    distance_km: Optional[float] = None
    detour_km: float = 1.5
    notes: Optional[str] = None


def _pair_vals(p: PairIn) -> list:
    import json
    if p.from_id == p.to_id:
        raise HTTPException(400, "from and to must be different locations")
    for lid in (p.from_id, p.to_id):
        if not S.db.q1("SELECT id FROM locations WHERE id=?", (lid,)):
            raise HTTPException(400, f"unknown location {lid}")
    via = []
    for w in p.via:
        try:
            via.append([float(w[0]), float(w[1])] + ([str(w[2])] if len(w) > 2 else []))
        except (ValueError, IndexError, TypeError):
            raise HTTPException(400, f"bad via point {w!r}; expected [lat, lon, label]")
    return [p.name or None, p.from_id, p.to_id, json.dumps(via), p.distance_km,
            "manual" if p.distance_km else None, p.detour_km, p.notes or None]


PAIR_SELECT = """SELECT p.id, p.name, p.from_id, p.to_id, p.via, p.distance_km, p.route_source, p.detour_km, p.notes,
                        p.geometry IS NOT NULL has_geometry, a.name from_name, b.name to_name
                 FROM location_pairs p JOIN locations a ON a.id=p.from_id JOIN locations b ON b.id=p.to_id"""


@app.get("/api/pairs")
def list_pairs():
    import json
    rows = S.db.q(PAIR_SELECT + " ORDER BY a.name, b.name")
    for r in rows:
        r["via"] = json.loads(r["via"] or "[]")
        r["label"] = r["name"] or f"{r['from_name']} ⇄ {r['to_name']}"
    return rows


@app.get("/api/pairs/{pid}/path")
def pair_path(pid: int, reverse: bool = False):
    res = S.db.pair_path(pid, reverse)
    if not res:
        raise HTTPException(404, "pair not found")
    return {"path": res[0], "distance_km": res[1]}


@app.post("/api/pairs")
def add_pair(p: PairIn):
    pid = S.db.x("""INSERT INTO location_pairs(name, from_id, to_id, via, distance_km, route_source, detour_km, notes)
                    VALUES (?,?,?,?,?,?,?,?)""", _pair_vals(p))
    S.cache.clear()
    return {"id": pid}


@app.put("/api/pairs/{pid}")
def update_pair(pid: int, p: PairIn):
    S.db.x("""UPDATE location_pairs SET name=?, from_id=?, to_id=?, via=?, distance_km=?, route_source=?,
              detour_km=?, notes=?, geometry=NULL WHERE id=?""", _pair_vals(p) + [pid])
    S.cache.clear()
    return {"id": pid}


@app.delete("/api/pairs/{pid}")
def delete_pair(pid: int):
    used = S.db.q1("SELECT COUNT(*) n FROM trips WHERE pair_id=?", (pid,))["n"]
    if used:
        raise HTTPException(409, f"used by {used} trip(s); change or delete those first")
    S.db.x("DELETE FROM location_pairs WHERE id=?", (pid,))
    S.cache.clear()
    return {"ok": True}


_route_cache: dict = {}


async def osrm_route(points: list[tuple[float, float]]) -> dict:
    """Driving route via the public OSRM server. Returns dict(path, distance_km, duration_min)."""
    from .geo import simplify
    key = tuple((round(a, 3), round(b, 3)) for a, b in points)
    hit = _route_cache.get(key)
    if hit and time.time() - hit[0] < 1800:
        return hit[1]
    coords = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in points)
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": user_agent()}) as c:
        r = await c.get(f"https://router.project-osrm.org/route/v1/driving/{coords}",
                        params={"overview": "full", "geometries": "geojson"})
    j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code != 200 or j.get("code") != "Ok":
        raise HTTPException(502, f"routing failed: {j.get('message') or r.status_code}")
    route = j["routes"][0]
    out = {"path": simplify([(lat, lon) for lon, lat in route["geometry"]["coordinates"]], 0.1),
           "distance_km": round(route["distance"] / 1000, 1), "duration_min": round(route["duration"] / 60)}
    _route_cache[key] = (time.time(), out)
    return out


@app.post("/api/pairs/{pid}/route")
async def fetch_pair_route(pid: int):
    """Fetch the driving route (OpenStreetMap OSRM demo server) and store simplified geometry + road km."""
    import json
    from .geo import simplify
    p = S.db.q1("""SELECT p.*, a.lat from_lat, a.lon from_lon, b.lat to_lat, b.lon to_lon FROM location_pairs p
                   JOIN locations a ON a.id=p.from_id JOIN locations b ON b.id=p.to_id WHERE p.id=?""", (pid,))
    if not p:
        raise HTTPException(404, "pair not found")
    pts = [(p["from_lat"], p["from_lon"])] + [tuple(v[:2]) for v in json.loads(p["via"] or "[]")] + [(p["to_lat"], p["to_lon"])]
    route = await osrm_route(pts)
    geom = route["path"]
    S.db.x("UPDATE location_pairs SET geometry=?, distance_km=?, route_source='osrm' WHERE id=?",
           (json.dumps([[round(a, 5), round(b, 5)] for a, b in geom]), route["distance_km"], pid))
    S.cache.clear()
    return {"distance_km": route["distance_km"], "duration_min": route["duration_min"], "points": len(geom)}


@app.get("/api/route-check")
async def route_check_api(request: Request, pair_id: int, range_km: float, reverse: bool = False,
                          vehicle_id: Optional[int] = None, litres: Optional[float] = None, tz: Optional[str] = None):
    """Driving this pair now with `range_km` left: where should I stop?"""
    from .routecheck import route_check
    res = S.db.pair_path(pair_id, reverse)
    if not res:
        raise HTTPException(404, "pair not found")
    path, km, pair = res
    vs = vsettings(vehicle_id) if vehicle_id else {}
    fuels = [f.strip().upper() for f in (vs.get("fuels") or "DL,U91").split(",") if f.strip()]
    if litres is None:
        litres = max(20.0, (vs.get("tank_litres") or 60) * 0.8)
    st = S.db.settings()
    out = route_check(S.db, path, km, fuels, range_km, litres, S.db.q("SELECT * FROM discounts WHERE active=1"),
                      detour_km=pair["detour_km"] or 1.5, road_factor=float(st.get("road_factor") or 1.25),
                      max_age_days=float(st.get("max_price_age_days") or 4),
                      today=datetime.now(zone_for(request, tz)).date(),
                      prefer=fuel_tolerance(vsettings(vehicle_id) if vehicle_id else {}))
    out["from"], out["to"] = (pair["to_name"], pair["from_name"]) if reverse else (pair["from_name"], pair["to_name"])
    out["path"] = path
    return out


async def vehicle_basics(vehicle_id: Optional[int]) -> tuple[list[str], float, float]:
    """(fuels, consumption L/100km, tank litres) for a vehicle, with sensible fallbacks."""
    vs = vsettings(vehicle_id) if vehicle_id else {}
    cons = vs.get("consumption_override")
    is_diesel = True
    if vehicle_id and not cons:
        try:
            v = next((v for v in await S.ll.vehicles() if int(v["id"]) == vehicle_id), None)
            if v:
                is_diesel = bool(v.get("isDiesel"))
                cons = (await vprofile(v)).consumption
        except httpx.HTTPError:
            pass
    fuels = [f.strip().upper() for f in (vs.get("fuels") or ("DL" if is_diesel else "U91,E10")).split(",") if f.strip()]
    cons = float(cons or 10.0)
    if vs.get("towing"):
        cons *= float(vs.get("towing_factor") or 1.2)
    return fuels, cons, float(vs.get("tank_litres") or 60)


@app.get("/api/nearby")
async def nearby(request: Request, lat: float, lon: float, radius_km: float = 10, vehicle_id: Optional[int] = None,
                 litres: Optional[float] = None, tz: Optional[str] = None, limit: int = 40):
    """Stations around a GPS position, ranked by what a fill really costs: pump price, your discounts,
    and the fuel burnt driving there and back."""
    from .geo import bbox_around, haversine_km
    import statistics
    fuels, cons, tank = await vehicle_basics(vehicle_id)
    litres = litres or round(tank * 0.6)
    st = S.db.settings()
    road = float(st.get("road_factor") or 1.25)
    today = datetime.now(zone_for(request, tz)).date()
    discounts = [Discount.from_row(d) for d in S.db.q("SELECT * FROM discounts WHERE active=1")]
    bonus = fuel_tolerance(vsettings(vehicle_id) if vehicle_id else {})
    rows = S.db.stations_in_bbox(bbox_around([(lat, lon)], radius_km), fuels, float(st.get("max_price_age_days") or 4),
                                 bonus)
    best: dict[str, dict] = {}
    for r in rows:
        km = haversine_km(lat, lon, r["lat"], r["lon"]) * road
        if km > radius_km * road:
            continue
        elig = [d for d in discounts if d.eligible(r, r["fuel"], today)]
        cost, used = best_fill_cost(r["price"], litres, elig)
        item = {"station_id": r["id"], "station": r["name"], "brand": r["brand"], "address": r["address"],
                "lat": r["lat"], "lon": r["lon"], "fuel": r["fuel"], "price": r["price"], "km": round(km, 1),
                "fill_cost": round(cost, 2), "effective_cpl": round(100 * cost / litres, 1),
                "discounts": [d.name for d in used], "updated": r.get("reported_at")}
        item["value_cpl"] = round(item["effective_cpl"] - bonus.get(r["fuel"], 0.0), 1)
        prev = best.get(r["id"])
        if not prev or (item["value_cpl"], fuels.index(item["fuel"])) < (prev["value_cpl"], fuels.index(prev["fuel"])):
            best[r["id"]] = item
    items = list(best.values())
    if items:
        ref = statistics.median(i["price"] for i in items)
        for i in items:
            drive = 2 * i["km"] * cons / 100 * ref / 100   # there and back
            i["drive_cost"] = round(drive, 2)
            i["total_cost"] = round(i["fill_cost"] + drive, 2)
            i["true_cpl"] = round(100 * i["total_cost"] / litres, 1)
        # rank by what it's worth to you: a preferred fuel's allowance counts as a saving
        items.sort(key=lambda i: i["total_cost"] - litres * bonus.get(i["fuel"], 0.0) / 100)
        cheapest_pump = min(items, key=lambda i: i["price"])
        closest = min(items, key=lambda i: i["km"])
        for i in items:
            i["saving_vs_closest"] = round(closest["total_cost"] - i["total_cost"], 2)
    return {"lat": lat, "lon": lon, "radius_km": radius_km, "litres": litres, "fuels": fuels,
            "consumption": round(cons, 1), "stations": items[:limit],
            "best": items[0] if items else None,
            "cheapest_pump": cheapest_pump if items else None, "closest": closest if items else None}


@app.get("/api/route-check-from")
async def route_check_from(request: Request, lat: float, lon: float, to_id: int, range_km: float,
                           vehicle_id: Optional[int] = None, litres: Optional[float] = None, tz: Optional[str] = None):
    """Trip check starting from a GPS position to a saved location (road route fetched on the fly)."""
    from .routecheck import route_check
    dest = S.db.q1("SELECT * FROM locations WHERE id=?", (to_id,))
    if not dest:
        raise HTTPException(404, "location not found")
    route = await osrm_route([(lat, lon), (dest["lat"], dest["lon"])])
    fuels, cons, tank = await vehicle_basics(vehicle_id)
    st = S.db.settings()
    out = route_check(S.db, route["path"], route["distance_km"], fuels, range_km, litres or max(20.0, tank * 0.8),
                      S.db.q("SELECT * FROM discounts WHERE active=1"), detour_km=1.5,
                      road_factor=float(st.get("road_factor") or 1.25),
                      max_age_days=float(st.get("max_price_age_days") or 4),
                      today=datetime.now(zone_for(request, tz)).date(),
                      prefer=fuel_tolerance(vsettings(vehicle_id) if vehicle_id else {}))
    out["from"], out["to"], out["path"] = "your location", dest["name"], route["path"]
    out["duration_min"] = route["duration_min"]
    return out


# ---------------------------------------------------------------- live vehicle data (OBD2)
TELEMETRY_COLS = ["enabled", "mode", "fuel_entity", "fuel_unit", "odometer_entity", "location_entity",
                  "torque_fuel_key", "torque_odometer_key", "sensor_capacity_litres", "auto_level", "publish_to_ha"]


def tconfig(vid: int) -> dict | None:
    return S.db.q1("SELECT * FROM telemetry_config WHERE vehicle_id=?", (vid,))


def capacity_for(vid: int, cfg: dict | None = None) -> float:
    cfg = cfg if cfg is not None else (tconfig(vid) or {})
    return float(cfg.get("sensor_capacity_litres") or vsettings(vid).get("tank_litres") or 60)


async def lubelogger_odometer(vid: int) -> float | None:
    """Latest odometer LubeLogger knows (cached 30 min; separate from the plan cache)."""
    hit = S.tstate.setdefault(("odo",), {}).get(vid)
    if hit and time.time() - hit[0] < 1800:
        return hit[1]
    try:
        v = next((v for v in await S.ll.vehicles() if int(v["id"]) == vid), None)
        odo = (await vprofile(v)).odometer if v else None
    except Exception:
        odo = None
    S.tstate[("odo",)][vid] = (time.time(), odo)
    return odo


def nearest_station(lat: float, lon: float, fuels: list[str], at: datetime, radius_km: float = 0.35,
                    tol: float = 2.0) -> dict | None:
    from .geo import bbox_around, haversine_km
    rows = S.db.stations_in_bbox(bbox_around([(lat, lon)], radius_km), fuels, 3650, tol)
    best = None
    for r in rows:
        d = haversine_km(lat, lon, r["lat"], r["lon"])
        if d > radius_km:
            continue
        rank = d
        if best is None or rank < best[0]:
            best = (rank, r)
    if not best:
        return None
    r = dict(best[1])
    h = S.db.q1("SELECT price FROM price_history WHERE station_id=? AND fuel=? AND ts <= ? ORDER BY ts DESC LIMIT 1",
                (r["id"], r["fuel"], iso(at)))
    if h:
        r["price"] = h["price"]
    return r


async def ingest_sample(vid: int, smp: dict, source: str, at: datetime | None = None, feed: bool = True) -> dict:
    """Store one reading, keep the planner's fuel level current (unless feed=False: an old reading uploaded
    late must not overwrite a newer level), and spot fill-ups."""
    now = at or utcnow()
    cfg = tconfig(vid) or {"auto_level": 1}
    st = S.tstate.setdefault(vid, {})
    st["live"] = {**smp, "ts": iso(now), "source": source}
    last = st.get("last_store")
    if last and (now - last).total_seconds() < SAMPLE_EVERY_S:
        return {"stored": False}
    st["last_store"] = now
    S.db.x("INSERT INTO telemetry(vehicle_id, ts, source, fuel_litres, fuel_pct, odometer, lat, lon, speed) "
           "VALUES (?,?,?,?,?,?,?,?,?)",
           (vid, iso(now), source, smp.get("fuel_litres"), smp.get("fuel_pct"), smp.get("odometer"),
            smp.get("lat"), smp.get("lon"), smp.get("speed")))
    samples = S.db.q("SELECT * FROM telemetry WHERE vehicle_id=? AND ts >= ? ORDER BY ts",
                     (vid, iso(now - timedelta(minutes=120))))
    level = settled_level(samples, now)
    out: dict = {"stored": True, "settled_litres": level}
    if level is None:
        return out
    cap = capacity_for(vid, cfg)
    # ---- fill-up: settled level now vs the lowest settled level in the previous 90 minutes
    older = [s for s in samples if s.get("fuel_litres") is not None and parse_ts(s["ts"]) < now - timedelta(minutes=8)]
    base = None
    if len(older) >= 3:
        vals = [s["fuel_litres"] for s in older]
        base = min(statistics.median(vals[i:i + 3]) for i in range(len(vals) - 2))
    added = detect_fill(base, level, cap)
    if added:
        recent = S.db.q1("SELECT * FROM detected_fills WHERE vehicle_id=? AND ts >= ? ORDER BY ts DESC LIMIT 1",
                         (vid, iso(now - timedelta(minutes=45))))
        if recent and recent["status"] == "pending":
            if level > (recent["litres_after"] or 0) + 1:   # still filling: grow the same record
                litres = round(level - recent["litres_before"], 1)
                cost = round(litres * recent["price"] / 100, 2) if recent["price"] else None
                S.db.x("UPDATE detected_fills SET litres_after=?, litres=?, cost=?, full=? WHERE id=?",
                       (round(level, 1), litres, cost, int(level >= 0.95 * cap), recent["id"]))
        elif not recent:
            await record_fill(vid, cfg, base, level, smp, now, cap)
            out["fill_detected"] = round(level - base, 1)
    # ---- feed the planner (every 5 min, or sooner on a big change)
    if cfg.get("auto_level", 1) and feed:
        prev = st.get("fed")
        if not prev or (now - prev[0]).total_seconds() > 300 or abs(prev[1] - level) > 3:
            odo = smp.get("odometer")
            ll_odo = await lubelogger_odometer(vid)
            odo = max([o for o in (odo, ll_odo) if o is not None], default=None)
            if odo is not None:
                S.db.x("""INSERT INTO vehicle_settings(vehicle_id, level_litres, level_odometer, level_at, level_source)
                          VALUES (?,?,?,?, 'obd') ON CONFLICT(vehicle_id) DO UPDATE SET
                          level_litres=excluded.level_litres, level_odometer=excluded.level_odometer,
                          level_at=excluded.level_at, level_source='obd'""",
                       (vid, round(level, 1), odo, iso(now)))
                st["fed"] = (now, level)
                S.cache.clear()
    return out


async def record_fill(vid: int, cfg: dict, before: float, after: float, smp: dict, now: datetime, cap: float) -> None:
    lat, lon = smp.get("lat"), smp.get("lon")
    if (lat is None or lon is None) and cfg.get("location_entity") and S.ha.configured:
        try:
            lat, lon = ha_location(await S.ha.state(cfg["location_entity"]))
        except Exception:
            pass
    vs = vsettings(vid)
    fuels = [f.strip().upper() for f in (vs.get("fuels") or "DL,U91").split(",") if f.strip()]
    stn = nearest_station(lat, lon, fuels, now, tol=fuel_tolerance(vs)) if lat is not None and lon is not None else None
    litres = round(after - before, 1)
    cost = None
    if stn:
        zone = ZoneInfo(S.cfg.timezone)
        elig = [d for d in (Discount.from_row(r) for r in S.db.q("SELECT * FROM discounts WHERE active=1"))
                if d.eligible(stn, stn["fuel"], now.astimezone(zone).date())]
        cost = round(best_fill_cost(stn["price"], litres, elig)[0], 2)
    odo = smp.get("odometer")
    S.db.x("""INSERT INTO detected_fills(vehicle_id, ts, litres_before, litres_after, litres, odometer, lat, lon,
              station_id, station, fuel, price, cost, full) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
           (vid, iso(now), round(before, 1), round(after, 1), litres, odo, lat, lon,
            stn and stn["id"], stn and stn["name"], stn and stn["fuel"], stn and stn["price"], cost,
            int(after >= 0.95 * cap)))
    log.info("vehicle %s: fill-up of ~%.1f L detected%s", vid, litres, f" at {stn['name']}" if stn else "")


async def publish_to_ha(vid: int, smp: dict) -> None:
    """Torque mode: mirror the readings into Home Assistant as sensors + a device tracker."""
    st = S.tstate.setdefault(vid, {})
    now = time.time()
    if not S.ha.configured or now - st.get("published", 0) < 30:
        return
    st["published"] = now
    name = st.get("name") or f"Vehicle {vid}"
    base = f"sensor.fuelwise_vehicle_{vid}"
    items = [("fuel_level", smp.get("fuel_pct"), "%", None, "Fuel level"),
             ("fuel_litres", smp.get("fuel_litres"), "L", "volume_storage", "Fuel"),
             ("odometer", smp.get("odometer"), "km", "distance", "Odometer"),
             ("speed", smp.get("speed"), "km/h", "speed", "Speed")]
    ex = smp.get("extra") or {}
    items += [("coolant", ex.get("coolant_c"), "°C", "temperature", "Coolant"),
              ("rpm", ex.get("rpm"), "rpm", None, "Engine RPM"),
              ("obd_voltage", ex.get("voltage"), "V", "voltage", "OBD voltage")]
    try:
        for key, val, unit, dc, label in items:
            if val is None:
                continue
            attrs = {"unit_of_measurement": unit, "friendly_name": f"{name} {label}", "state_class": "measurement",
                     "source": "Fuelwise (Torque Pro)"}
            if dc:
                attrs["device_class"] = dc
            if key == "odometer":
                attrs["state_class"] = "total_increasing"
            await S.ha.set_state(f"{base}_{key}", round(val, 1), attrs)
        if smp.get("lat") is not None and smp.get("lon") is not None:
            await S.ha.gps_see(f"fuelwise_vehicle_{vid}", smp["lat"], smp["lon"], name)
        st.pop("ha_error", None)
    except Exception as e:
        st["ha_error"] = f"{type(e).__name__}: {e}"
        log.warning("publishing to Home Assistant failed: %s", e)


async def ha_poll_loop():
    """Read configured HA entities (WiCAN etc.) for vehicles in 'ha' mode."""
    while True:
        await asyncio.sleep(60)
        if not S.ha.configured:
            continue
        for cfg in S.db.q("SELECT * FROM telemetry_config WHERE enabled=1 AND mode='ha' AND fuel_entity IS NOT NULL"):
            vid = cfg["vehicle_id"]
            st = S.tstate.setdefault(vid, {})
            try:
                fs = await S.ha.state(cfg["fuel_entity"])
                if not fs:
                    st["ha_error"] = f"{cfg['fuel_entity']} not found in Home Assistant"
                    continue
                if fs.get("last_updated") == st.get("ha_seen"):
                    continue          # no new reading (car off / out of range)
                st["ha_seen"] = fs.get("last_updated")
                litres, pct = ha_fuel(fs, capacity_for(vid, cfg), cfg.get("fuel_unit"))
                odo = ha_odometer(await S.ha.state(cfg["odometer_entity"])) if cfg.get("odometer_entity") else None
                lat, lon = ha_location(await S.ha.state(cfg["location_entity"])) if cfg.get("location_entity") else (None, None)
                at = parse_ts(fs["last_updated"]) if fs.get("last_updated") else None
                await ingest_sample(vid, {"fuel_litres": litres, "fuel_pct": pct, "odometer": odo, "lat": lat, "lon": lon},
                                    "ha", at)
                st.pop("ha_error", None)
            except Exception as e:
                st["ha_error"] = f"{type(e).__name__}: {e}"
                log.warning("HA poll for vehicle %s failed: %s", vid, e)


async def torque_upload(request: Request):
    params = dict(request.query_params)
    if request.method == "POST":
        try:
            params.update({k: str(v) for k, v in (await request.form()).items()})
        except Exception:
            pass
    if S.cfg.torque_key and params.get("key") != S.cfg.torque_key:
        return Response("bad key", status_code=403, media_type="text/plain")
    vid = params.get("vehicle")
    if vid is None:
        row = S.db.q1("SELECT vehicle_id FROM telemetry_config WHERE mode='torque' AND enabled=1 ORDER BY vehicle_id")
        vid = row["vehicle_id"] if row else None
    if vid is None or not str(vid).isdigit():
        return Response("set ?vehicle=<id> in the Torque upload URL", status_code=400, media_type="text/plain")
    vid = int(vid)
    up = parse_torque(params)
    now = utcnow()
    if up.names:
        for k, n in up.names.items():
            S.db.x("""INSERT INTO torque_keys(key, name, short, unit) VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET
                      name=COALESCE(excluded.name, name), short=COALESCE(excluded.short, short),
                      unit=COALESCE(excluded.unit, unit)""",
                   (k, n.get("name"), n.get("short"), n.get("unit") or n.get("default_unit")))
    if up.kind == "data":
        st = S.tstate.setdefault(vid, {})
        if time.time() - st.get("keys_saved", 0) > SAMPLE_EVERY_S:
            st["keys_saved"] = time.time()
            for k, v in up.values.items():
                S.db.x("""INSERT INTO torque_keys(key, value, ts) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET
                          value=excluded.value, ts=excluded.ts""", (k, v, iso(now)))
        cfg = tconfig(vid) or {}
        if cfg.get("enabled", 1):
            smp = torque_sample(up, cfg, capacity_for(vid, cfg))
            await ingest_sample(vid, smp, "torque", now)
            if cfg.get("publish_to_ha", 1):
                await publish_to_ha(vid, smp)
    return Response("OK!", media_type="text/plain")


app.add_api_route("/api/torque", torque_upload, methods=["GET", "POST"], include_in_schema=False)


class TelemetryConfigIn(BaseModel):
    enabled: bool = True
    mode: str = "ha"
    fuel_entity: Optional[str] = None
    fuel_unit: Optional[str] = None
    odometer_entity: Optional[str] = None
    location_entity: Optional[str] = None
    torque_fuel_key: Optional[str] = None
    torque_odometer_key: Optional[str] = None
    sensor_capacity_litres: Optional[float] = None
    auto_level: bool = True
    publish_to_ha: bool = True


@app.put("/api/vehicles/{vid}/telemetry-config")
def put_telemetry_config(vid: int, body: TelemetryConfigIn):
    if body.mode not in ("ha", "torque"):
        raise HTTPException(400, "mode must be 'ha' or 'torque'")
    if body.fuel_unit not in (None, "", "%", "L"):
        raise HTTPException(400, "fuel_unit must be '%' or 'L'")
    vals = body.model_dump()
    for k in ("fuel_entity", "odometer_entity", "location_entity", "torque_fuel_key", "torque_odometer_key", "fuel_unit"):
        vals[k] = (vals[k] or "").strip() or None
    cols = ", ".join(TELEMETRY_COLS)
    S.db.x(f"""INSERT INTO telemetry_config(vehicle_id, {cols}) VALUES (?, {', '.join('?' * len(TELEMETRY_COLS))})
               ON CONFLICT(vehicle_id) DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in TELEMETRY_COLS)}""",
           [vid] + [vals[c] for c in TELEMETRY_COLS])
    S.tstate.setdefault(vid, {}).pop("ha_seen", None)
    return tconfig(vid)


class TelemetryIn(BaseModel):
    fuel_pct: Optional[float] = None
    fuel_litres: Optional[float] = None
    odometer: Optional[float] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    speed: Optional[float] = None


@app.post("/api/vehicles/{vid}/telemetry")
async def post_telemetry(vid: int, body: TelemetryIn):
    """Generic ingest (e.g. a Home Assistant automation or script)."""
    cap = capacity_for(vid)
    smp = body.model_dump()
    if smp["fuel_litres"] is None and smp["fuel_pct"] is not None:
        smp["fuel_litres"] = cap * smp["fuel_pct"] / 100
    elif smp["fuel_pct"] is None and smp["fuel_litres"] is not None:
        smp["fuel_pct"] = 100 * smp["fuel_litres"] / cap
    return await ingest_sample(vid, smp, "api")


@app.get("/api/vehicles/{vid}/telemetry")
async def get_telemetry(vid: int, hours: int = 24):
    now = utcnow()
    samples = S.db.q("SELECT * FROM telemetry WHERE vehicle_id=? AND ts >= ? ORDER BY ts",
                     (vid, iso(now - timedelta(hours=max(1, min(hours, 24 * 60))))))
    last = S.db.q1("SELECT * FROM telemetry WHERE vehicle_id=? ORDER BY ts DESC LIMIT 1", (vid,))
    month = S.db.q("SELECT * FROM telemetry WHERE vehicle_id=? AND ts >= ? ORDER BY ts", (vid, iso(now - timedelta(days=30))))
    fills = S.db.q("SELECT * FROM detected_fills WHERE vehicle_id=? AND ts >= ?", (vid, iso(now - timedelta(days=30))))
    tow = S.db.q("SELECT start_at, end_at FROM towing_periods WHERE vehicle_id=?", (vid,))

    def towing_at(ts: str) -> bool:
        return any(r["start_at"] <= ts and (r["end_at"] is None or ts <= r["end_at"]) for r in tow)
    st = S.tstate.get(vid, {})
    return {
        "config": tconfig(vid), "ha_configured": S.ha.configured, "ha_url": S.ha.url,
        "torque_key_required": bool(S.cfg.torque_key),
        "live": st.get("live"), "last": last, "error": st.get("ha_error"),
        "settled_litres": settled_level(samples, now, 30), "capacity_litres": capacity_for(vid),
        "samples": samples[-500:],
        "consumption": {"all": measured_consumption(month, fills),
                        "normal": measured_consumption([s for s in month if not towing_at(s["ts"])], fills),
                        "towing": measured_consumption([s for s in month if towing_at(s["ts"])], fills)},
        "torque_keys": S.db.q("SELECT * FROM torque_keys ORDER BY COALESCE(name, key)"),
        "fills": S.db.q("SELECT * FROM detected_fills WHERE vehicle_id=? ORDER BY ts DESC LIMIT 20", (vid,)),
        "upload_path": f"/api/torque?vehicle={vid}" + ("&key=YOUR_KEY" if S.cfg.torque_key else ""),
    }


@app.get("/api/ha/entities")
async def ha_entities(q: str = ""):
    if not S.ha.configured:
        raise HTTPException(409, "Home Assistant is not configured ([homeassistant] url/token)")
    try:
        sts = await S.ha.states()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Home Assistant: {e}")
    ql = q.lower()
    out = [{"entity_id": s["entity_id"], "name": s.get("attributes", {}).get("friendly_name"),
            "state": s.get("state"), "unit": s.get("attributes", {}).get("unit_of_measurement")}
           for s in sts if s["entity_id"].split(".")[0] in ("sensor", "device_tracker", "person")
           and (not ql or ql in s["entity_id"].lower() or ql in str(s.get("attributes", {}).get("friendly_name", "")).lower())]
    return sorted(out, key=lambda e: e["entity_id"])


@app.get("/api/fills")
def list_fills(status: str = "pending"):
    return S.db.q("SELECT * FROM detected_fills WHERE status=? ORDER BY ts DESC", (status,))


class FillLogIn(BaseModel):
    litres: Optional[float] = None
    cost: Optional[float] = None
    odometer: Optional[float] = None
    full: Optional[bool] = None
    notes: Optional[str] = None


@app.post("/api/fills/{fid}/log")
async def log_fill(fid: int, body: FillLogIn):
    """Write a detected fill-up to LubeLogger as a fuel record."""
    f = S.db.q1("SELECT * FROM detected_fills WHERE id=?", (fid,))
    if not f:
        raise HTTPException(404, "fill not found")
    if f["status"] == "logged":
        raise HTTPException(409, "already logged")
    litres = body.litres if body.litres is not None else f["litres"]
    cost = body.cost if body.cost is not None else f["cost"]
    odo = body.odometer if body.odometer is not None else f["odometer"]
    if odo is None:
        raise HTTPException(400, "odometer needed: the OBD data didn't include one")
    if not litres or cost is None:
        raise HTTPException(400, "litres and cost needed")
    vs = vsettings(f["vehicle_id"])
    tags = ["fuelwise-obd"] + (["towing"] if vs.get("towing") else [])
    note = body.notes or (f"Detected by Fuelwise from OBD2" + (f" at {f['station']}" if f["station"] else "")
                          + (f", {f['price']} c/L" if f["price"] else ""))
    local = parse_ts(f["ts"]).astimezone(ZoneInfo(S.cfg.timezone)).date().isoformat()
    rec = {"date": local, "odometer": round(odo), "fuelConsumed": round(litres, 2), "cost": round(cost, 2),
           "isFillToFull": bool(f["full"] if body.full is None else body.full), "missedFuelUp": False,
           "notes": note, "tags": " ".join(tags)}
    try:
        res = await S.ll.add_gas_record(f["vehicle_id"], rec)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"LubeLogger rejected the record: {e}")
    S.db.x("UPDATE detected_fills SET status='logged', litres=?, cost=?, odometer=?, note=? WHERE id=?",
           (litres, cost, odo, str(res)[:200], fid))
    S.cache.clear()
    S.tstate.get(("odo",), {}).pop(f["vehicle_id"], None)
    return {"ok": True, "record": rec, "lubelogger": res}


@app.post("/api/fills/{fid}/dismiss")
def dismiss_fill(fid: int):
    S.db.x("UPDATE detected_fills SET status='dismissed' WHERE id=?", (fid,))
    return {"ok": True}


# ---------------------------------------------------------------- navigator
async def osrm_full(points: list[tuple[float, float]]) -> dict:
    """OSRM route with turn-by-turn steps. Returns the raw route plus a lightly simplified (lat, lon) path."""
    from .geo import simplify
    key = ("full",) + tuple((round(a, 4), round(b, 4)) for a, b in points)
    hit = _route_cache.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    coords = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in points)
    try:
        async with httpx.AsyncClient(timeout=30, headers={"User-Agent": user_agent()}) as c:
            r = await c.get(f"https://router.project-osrm.org/route/v1/driving/{coords}",
                            params={"overview": "full", "geometries": "geojson", "steps": "true",
                                    "annotations": "distance,duration"})
    except httpx.HTTPError as e:
        raise HTTPException(502, f"routing service unreachable: {e}")
    j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code != 200 or j.get("code") != "Ok":
        raise HTTPException(502, f"routing failed: {j.get('message') or r.status_code}")
    route = j["routes"][0]
    route["coords"] = route["geometry"]["coordinates"]          # full detail, [lon, lat], for the fuel model
    route["seg_dist"] = [d for leg in route["legs"] for d in leg.get("annotation", {}).get("distance", [])]
    route["seg_dur"] = [d for leg in route["legs"] for d in leg.get("annotation", {}).get("duration", [])]
    for leg in route["legs"]:
        leg.pop("annotation", None)
        for stp in leg.get("steps", []):
            stp.pop("intersections", None)
    route["path"] = simplify([(lat, lon) for lon, lat in route["geometry"]["coordinates"]], 0.004)
    del route["geometry"]
    _route_cache[key] = (time.time(), route)
    if len(_route_cache) > 200:
        for k in sorted(_route_cache, key=lambda k: _route_cache[k][0])[:50]:
            _route_cache.pop(k, None)
    return route


async def terrain_pieces(route: dict) -> tuple[list[dict], list[list]]:
    """~200 m pieces along a road path ({coords [lon, lat], seg_dist, seg_dur}) with terrain heights
    (terrain_url) and posted speed limits; also returns the limit runs."""
    pieces, bounds = energy.pieces_from_osrm(route["coords"], route["seg_dist"], route["seg_dur"])
    pts = [(route["coords"][i][1], route["coords"][i][0]) for i in bounds]
    try:
        km = sum(route["seg_dist"]) / 1000
        z = 12 if km < 250 else 11 if km < 800 else 10     # long trips: coarser tiles, far fewer downloads
        hs = await elevation.heights(pts, [S.cfg.terrain_url, S.cfg.fallback_terrain_url], z=z)
    except Exception as e:
        log.warning("elevation lookup failed: %s", e)
        hs = [None] * len(pts)
    hs = energy.smooth(hs)
    for j, p in enumerate(pieces):
        p["h0"], p["h1"] = hs[j], hs[j + 1]
    limits = await route_limits(route)
    if limits:
        import bisect as _bis
        ks = [r[0] for r in limits]
        for p in pieces:
            i = _bis.bisect_right(ks, p["km"] + p["d"] / 2000) - 1
            p["limit"] = limits[i][1] if i >= 0 else None
    return pieces, limits


async def route_fuel_curves(route: dict, rig_alone, rig_tow, calib: float, tow_scale: float = 1.0,
                            tow_drops: tuple[float, float] | None = None):
    """(curve for this vehicle as configured now, curve without the trailer, extra seconds) along an OSRM
    route. Heights come from terrain tiles (terrain_url), sampled every ~200 m and lightly smoothed.
    With `tow_drops` the towing curve uses the slower hill speeds, and extra seconds is a FuelCurve-like
    (km, seconds) pair describing how much later than OSRM's times the rig gets to each point."""
    from .navplan import build_steps
    pieces, limits = await terrain_pieces(route)
    mans = [(s["km"], s["type"]) for s in build_steps(route, [], "")]
    alone = energy.fuel_curve(pieces, rig_alone, calib, mans)
    no_delay = energy.FuelCurve(alone.km, [0.0] * len(alone.km))
    if rig_tow is None:
        return alone, alone, no_delay, energy.speed_profile(pieces), limits
    delay = no_delay
    tow_pieces = pieces
    if tow_drops and (tow_drops[0] > 0 or tow_drops[1] > 0):
        tow_pieces, extra_s = energy.towing_speeds(pieces, *tow_drops)
        delay = energy.FuelCurve(alone.km, extra_s)
    tow = energy.fuel_curve(tow_pieces, rig_tow, calib, mans)
    if abs(tow_scale - 1.0) > 1e-6:   # measured towing penalty differs from the physics: scale the extra
        tow.litres = [a + (t - a) * tow_scale for a, t in zip(alone.litres, tow.litres)]
        tow.climb_litres = round(alone.climb_litres + (tow.climb_litres - alone.climb_litres) * tow_scale, 2)
    return tow, alone, delay, energy.speed_profile(pieces, tow_pieces), limits


async def route_limits(route: dict) -> list[list]:
    """Posted speed limit runs [[km, km/h|None, conditional|None], ...] along an OSRM route (empty if
    the speed-limit tiles isn't there yet)."""
    if not getattr(S, "maxspeed", None) or not S.maxspeed.configured:
        return []
    pts, km = [], 0.0
    co = route["coords"]
    for i, d in enumerate([0.0] + list(route["seg_dist"])):
        km += d / 1000
        if i < len(co):
            pts.append((km, co[i][1], co[i][0]))
    try:
        return await asyncio.wait_for(S.maxspeed.along(pts, datetime.now(ZoneInfo(S.cfg.timezone))), 40)
    except (asyncio.TimeoutError, httpx.HTTPError) as e:
        log.warning("speed limits along route unavailable: %s", e)
        return []


@app.get("/api/speed-limit")
async def speed_limit(lat: float, lon: float, heading: Optional[float] = None, request: Request = None,
                      tz: Optional[str] = None):
    """Posted limit at a point (nearest mapped road within 25 m, matching the heading)."""
    if not S.maxspeed.configured:
        return {"limit": None, "matched": False}
    return await S.maxspeed.lookup(lat, lon, heading, datetime.now(zone_for(request, tz))) or {"limit": None, "matched": False}


class DrivePoint(BaseModel):
    t: str
    lat: float
    lon: float
    spd: Optional[float] = None        # km/h from GPS
    alt: Optional[float] = None
    alt_acc: Optional[float] = None
    acc: Optional[float] = None
    km: Optional[float] = None         # along the planned route
    road: Optional[float] = None       # plan's road speed there, km/h
    model: Optional[float] = None      # plan's predicted speed there
    up: Optional[float] = None         # uphill %, ~1 km
    hilly: Optional[float] = None      # mean |grade| %, ~2 km
    limit: Optional[float] = None      # posted limit there (km/h), if known


class DriveLogIn(BaseModel):
    session: str
    vehicle_id: Optional[int] = None
    towing: bool = False
    trailer_id: Optional[int] = None
    points: list[DrivePoint]


@app.post("/api/drive-log")
def drive_log(body: DriveLogIn):
    """GPS fixes from the navigator while driving a planned route (batched, about every 30 s)."""
    if len(body.points) > 1200 or not re.fullmatch(r"[\w-]{4,64}", body.session):
        raise HTTPException(400, "bad batch")
    rows = []
    for p in body.points:
        try:
            ts = parse_ts(p.t)
        except ValueError:
            continue
        if not (-90 <= p.lat <= 90 and -180 <= p.lon <= 180) or (p.spd is not None and not 0 <= p.spd <= 250):
            continue
        rows.append((f"nav:{body.session}", body.session, body.vehicle_id, int(body.towing),
                     body.trailer_id if body.towing else None, iso(ts),
                     p.lat, p.lon, p.spd, p.alt, p.alt_acc, p.acc, p.km, p.road, p.model, p.up, p.hilly, p.limit))
    with S.db.lock:
        S.db.conn.executemany("""INSERT OR IGNORE INTO drive_points(source, session, vehicle_id, towing, trailer_id, t, lat, lon,
                                 speed_kmh, alt_m, alt_acc_m, acc_m, route_km, road_kmh, model_kmh, up_pct, hilly_pct, limit_kmh)
                                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
        S.db.conn.commit()
    return {"stored": len(rows)}


@app.get("/api/drive-log/summary")
def drive_log_summary(trailer_id: Optional[int] = None):
    """What the logged drives say about speed on flat / hilly / steep road, towing this trailer and not towing."""
    return {"towing": drivelog.learn(S.db, trailer_id) if trailer_id else drivelog.learn(S.db, None),
            "not_towing": drivelog.learn(S.db, None, towing=False)}


class NavIn(BaseModel):
    origin: list[float]
    dest: list[float]
    dest_name: Optional[str] = None
    vehicle_id: Optional[int] = None
    level_litres: Optional[float] = None
    arrive_min_pct: Optional[float] = None
    towing: Optional[bool] = None
    trailer_id: Optional[int] = None     # override the current trailer; 0 = no trailer
    detour_km: float = 2.0


@app.post("/api/nav/plan")
async def nav_plan(request: Request, body: NavIn, tz: Optional[str] = None):
    """Road route from origin to dest with the cheapest set of fuel stops for this vehicle, plus
    turn-by-turn steps through those stops and the predicted fuel level along the way."""
    import statistics
    from .geo import bbox_around, polyline_length_km
    from .navplan import build_steps, find_candidates, fuel_profile, plan_stops, point_at_km
    for pt in (body.origin, body.dest):
        if len(pt) != 2 or not (-90 <= pt[0] <= 90 and -180 <= pt[1] <= 180):
            raise HTTPException(400, "origin and dest must be [lat, lon]")
    zone = zone_for(request, tz)
    if body.vehicle_id is None:
        vs_ = await S.ll.vehicles()
        if not vs_:
            raise HTTPException(404, "no vehicles in LubeLogger")
        body.vehicle_id = int(vs_[0]["id"])
    vid = body.vehicle_id
    warnings: list[str] = []
    rec = await recommendation_for(vid, zone)
    if not rec.get("ok"):
        raise HTTPException(409, rec.get("error") or "vehicle not ready for planning")
    veh = rec["vehicle"]
    tank, reserve = float(veh["tank_litres"]), float(veh["reserve_litres"])
    vset = vsettings(vid)
    towing = veh.get("towing") if body.towing is None else body.towing
    if body.trailer_id is not None:
        towing = body.trailer_id > 0
    trailer = None
    if towing:
        trailer = (S.db.q1("SELECT * FROM trailers WHERE id=?", (body.trailer_id,)) if body.trailer_id
                   else current_trailer(vset))
    kind = fuel_kind(veh["fuels"])
    base_cons = float(veh["consumption_l_100km"])
    rig_alone = energy.Rig.build(vset, None, kind)
    calib = base_cons / energy.reference_l_100km(rig_alone)
    rig_tow, tow_scale = None, 1.0
    flat_tow_factor = float(veh.get("towing_factor") or 1.2) if towing else 1.0
    if towing and trailer:
        rig_tow = energy.Rig.build(vset, trailer, kind)
        phys = energy.reference_l_100km(rig_tow) / energy.reference_l_100km(rig_alone)
        flat_tow_factor = phys
        learned, km_meas = veh.get("towing_learned_factor"), float(veh.get("towing_measured_km") or 0)
        # fill-ups measured while towing (with this trailer as the current one) correct the physics
        if learned and 0.9 <= learned <= 2.5 and phys > 1.01 and trailer["id"] == vset.get("trailer_id"):
            w = min(1.0, km_meas / 1000)
            tow_scale = ((w * learned + (1 - w) * phys) - 1) / (phys - 1)
            flat_tow_factor = w * learned + (1 - w) * phys
    elif towing:   # towing but no trailer profile: no physics for the trailer, use the flat factor
        calib *= flat_tow_factor
        rig_tow = rig_alone                # still slows down on hills (heavy-trailer defaults)
    tow_drops = energy.towing_drops(trailer) if towing else None
    cons = base_cons * flat_tow_factor
    start = float(body.level_litres) if body.level_litres is not None else float(veh["level_litres"])
    start = max(0.0, min(tank, start))
    arrive_min = tank * body.arrive_min_pct / 100 if body.arrive_min_pct is not None else reserve
    st = S.db.settings()
    today = datetime.now(zone).date()
    origin, dest = (body.origin[0], body.origin[1]), (body.dest[0], body.dest[1])

    first = await osrm_full([origin, dest])
    path = first["path"]
    road_km = first["distance"] / 1000
    geo_km = polyline_length_km(path) or road_km
    scale = road_km / geo_km if geo_km else 1.0
    discounts = [Discount.from_row(d) for d in S.db.q("SELECT * FROM discounts WHERE active=1")]
    rows = S.db.stations_in_bbox(bbox_around(path, body.detour_km), veh["fuels"],
                                 float(st.get("max_price_age_days") or 4), veh.get("fuel_bonus") or {})
    cands = find_candidates(rows, path, scale, veh["fuels"], body.detour_km, discounts, today, max(20.0, tank * 0.5),
                            veh.get("fuel_bonus"))
    ref_price = statistics.median([c.price for c in cands]) if cands else 200.0
    curve0, _, _, _, _ = await route_fuel_curves(first, rig_alone, rig_tow, calib, tow_scale, tow_drops)
    if curve0.km and curve0.km[-1] > 0:
        cons = 100 * curve0.litres[-1] / curve0.km[-1]      # this route's average, for detours
    res = await asyncio.get_running_loop().run_in_executor(
        None, lambda: plan_stops(road_km, cands, start, tank, reserve, cons, arrive_min, ref_price,
                                 burn=curve0.used))
    if not res["feasible"]:
        warnings.append("No plan keeps fuel above zero on this route with known stations. "
                        "Stations may be missing prices (QLD needs its API token) or be too far off the route.")
    stops = res["stops"]
    route = first
    if stops:
        route = await osrm_full([origin] + [(s["candidate"].lat, s["candidate"].lon) for s in stops] + [dest])
    legs_km, acc = [], 0.0
    for leg in route.get("legs", []):
        acc += leg["distance"] / 1000
        legs_km.append(acc)
    total_km = route["distance"] / 1000
    stop_names = [f"{s['candidate'].name}" for s in stops]
    try:
        straight_deg = min(45.0, max(0.0, float(st.get("roundabout_straight_deg") or 10)))
    except ValueError:
        straight_deg = 10.0
    steps = build_steps(route, stop_names, body.dest_name or "your destination", straight_deg)
    dwell_min = 6
    now = datetime.now(zone)
    out_stops, t_acc = [], 0.0
    leg_dur = [leg["duration"] for leg in route.get("legs", [])]
    for i, s in enumerate(stops):
        c = s["candidate"]
        t_acc += leg_dur[i] if i < len(leg_dur) else 0
        km_here = legs_km[i] if i < len(legs_km) else c.km
        out_stops.append({"station_id": c.station_id, "station": c.name, "brand": c.brand, "address": c.address,
                          "lat": c.lat, "lon": c.lon, "fuel": c.fuel, "price": c.price, "km": round(km_here, 1),
                          "off_route_km": round(c.off_km, 1), "buy_litres": s["buy_litres"], "cost": s["cost"],
                          "effective_cpl": s["effective_cpl"], "discounts": s["discounts_used"],
                          "arrive_litres": s["arrive_litres"], "updated": c.updated,
                          "eta": (now + timedelta(seconds=t_acc + i * dwell_min * 60)).isoformat(timespec="minutes")})
    # the final route (via the chosen stations); terrain tiles are cached from the first pass
    curve, curve_alone, delay, speed_prof, limits = await route_fuel_curves(route, rig_alone, rig_tow, calib, tow_scale, tow_drops)
    for o in out_stops:   # slower up the hills with the trailer: later at each stop
        o["eta"] = (datetime.fromisoformat(o["eta"]) + timedelta(seconds=delay.at(o["km"]))).isoformat(timespec="minutes")
    tow_delay_s = delay.litres[-1] if delay.litres else 0.0
    route_l = curve.litres[-1] if curve.litres else total_km * cons / 100
    cons = 100 * route_l / total_km if total_km else cons
    prof = fuel_profile([{"km": o["km"], "buy_litres": o["buy_litres"]} for o in out_stops], total_km, start, cons,
                        reserve, tank, curve=curve)
    flat_l = total_km * base_cons * flat_tow_factor / 100
    energy_out = {
        "route_litres": round(route_l, 1), "avg_l_100km": round(cons, 1),
        "flat_rate_litres": round(flat_l, 1), "flat_rate_l_100km": round(base_cons * flat_tow_factor, 1),
        "climb_m": curve.climb_m, "descent_m": curve.descent_m, "climb_litres": curve.climb_litres,
        "elevation": curve.elevation_ok,
        "trailer": ({"id": trailer["id"], "name": trailer["name"], "mass_kg": trailer["mass_kg"],
                     "extra_litres": round(route_l - curve_alone.litres[-1], 1)} if trailer and curve_alone else None),
        "vehicle_mass_kg": rig_alone.mass_kg, "calibrated_to_l_100km": base_cons,
        "learned_towing_scale": round(tow_scale, 2) if tow_scale != 1.0 else None,
        "towing_hill_min": round(tow_delay_s / 60) if tow_drops else None,
        "towing_drops_kmh": list(tow_drops) if tow_drops else None,
    }
    markers = {}
    for k in ("reserve_at_km", "empty_at_km"):
        if prof[k] is not None and not stops:
            pt = point_at_km(route["path"], prof[k] / (total_km / (polyline_length_km(route["path"]) or total_km)))
            if pt:
                markers[k.replace("_at_km", "")] = {"km": prof[k], "lat": pt[0], "lon": pt[1]}
    duration_s = route["duration"] + len(stops) * dwell_min * 60 + tow_delay_s
    if prof["arrival_litres"] < reserve:
        warnings.append(f"Arriving with {prof['arrival_litres']:.0f} L, below your {reserve:.0f} L reserve.")
    return {
        "ok": True, "vehicle": {"id": vid, "name": veh["name"], "fuels": veh["fuels"], "tank_litres": tank,
                                "reserve_litres": reserve, "consumption_l_100km": round(cons, 2),
                                "towing": bool(towing), "level_litres": round(start, 1),
                                "trailer_id": trailer["id"] if trailer else None,
                                "trailers": [{"id": t["id"], "name": t["name"]} for t in
                                             S.db.q("SELECT id, name FROM trailers WHERE active=1 ORDER BY name")],
                                "level_basis": "your reading" if body.level_litres is not None else veh.get("level_basis"),
                                "range_km": round(max(0.0, start - reserve) / cons * 100)},
        "distance_km": round(total_km, 1), "duration_min": round(duration_s / 60),
        "eta": (now + timedelta(seconds=duration_s)).isoformat(timespec="minutes"),
        "path": [[round(a, 6), round(b, 6)] for a, b in route["path"]],
        "steps": steps, "stops": out_stops, "fuel": prof, "markers": markers,
        "fuel_curve": curve.compact(0.5), "energy": energy_out, "speed_profile": speed_prof, "limits": limits,
        "fuel_cost": round(sum(o["cost"] for o in out_stops), 2), "ref_price": round(ref_price, 1),
        "candidates": len(cands), "dest_name": body.dest_name, "warnings": warnings,
    }


# ---------------------------------------------------------------- planned drives
def car_position(vid: int | None) -> tuple[tuple[float, float] | None, str | None]:
    """Where the car is now: the latest logged GPS point (app, HA phone tracker, navigator) from the
    last 36 hours, named after a saved place within 2 km. None when nothing recent (= home)."""
    since = iso(utcnow() - timedelta(hours=36))
    r = S.db.q1("""SELECT lat, lon FROM drive_points WHERE t >= ? AND lat IS NOT NULL
                   AND (vehicle_id = ? OR vehicle_id IS NULL) ORDER BY t DESC LIMIT 1""", (since, vid))
    if not r:
        return None, None
    from .geo import haversine_km
    pos = (r["lat"], r["lon"])
    best = min(S.db.q("SELECT name, lat, lon FROM locations"), default=None,
               key=lambda l: haversine_km(*pos, l["lat"], l["lon"]))
    if best and haversine_km(*pos, best["lat"], best["lon"]) <= 2:
        return pos, best["name"]
    home = S.db.home()
    if home and haversine_km(*pos, *home) <= 2:
        return pos, "home"
    return pos, "where the car is now"


class PlannedDriveIn(BaseModel):
    vehicle_id: Optional[int] = None
    date: str
    depart: Optional[str] = None
    from_name: Optional[str] = None
    from_lat: Optional[float] = None     # blank = where the car will be (end of the previous drive, else now)
    from_lon: Optional[float] = None
    to_name: str
    to_lat: float
    to_lon: float
    round_trip: bool = False
    return_date: Optional[str] = None
    return_depart: Optional[str] = None
    towing: Optional[bool] = None
    detour_km: float = 3.0
    notes: Optional[str] = None


async def _leg_route(vid: int | None, a: tuple[float, float], b: tuple[float, float]) -> dict:
    """Road route A→B, simplified for storage, plus how this road's fuel use compares with flat driving
    (hills and speeds from the terrain and speed-limit models; 1.0 when they're unavailable)."""
    from .geo import simplify
    route = await osrm_full([a, b])
    km = route["distance"] / 1000
    factor = 1.0
    try:
        vset = vsettings(vid) if vid else {}
        fuels = [f.strip().upper() for f in (vset.get("fuels") or "DL").split(",") if f.strip()]
        rig = energy.Rig.build(vset, None, fuel_kind(fuels))
        curve, *_ = await route_fuel_curves(route, rig, None, 1.0)
        if curve.km and curve.km[-1] > 0:
            factor = min(1.6, max(0.7, (100 * curve.litres[-1] / curve.km[-1]) / energy.reference_l_100km(rig)))
    except Exception as e:      # terrain tiles down etc.: plain distance x consumption
        log.warning("planned drive fuel model unavailable: %s", e)
    path = [[round(p[0], 5), round(p[1], 5)] for p in simplify(route["path"], 0.15)]
    return {"path": path, "km": round(km, 1), "min": round(route["duration"] / 60), "factor": round(factor, 3)}


async def _planned_vals(body: PlannedDriveIn, drive_id: int | None = None) -> list:
    for d in (body.date, body.return_date):
        if d:
            try:
                date_cls.fromisoformat(d)
            except ValueError:
                raise HTTPException(400, f"bad date {d!r} (use YYYY-MM-DD)")
    if body.round_trip and body.return_date and body.return_date < body.date:
        raise HTTPException(400, "the return can't be before the drive out")
    if body.from_lat is None or body.from_lon is None:     # start where the car will be by then
        prev = S.db.q1("""SELECT * FROM planned_drives WHERE (vehicle_id IS NULL OR vehicle_id = ?) AND id != ?
                          AND date <= ? ORDER BY date DESC, COALESCE(depart, '08:00') DESC LIMIT 1""",
                       (body.vehicle_id, drive_id or -1, body.date))
        if prev and (prev["return_date"] or prev["date"]) >= date_cls.today().isoformat():
            end = "from" if prev["round_trip"] else "to"      # a return trip ends back where it started
            body.from_lat, body.from_lon, body.from_name = prev[end + "_lat"], prev[end + "_lon"], prev[end + "_name"]
        else:
            pos, name = car_position(body.vehicle_id)
            if not pos:
                pos, name = S.db.home(), "home"
            if not pos:
                raise HTTPException(400, "give a start point (no home location or recent GPS position)")
            body.from_lat, body.from_lon = pos
            body.from_name = body.from_name or name
    a, b = (body.from_lat, body.from_lon), (body.to_lat, body.to_lon)
    route = {"out": await _leg_route(body.vehicle_id, a, b)}
    if body.round_trip:
        route["back"] = await _leg_route(body.vehicle_id, b, a)
    towing = body.towing
    if towing is None and body.vehicle_id:
        towing = bool(vsettings(body.vehicle_id).get("towing"))
    return [body.vehicle_id, body.date, body.depart or None, (body.from_name or "start")[:80], body.from_lat, body.from_lon,
            body.to_name[:80], body.to_lat, body.to_lon, int(body.round_trip),
            (body.return_date or body.date) if body.round_trip else None, body.return_depart if body.round_trip else None,
            int(bool(towing)), body.detour_km, body.notes, json.dumps(route, separators=(",", ":")), iso(utcnow())]


PD_COLS = ("vehicle_id, date, depart, from_name, from_lat, from_lon, to_name, to_lat, to_lon, round_trip, "
           "return_date, return_depart, towing, detour_km, notes, route, created_at")


def _planned_out(r: dict) -> dict:
    route = json.loads(r.get("route") or "{}")
    out = {k: v for k, v in r.items() if k != "route"}
    for k in ("out", "back"):
        if route.get(k):
            out[k] = {x: route[k][x] for x in ("km", "min", "factor")}
            out[k + "_path"] = route[k]["path"]
    out["round_trip"] = bool(r["round_trip"])
    out["towing"] = bool(r["towing"])
    return out


@app.get("/api/planned-drives")
def list_planned(vehicle_id: Optional[int] = None, request: Request = None, tz: Optional[str] = None, paths: bool = False):
    today = datetime.now(zone_for(request, tz)).date().isoformat()
    rows = [_planned_out(r) for r in planned.upcoming(S.db, vehicle_id, today)]
    if not paths:
        for r in rows:
            r.pop("out_path", None)
            r.pop("back_path", None)
    return rows


@app.post("/api/planned-drives")
async def add_planned(body: PlannedDriveIn):
    vals = await _planned_vals(body)
    rid = S.db.x(f"INSERT INTO planned_drives({PD_COLS}) VALUES ({','.join('?' * len(vals))})", vals)
    S.cache.clear()
    return _planned_out(S.db.q1("SELECT * FROM planned_drives WHERE id=?", (rid,)))


@app.put("/api/planned-drives/{did}")
async def update_planned(did: int, body: PlannedDriveIn):
    if not S.db.q1("SELECT id FROM planned_drives WHERE id=?", (did,)):
        raise HTTPException(404, "no such planned drive")
    vals = await _planned_vals(body, did)
    S.db.x(f"UPDATE planned_drives SET {','.join(c.strip() + '=?' for c in PD_COLS.split(','))} WHERE id=?", vals + [did])
    S.cache.clear()
    return _planned_out(S.db.q1("SELECT * FROM planned_drives WHERE id=?", (did,)))


@app.delete("/api/planned-drives/{did}")
def delete_planned(did: int):
    S.db.x("DELETE FROM planned_drives WHERE id=?", (did,))
    S.cache.clear()
    return {"ok": True}


# ---------------------------------------------------------------- running costs
import base64 as _b64
import secrets as _secrets

ALLOWED_FILES = {"image/jpeg": (b"\xff\xd8\xff",), "image/png": (b"\x89PNG",),
                 "image/webp": (b"RIFF",), "application/pdf": (b"%PDF",)}
MAX_FILE = 15 * 1024 * 1024


class CostItemIn(BaseModel):
    kind: str = "part"
    description: str
    part_no: Optional[str] = None
    qty: Optional[float] = None
    unit_price: Optional[float] = None
    amount: float


class CostIn(BaseModel):
    vehicle_id: int
    date: str
    category: str
    total: Optional[float] = None
    odometer: Optional[float] = None
    title: Optional[str] = None
    vendor: Optional[str] = None
    reference: Optional[str] = None
    gst: Optional[float] = None
    period_start: Optional[str] = None
    period_end: Optional[str] = None
    remind_days: Optional[str] = None
    notes: Optional[str] = None
    items: list[CostItemIn] = []
    attachment_ids: list[int] = []


class FileIn(BaseModel):
    filename: str = "invoice"
    mime: str
    data: str                      # base64
    vehicle_id: Optional[int] = None


def _check_cost(body: CostIn) -> dict:
    d = body.model_dump()
    if d["category"] not in costs.CATEGORIES:
        raise HTTPException(400, f"category must be one of {', '.join(costs.CATEGORIES)}")
    for k in ("date", "period_start", "period_end"):
        if d[k]:
            try:
                d[k] = datetime.fromisoformat(d[k][:10]).date().isoformat()
            except ValueError:
                raise HTTPException(400, f"{k} must be YYYY-MM-DD")
    if not d["date"]:
        raise HTTPException(400, "date is needed")
    if d["period_start"] and d["period_end"] and d["period_end"] < d["period_start"]:
        raise HTTPException(400, "cover ends before it starts")
    try:
        d["remind_days"] = ",".join(map(str, costs.parse_days(d["remind_days"]))) or None
    except ValueError:
        raise HTTPException(400, "reminder days: numbers 0-365 separated by commas, e.g. 30,7,1")
    for it in d["items"]:
        if it["kind"] not in costs.ITEM_KINDS:
            raise HTTPException(400, f"item kind must be one of {', '.join(costs.ITEM_KINDS)}")
        if not it["description"].strip():
            raise HTTPException(400, "every line needs a description")
    if d["total"] is None:
        d["total"] = round(sum(it["amount"] for it in d["items"]), 2)
    if not -100000 <= d["total"] <= 1000000:
        raise HTTPException(400, "total looks wrong")
    return d


async def mirror_cost(cid: int) -> None:
    """Create/update the matching LubeLogger record; failures are kept on the cost, not raised."""
    c = costs.get_cost(S.db, cid)
    if not c:
        return
    p = costs.ll_payload(c, c["items"])
    try:
        if c["ll_id"] and c["ll_kind"] == p["kind"]:
            await S.ll.update_record(p["kind"], c["ll_id"], p["body"])
            rid = c["ll_id"]
        else:
            if c["ll_id"] and c["ll_kind"]:
                try:
                    await S.ll.delete_record(c["ll_kind"], c["ll_id"])
                except httpx.HTTPError:
                    pass
            rid = await S.ll.add_record(p["kind"], c["vehicle_id"], p["body"])
        S.db.x("UPDATE costs SET ll_kind=?, ll_id=?, ll_error=NULL WHERE id=?", (p["kind"], rid, cid))
    except (httpx.HTTPError, ValueError) as e:
        log.warning("LubeLogger mirror of cost %s failed: %s", cid, e)
        S.db.x("UPDATE costs SET ll_error=? WHERE id=?", (str(e)[:300], cid))


def _store_file(f: FileIn, cost_id: int | None) -> dict:
    if f.mime not in ALLOWED_FILES:
        raise HTTPException(400, "only JPEG, PNG, WebP or PDF files")
    try:
        data = _b64.b64decode(f.data.split(",", 1)[-1], validate=False)
    except ValueError:
        raise HTTPException(400, "file data must be base64")
    if not data or len(data) > MAX_FILE:
        raise HTTPException(400, "file is empty or larger than 15 MB")
    if not any(data.startswith(m) for m in ALLOWED_FILES[f.mime]):
        raise HTTPException(400, "file content doesn't match its type")
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "application/pdf": "pdf"}[f.mime]
    name = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{_secrets.token_hex(6)}.{ext}"
    (S.files_dir / name).write_bytes(data)
    safe = re.sub(r"[^\w .()-]", "_", f.filename)[:100] or f"invoice.{ext}"
    fid = S.db.x("INSERT INTO attachments(cost_id, filename, mime, size, path, created_at) VALUES (?,?,?,?,?,?)",
                 (cost_id, safe, f.mime, len(data), name, iso(utcnow())))
    return {"id": fid, "filename": safe, "mime": f.mime, "size": len(data), "data": data}


@app.get("/api/costs/categories")
def cost_categories():
    return {"categories": [{"id": k, "label": v[0], "renewal": v[2]} for k, v in costs.CATEGORIES.items()],
            "item_kinds": list(costs.ITEM_KINDS), "scan": bool(S.cfg.ai_url), "model": S.cfg.ai_model}


@app.get("/api/costs")
def list_costs(vehicle_id: Optional[int] = None, since: Optional[str] = None, until: Optional[str] = None,
               category: Optional[str] = None):
    return costs.list_costs(S.db, vehicle_id, since, until, category)


@app.get("/api/costs/{cid}")
def get_cost(cid: int):
    c = costs.get_cost(S.db, cid)
    if not c:
        raise HTTPException(404, "cost not found")
    return c


@app.post("/api/costs")
async def add_cost(body: CostIn):
    d = _check_cost(body)
    now = iso(utcnow())
    cid = S.db.x("""INSERT INTO costs(vehicle_id, date, odometer, category, title, vendor, reference, total, gst,
                    period_start, period_end, remind_days, notes, created_at, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                 (d["vehicle_id"], d["date"], d["odometer"], d["category"], d["title"], d["vendor"], d["reference"],
                  d["total"], d["gst"], d["period_start"], d["period_end"], d["remind_days"], d["notes"], now, now))
    costs.save_items(S.db, cid, d["items"])
    for fid in d["attachment_ids"]:
        S.db.x("UPDATE attachments SET cost_id=? WHERE id=? AND cost_id IS NULL", (cid, fid))
    await mirror_cost(cid)
    S.cache.clear()
    return costs.get_cost(S.db, cid)


@app.put("/api/costs/{cid}")
async def edit_cost(cid: int, body: CostIn):
    if not S.db.q1("SELECT 1 FROM costs WHERE id=?", (cid,)):
        raise HTTPException(404, "cost not found")
    d = _check_cost(body)
    S.db.x("""UPDATE costs SET vehicle_id=?, date=?, odometer=?, category=?, title=?, vendor=?, reference=?, total=?,
              gst=?, period_start=?, period_end=?, remind_days=?, notes=?, updated_at=? WHERE id=?""",
           (d["vehicle_id"], d["date"], d["odometer"], d["category"], d["title"], d["vendor"], d["reference"],
            d["total"], d["gst"], d["period_start"], d["period_end"], d["remind_days"], d["notes"], iso(utcnow()), cid))
    costs.save_items(S.db, cid, d["items"])
    for fid in d["attachment_ids"]:
        S.db.x("UPDATE attachments SET cost_id=? WHERE id=? AND cost_id IS NULL", (cid, fid))
    await mirror_cost(cid)
    S.cache.clear()
    return costs.get_cost(S.db, cid)


@app.delete("/api/costs/{cid}")
async def delete_cost(cid: int):
    c = S.db.q1("SELECT * FROM costs WHERE id=?", (cid,))
    if not c:
        raise HTTPException(404, "cost not found")
    if c["ll_id"] and c["ll_kind"]:
        try:
            await S.ll.delete_record(c["ll_kind"], c["ll_id"])
            # LubeLogger auto-adds an odometer reading for service/repair/upgrade records
            if c["ll_kind"] in costs.LL_WITH_ODOMETER:
                for o in await S.ll.odometer_records(c["vehicle_id"]):
                    if f"(Fuelwise cost #{cid}," in str(o.get("notes") or ""):
                        await S.ll.delete_record("odometerrecords", int(o["id"]))
        except httpx.HTTPError as e:
            log.warning("LubeLogger delete for cost %s failed: %s", cid, e)
    for a in S.db.q("SELECT * FROM attachments WHERE cost_id=?", (cid,)):
        (S.files_dir / a["path"]).unlink(missing_ok=True)
    S.db.x("DELETE FROM attachments WHERE cost_id=?", (cid,))
    S.db.x("DELETE FROM cost_items WHERE cost_id=?", (cid,))
    S.db.x("DELETE FROM costs WHERE id=?", (cid,))
    S.cache.clear()
    return {"ok": True}


@app.post("/api/costs/{cid}/files")
def add_cost_file(cid: int, f: FileIn):
    if not S.db.q1("SELECT 1 FROM costs WHERE id=?", (cid,)):
        raise HTTPException(404, "cost not found")
    a = _store_file(f, cid)
    a.pop("data")
    return a


@app.post("/api/costs/scan")
async def scan_invoice(f: FileIn):
    """Store the file, read it with the vision model, and return a draft cost to review."""
    if not S.cfg.ai_url:
        raise HTTPException(409, "scanning is off: set [ai] url in /etc/fuelwise/config.toml")
    a = _store_file(f, None)
    data = a.pop("data")
    loop = asyncio.get_running_loop()
    try:
        images = await loop.run_in_executor(None, invoice_ai.pdf_to_images, data) if f.mime == "application/pdf" else [data]
        draft = await invoice_ai.read_invoice(images, S.cfg.ai_url, S.cfg.ai_model, S.cfg.ai_num_ctx,
                                              S.cfg.ai_keep_alive, S.cfg.ai_timeout_s, S.cfg.ai_api,
                                              S.cfg.ai_token, S.cfg.ai_task)
    except (httpx.HTTPError, ValueError, RuntimeError, OSError) as e:
        log.warning("invoice scan failed: %s", e)
        return {"attachment": a, "draft": None, "error": f"Couldn't read it automatically ({e}). Fill it in by hand; the file is kept."}
    vid = f.vehicle_id
    if draft.get("plate"):
        try:
            for v in await S.ll.vehicles():
                if re.sub(r"[^A-Z0-9]", "", str(v.get("licensePlate") or "").upper()) == draft["plate"]:
                    vid = int(v["id"])
        except httpx.HTTPError:
            pass
    draft["vehicle_id"] = vid
    return {"attachment": a, "draft": draft}


@app.get("/api/files/{fid}")
def get_file(fid: int):
    a = S.db.q1("SELECT * FROM attachments WHERE id=?", (fid,))
    if not a or a["mime"] not in ALLOWED_FILES or not (S.files_dir / a["path"]).is_file():
        raise HTTPException(404, "file not found")
    return FileResponse(S.files_dir / a["path"], media_type=a["mime"], filename=a["filename"],
                        content_disposition_type="inline", headers={"X-Content-Type-Options": "nosniff"})


@app.delete("/api/files/{fid}")
def delete_file(fid: int):
    a = S.db.q1("SELECT * FROM attachments WHERE id=?", (fid,))
    if a:
        (S.files_dir / a["path"]).unlink(missing_ok=True)
        S.db.x("DELETE FROM attachments WHERE id=?", (fid,))
    return {"ok": True}


# ---------------------------------------------------------------- renewal reminders
class NotifySettingsIn(BaseModel):
    remind_days: str = "30,7,1"
    popup: bool = True
    email_to: str = ""
    ha_targets: list[str] = []
    send_hour: int = 9
    app_url: str = ""


async def _vehicle_names() -> dict[int, str]:
    try:
        return {int(v["id"]): " ".join(str(v.get(k) or "") for k in ("year", "make", "model")).strip()
                + (f" ({v['licensePlate']})" if v.get("licensePlate") else "") for v in await S.ll.vehicles()}
    except httpx.HTTPError:
        return {}


def _default_days(s: dict) -> list[int]:
    try:
        return costs.parse_days(s["remind_days"]) or [30, 7, 1]
    except ValueError:
        return [30, 7, 1]


def _reminder_text(r: dict, names: dict) -> str:
    v = names.get(r["vehicle_id"], f"vehicle {r['vehicle_id']}")
    extra = ", ".join(x for x in (r.get("vendor"), r.get("reference") and f"no. {r['reference']}") if x)
    return f"{v}: {r['label']} {r['when']} ({r['period_end']})" + (f" - {extra}" if extra else "")


async def send_reminders(force_today: date_cls | None = None) -> dict:
    """Email / HA-notify every renewal that crossed a reminder step and hasn't been sent on that channel."""
    s = costs.notify_settings(S.db)
    today = force_today or datetime.now(ZoneInfo(S.cfg.timezone)).date()
    due = costs.due_reminders(S.db, today, _default_days(s))
    sent = {"email": 0, "ha": 0, "errors": []}
    if not due:
        return sent
    names = await _vehicle_names()
    link = (s.get("app_url") or "").rstrip("/") + "/#costs" if s.get("app_url") else ""
    try:
        to = notify.emails(s["email_to"])
    except ValueError as e:
        to = []
        sent["errors"].append(str(e))
    new = [r for r in due if not costs.reminder_done(S.db, r, "email")]
    if to and new and notify.smtp_ready(S.cfg):
        body = "\n".join("- " + _reminder_text(r, names) for r in new)
        body += "\n\nRecord the renewal in Fuelwise" + (f": {link}" if link else ".") + "\n"
        subject = (f"Renewal reminder: {new[0]['label']} {new[0]['when']}" if len(new) == 1
                   else f"Renewal reminders: {len(new)} vehicle renewals due")
        try:
            await asyncio.get_running_loop().run_in_executor(None, notify.send_email, S.cfg, to, subject, body)
            for r in new:
                costs.mark_reminder(S.db, r, "email", iso(utcnow()))
            sent["email"] = len(new)
        except (OSError, smtplib.SMTPException) as e:
            log.warning("reminder email failed: %s", e)
            sent["errors"].append(f"email: {e}")
    targets = [t for t in (s.get("ha_targets") or "").split(",") if t]
    if targets and S.ha.configured:
        for r in due:
            if costs.reminder_done(S.db, r, "ha"):
                continue
            ok = False
            for t in targets:
                try:
                    await notify.ha_notify(S.ha, t, f"{r['label']} {r['when']}", _reminder_text(r, names), link)
                    ok = True
                except httpx.HTTPError as e:
                    log.warning("HA notify %s failed: %s", t, e)
                    sent["errors"].append(f"{t}: {e}")
            if ok:
                costs.mark_reminder(S.db, r, "ha", iso(utcnow()))
                sent["ha"] += 1
    return sent


async def reminder_loop():
    await asyncio.sleep(60)
    while True:
        try:
            s = costs.notify_settings(S.db)
            if datetime.now(ZoneInfo(S.cfg.timezone)).hour >= int(s.get("send_hour") or 9):
                await send_reminders()
        except Exception as e:
            log.warning("reminders failed: %s", e)
        await asyncio.sleep(15 * 60)


@app.get("/api/notify/settings")
async def get_notify_settings():
    s = costs.notify_settings(S.db)
    targets = []
    if S.ha.configured:
        try:
            r = await S.ha._request("GET", "/api/services")
            for d in r.json():
                if d.get("domain") == "notify":
                    targets = sorted(k for k in d.get("services", {}) if k.startswith("mobile_app_"))
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
    return {"settings": {**s, "popup": s["popup"] == "1", "send_hour": int(s["send_hour"] or 9),
                         "ha_targets": [t for t in (s["ha_targets"] or "").split(",") if t]},
            "smtp": notify.smtp_ready(S.cfg), "smtp_from": S.cfg.smtp_from or S.cfg.smtp_user,
            "ha": S.ha.configured, "ha_phones": targets}


@app.put("/api/notify/settings")
async def put_notify_settings(body: NotifySettingsIn):
    try:
        days = costs.parse_days(body.remind_days)
        notify.emails(body.email_to)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not days:
        raise HTTPException(400, "give at least one reminder step, e.g. 30,7,1")
    if not 0 <= body.send_hour <= 23:
        raise HTTPException(400, "send hour 0-23")
    if any(not re.fullmatch(r"[a-z0-9_]+", t) for t in body.ha_targets):
        raise HTTPException(400, "bad notify target")
    if body.app_url and not re.fullmatch(r"https?://[^\s\"'<>]+", body.app_url):
        raise HTTPException(400, "bad app url")
    vals = {"remind_days": ",".join(map(str, days)), "popup": "1" if body.popup else "0", "email_to": body.email_to.strip(),
            "ha_targets": ",".join(body.ha_targets), "send_hour": str(body.send_hour), "app_url": body.app_url.strip()}
    for k, v in vals.items():
        S.db.x("INSERT INTO notify_settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
    return await get_notify_settings()


@app.post("/api/notify/test")
async def notify_test():
    """Send a test message on every configured channel."""
    s = costs.notify_settings(S.db)
    out = {}
    try:
        to = notify.emails(s["email_to"])
    except ValueError as e:
        to, out["email"] = [], str(e)
    if to:
        if not notify.smtp_ready(S.cfg):
            out["email"] = "SMTP isn't set up on the server ([smtp] in /etc/fuelwise/config.toml)"
        else:
            try:
                await asyncio.get_running_loop().run_in_executor(
                    None, notify.send_email, S.cfg, to, "Fuelwise test", "Renewal reminders will arrive like this.\n")
                out["email"] = "sent"
            except (OSError, smtplib.SMTPException) as e:
                out["email"] = f"failed: {e}"
    for t in [t for t in (s.get("ha_targets") or "").split(",") if t]:
        try:
            await notify.ha_notify(S.ha, t, "Fuelwise test", "Renewal reminders will arrive like this.")
            out[t] = "sent"
        except httpx.HTTPError as e:
            out[t] = f"failed: {e}"
    return out or {"none": "no email address or phone selected"}


@app.get("/api/notifications")
async def notifications(request: Request, tz: Optional[str] = None):
    """Renewal reminders for the in-app popup (until dismissed for this reminder step)."""
    s = costs.notify_settings(S.db)
    if s["popup"] != "1":
        return []
    today = datetime.now(zone_for(request, tz)).date()
    due = [r for r in costs.due_reminders(S.db, today, _default_days(s)) if not costs.reminder_done(S.db, r, "popup")]
    names = await _vehicle_names() if due else {}
    for r in due:
        r["vehicle"] = names.get(r["vehicle_id"], "")
        r["text"] = _reminder_text(r, names)
    return due


class DismissIn(BaseModel):
    cost_id: int
    period_end: str
    lead: int


@app.post("/api/notifications/dismiss")
def dismiss_notification(body: DismissIn):
    costs.mark_reminder(S.db, body.model_dump(), "popup", iso(utcnow()))
    return {"ok": True}


@app.get("/api/renewals")
def get_renewals(request: Request, vehicle_id: Optional[int] = None, tz: Optional[str] = None):
    today = datetime.now(zone_for(request, tz)).date()
    return costs.renewals(S.db, [vehicle_id] if vehicle_id else None, today)


async def fuel_records(vid: int) -> tuple[list[dict], list[tuple[date_cls, float]]]:
    """LubeLogger fill-ups as {date, cost, litres, odometer} plus (date, odometer) readings."""
    from .lubelogger import parse_date
    fmt = S.cfg.lubelogger_date_format
    out, odo = [], []
    for g in await S.ll.gas_records(vid):
        d = parse_date(str(g.get("date") or ""), fmt)
        if d:
            out.append({"id": int(g["id"]), "date": d, "cost": float(g.get("cost") or 0),
                        "litres": float(g.get("fuelConsumed") or 0), "odometer": float(g.get("odometer") or 0),
                        "full": str(g.get("isFillToFull")).lower() == "true",
                        "missed": str(g.get("missedFuelUp")).lower() == "true",
                        "tags": g.get("tags") or "", "notes": g.get("notes") or ""})
            odo.append((d, float(g.get("odometer") or 0)))
    for o in await S.ll.odometer_records(vid):
        d = parse_date(str(o.get("date") or ""), fmt)
        if d and o.get("odometer"):
            odo.append((d, float(o["odometer"])))
    return out, odo


@app.get("/api/report")
async def cost_report(request: Request, vehicle_id: Optional[int] = None, months: int = 12, spread: bool = True,
                      tz: Optional[str] = None, since: Optional[str] = None, until: Optional[str] = None,
                      categories: Optional[str] = None, all_time: bool = False):
    """Running costs incl. fuel by month and category, cost per km, plus every fill and cost in the period
    (`entries`). Period: since/until (YYYY-MM-DD), all_time, or the last `months` months. `categories`:
    comma-separated cost categories and/or "fuel"; empty = everything."""
    today = datetime.now(zone_for(request, tz)).date()
    try:
        d_since = date_cls.fromisoformat(since) if since else None
        d_until = date_cls.fromisoformat(until) if until else today
    except ValueError:
        raise HTTPException(400, "dates must be YYYY-MM-DD")
    cats = {c.strip() for c in (categories or "").split(",") if c.strip()} or None
    if cats and not cats <= set(costs.CATEGORIES) | {"fuel"}:
        raise HTTPException(400, f"unknown category: {', '.join(sorted(cats - set(costs.CATEGORIES) - {'fuel'}))}")
    vids = [vehicle_id] if vehicle_id else [int(v["id"]) for v in await S.ll.vehicles()]
    fuel, odos = [], {}
    for vid in vids:
        f, odo = await fuel_records(vid)
        for r in f:
            r["vehicle_id"] = vid
        fuel += f
        odos[vid] = odo
    rows = [c for c in costs.list_costs(S.db) if c["vehicle_id"] in vids]
    if all_time:
        firsts = [r["date"] for r in fuel] + [date_cls.fromisoformat(c["date"]) for c in rows if c.get("date")]
        d_since = min(firsts) if firsts else today
    elif not d_since:
        months = max(1, min(120, months))
        y, m = today.year, today.month - (months - 1)
        while m <= 0:
            y, m = y - 1, m + 12
        d_since = date_cls(y, m, 1)
    if d_until < d_since:
        raise HTTPException(400, "the period ends before it starts")
    since, until = d_since, d_until
    km = 0.0
    for vid in vids:
        odo = odos[vid]
        inside = sorted(o for d, o in odo if since <= d <= until and o > 0)
        before = sorted((d, o) for d, o in odo if d < since and o > 0)
        start = before[-1][1] if before else (inside[0] if inside else None)
        if inside and start is not None:
            km += max(0.0, inside[-1] - start)
    rep = costs.report(rows, fuel, since, until, spread, km or None, cats)
    rep.update({"since": since.isoformat(), "until": until.isoformat(), "vehicle_ids": vids})
    return rep


@app.get("/api/brand-logo", include_in_schema=False)
async def brand_logo(brand: str = ""):
    """A small logo for a station brand (the brand site's icon, cached), or an initials badge."""
    data, mime = await S.logos.get(brand[:60])
    return Response(content=data, media_type=mime, headers={"Cache-Control": "public, max-age=604800"})


@app.get("/api/fuel-log")
async def fuel_log(vehicle_id: int):
    f, _ = await fuel_records(vehicle_id)
    f.sort(key=lambda r: (r["date"], r["odometer"]), reverse=True)
    for r in f:
        r["date"] = r["date"].isoformat()
        r["price_cpl"] = round(100 * r["cost"] / r["litres"], 1) if r["litres"] else None
    return f


# ---------------------------------------------------------------- drives actually made
def _points(source_like: str, since: str, until: str | None = None) -> list[dict]:
    rows = S.db.q(f"""SELECT * FROM drive_points WHERE source LIKE ? AND t >= ? {'AND t <= ?' if until else ''}
                      ORDER BY t""", (source_like, since) + ((until,) if until else ()))
    for r in rows:
        r["t"] = tracks.parse_t(r["t"])
    return rows


def _towing_at(vid: int, t: str) -> dict | None:
    return S.db.q1("""SELECT * FROM towing_periods WHERE vehicle_id=? AND start_at <= ? AND (end_at IS NULL OR end_at >= ?)
                      ORDER BY start_at DESC LIMIT 1""", (vid, t, t))


async def _vehicle_model(vid: int, cache: dict) -> dict | None:
    """Rig, calibration and fuel price for estimating a drive's fuel (cached per run)."""
    if vid in cache:
        return cache[vid]
    try:
        rec = await recommendation_for(vid, ZoneInfo(S.cfg.timezone))
    except Exception as e:
        log.info("no model for vehicle %s: %s", vid, e)
        rec = {}
    if not rec.get("ok"):
        cache[vid] = None
        return None
    veh = rec["vehicle"]
    vset = vsettings(vid)
    kind = fuel_kind(veh["fuels"])
    alone = energy.Rig.build(vset, None, kind)
    price = None
    try:
        fills, _ = await fuel_records(vid)
        ps = [100 * f["cost"] / f["litres"] for f in sorted(fills, key=lambda f: f["date"])[-3:] if f["litres"]]
        price = statistics.median(ps) if ps else None
    except httpx.HTTPError:
        pass
    m = {"vset": vset, "kind": kind, "alone": alone, "base": float(veh["consumption_l_100km"]),
         "calib": float(veh["consumption_l_100km"]) / energy.reference_l_100km(alone), "price": price}
    cache[vid] = m
    return m


async def analyse_drive(pts: list[dict], vid: int | None, models: dict) -> dict:
    """Road distance, time, climb, speeding and estimated fuel for one drive from its fixes."""
    start, end = pts[0]["t"], pts[-1]["t"]
    out = {"start_t": tracks.iso(start), "end_t": tracks.iso(end), "start_lat": pts[0]["lat"], "start_lon": pts[0]["lon"],
           "end_lat": pts[-1]["lat"], "end_lon": pts[-1]["lon"], "duration_s": (end - start).total_seconds(),
           "points": len(pts), "vehicle_id": vid}
    moving = 0.0
    for a, b in zip(pts, pts[1:]):
        dt = (b["t"] - a["t"]).total_seconds()
        if dt > 0 and tracks.hav_m(a["lat"], a["lon"], b["lat"], b["lon"]) / dt * 3.6 > 5:
            moving += dt
    out["moving_s"] = moving
    spds = [p["speed_kmh"] for p in pts if p.get("speed_kmh") is not None]
    out["max_kmh"] = round(max(spds), 1) if spds else None
    m = None
    try:
        m = await tracks.osrm_match(pts)
    except httpx.HTTPError as e:
        log.info("map matching failed: %s", e)
    if m and m["distance"] > 0:
        out["matched"], out["quality"] = 1, f"matched ({len(pts)} fixes, confidence {min(m['confidence']):.2f})"
    else:          # straight lines between fixes
        m = {"coords": [[p["lon"], p["lat"]] for p in pts],
             "seg_dist": [tracks.hav_m(a["lat"], a["lon"], b["lat"], b["lon"]) for a, b in zip(pts, pts[1:])],
             "seg_dur": [max(1.0, (b["t"] - a["t"]).total_seconds()) for a, b in zip(pts, pts[1:])]}
        m["distance"] = sum(m["seg_dist"])
        out["matched"], out["quality"] = 0, f"unmatched ({len(pts)} fixes)"
    out["km"] = round(m["distance"] / 1000, 2)
    out["avg_kmh"] = round(out["km"] / (moving / 3600), 1) if moving > 60 else None
    # OSRM's per-segment times are road estimates; scale them to the time really spent moving
    tot = sum(m["seg_dur"]) or 1.0
    k = max(0.4, min(2.5, moving / tot)) if moving > 60 else 1.0
    m["seg_dur"] = [d * k for d in m["seg_dur"]]
    out["geometry"] = json.dumps(tracks.simplify_path(m["coords"]))
    pieces, _ = await terrain_pieces(m)
    # speeding: fixes with a known posted limit (sampled so 1 Hz navigator logs stay cheap)
    known = over = 0
    step = max(1, len(pts) // 300)
    if getattr(S, "maxspeed", None) and S.maxspeed.configured:
        for i in range(0, len(pts), step):
            p = pts[i]
            if (p.get("speed_kmh") or 0) < 20:
                continue
            q = pts[min(i + 1, len(pts) - 1)] if i + 1 < len(pts) else pts[max(0, i - 1)]
            hd = None
            if q is not p:
                a, b = (p, q) if q["t"] > p["t"] else (q, p)
                hd = (math.degrees(math.atan2((b["lon"] - a["lon"]) * math.cos(math.radians(a["lat"])), b["lat"] - a["lat"])) + 360) % 360
            lim = p.get("limit_kmh")
            if lim is None:
                try:
                    r = await S.maxspeed.lookup(p["lat"], p["lon"], hd, p["t"].astimezone(ZoneInfo(S.cfg.timezone)))
                    lim = (r or {}).get("now")
                except Exception:
                    lim = None
            if lim:
                known += 1
                over += p["speed_kmh"] > lim + 3
    moving_fixes = sum(1 for i in range(0, len(pts), step) if (pts[i].get("speed_kmh") or 0) >= 20)
    out["limit_known_pct"] = round(100 * known / moving_fixes) if moving_fixes else None
    out["over_limit_pct"] = round(100 * over / known, 1) if known else None
    out["towing"], out["trailer_id"] = 0, None
    model = await _vehicle_model(vid, models) if vid else None
    if model and pieces:
        tp = _towing_at(vid, out["start_t"])
        trailer = None
        if tp:
            trailer = (S.db.q1("SELECT * FROM trailers WHERE id=?", (tp["trailer_id"],)) if tp.get("trailer_id")
                       else current_trailer(model["vset"]))
        if tp:
            out["towing"], out["trailer_id"] = 1, (trailer or {}).get("id")
        rig = energy.Rig.build(model["vset"], trailer, model["kind"]) if trailer else model["alone"]
        calib = model["calib"] * (float(model["vset"].get("towing_factor") or 1.2) if tp and not trailer else 1.0)
        raw = energy.fuel_curve(pieces, rig, 1.0)
        out["raw_litres"] = round(raw.litres[-1], 3)
        out["est_litres"] = round(raw.litres[-1] * calib, 2)
        out["climb_m"] = raw.climb_m
        out["est_cost"] = round(out["est_litres"] * model["price"] / 100, 2) if model["price"] else None
    return out


async def process_drives(now: datetime | None = None) -> dict:
    """Turn new fixes into drives (HA trackers first, then navigator sessions not already covered)."""
    now = now or datetime.now(timezone.utc)
    models: dict = {}
    made = 0
    srcs = [(f"ha:{s['entity']}", s) for s in tracks.sources(S.db)]
    navs = [r["source"] for r in S.db.q("SELECT DISTINCT source FROM drive_points WHERE source LIKE 'nav:%'")]
    apps = [r["source"] for r in S.db.q("SELECT DISTINCT source FROM drive_points WHERE source LIKE 'app:%'")]
    for src, cfg in [(a, {"app": True}) for a in apps] + srcs + [(n, None) for n in navs]:
        last = S.db.q1("SELECT MAX(end_t) e FROM drives WHERE source=?", (src,))["e"]
        since = last or "2000-01-01T00:00:00Z"
        pts = [p for p in _points(src, since) if tracks.iso(p["t"]) > since] if last else _points(src, since)
        if len(pts) < 2:
            continue
        segs = tracks.segment(pts)
        for i, seg in enumerate(segs):
            if i == len(segs) - 1 and (now - seg[-1]["t"]).total_seconds() < tracks.OPEN_DRIVE_WAIT_S:
                break                                   # still driving (or just parked): next time
            s_iso, e_iso = tracks.iso(seg[0]["t"]), tracks.iso(seg[-1]["t"])
            if S.db.q1("SELECT 1 FROM drives WHERE source=? AND start_t < ? AND end_t > ?", (src, e_iso, s_iso)):
                continue
            if cfg is None or cfg.get("app"):
                # the phone app logs every second in the car it is connected to: it wins over HA trackers
                # and navigator sessions; a navigator session is skipped if a tracker already has the drive
                if cfg is None and S.db.q1("SELECT 1 FROM drives WHERE (source LIKE 'ha:%' OR source LIKE 'app:%') "
                                           "AND start_t < ? AND end_t > ?", (e_iso, s_iso)):
                    continue
                vid = next((p["vehicle_id"] for p in seg if p.get("vehicle_id")), None)
                fixes = seg
            else:
                if S.db.q1("SELECT 1 FROM drives WHERE source LIKE 'app:%' AND start_t < ? AND end_t > ?", (e_iso, s_iso)):
                    continue
                # the navigator's 1 Hz fixes for the same time are better than the phone's ~30 s ones
                nav = _points("nav:%", s_iso, e_iso)
                vid = next((p["vehicle_id"] for p in nav if p.get("vehicle_id")), None) or cfg.get("vehicle_id")
                fixes = sorted(seg + nav, key=lambda p: p["t"]) if nav else seg
            try:
                d = await analyse_drive(fixes, vid, models)
            except Exception as e:
                log.warning("drive %s %s failed: %s", src, s_iso, e)
                continue
            d["start_t"], d["end_t"] = s_iso, e_iso
            if vid:     # measured fuel from the OBD fuel-rate PID, when the car reports it
                obd = S.db.q("SELECT t, fuel_rate_lph FROM obd_samples WHERE vehicle_id=? AND t BETWEEN ? AND ? "
                             "AND fuel_rate_lph IS NOT NULL ORDER BY t", (vid, s_iso, e_iso))
                d["obd_litres"], d["obd_cover"] = phoneapp.fuel_used(obd, s_iso, e_iso)
            d["from_place"] = tracks.assign_place(S.db, seg[0]["lat"], seg[0]["lon"], seg[0].get("zone"), iso(utcnow()))
            d["to_place"] = tracks.assign_place(S.db, seg[-1]["lat"], seg[-1]["lon"], seg[-1].get("zone"), iso(utcnow()))
            cols = ["source", "created_at"] + list(d)
            S.db.x(f"INSERT OR IGNORE INTO drives({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                   [src, iso(utcnow())] + list(d.values()))
            made += 1
    named = 0
    for p in S.db.q("SELECT * FROM places WHERE name IS NULL ORDER BY visits DESC, id DESC LIMIT 15"):
        name, srcn = await tracks.name_place(p["lat"], p["lon"])
        if name:
            S.db.x("UPDATE places SET name=?, name_source=? WHERE id=?", (name, srcn, p["id"]))
            named += 1
        await asyncio.sleep(1.2)                        # Nominatim: at most one request a second
    return {"drives": made, "places_named": named}


async def drives_loop():
    await asyncio.sleep(90)
    while True:
        try:
            if tracks.sources(S.db) and S.ha.configured:
                await tracks.ingest_ha(S.db, S.ha)
            await process_drives()
        except Exception as e:
            log.warning("drive log update failed: %s", e)
        await asyncio.sleep(15 * 60)


class TrackSourceIn(BaseModel):
    entity: str
    vehicle_id: Optional[int] = None
    bound: bool = False            # the device lives in this vehicle (else it's a person's phone)
    name: Optional[str] = None


@app.get("/api/tracks/sources")
async def get_track_sources():
    avail = []
    if S.ha.configured:
        try:
            for s in await S.ha.states():
                a = s.get("attributes") or {}
                if s["entity_id"].startswith("device_tracker.") and a.get("source_type") == "gps" and a.get("latitude") is not None:
                    avail.append({"entity": s["entity_id"], "name": a.get("friendly_name"), "last": s.get("last_updated")})
        except httpx.HTTPError:
            pass
    counts = {r["source"]: r for r in S.db.q("SELECT source, COUNT(*) n, MAX(t) last FROM drive_points GROUP BY source")}
    cur = tracks.sources(S.db)
    for c in cur:
        k = counts.get(f"ha:{c['entity']}") or {}
        c["points"], c["last_point"] = k.get("n", 0), k.get("last")
    return {"sources": cur, "available": avail, "ha": S.ha.configured}


@app.put("/api/tracks/sources")
def put_track_sources(body: list[TrackSourceIn]):
    out = []
    for s in body:
        if not re.fullmatch(r"device_tracker\.[a-z0-9_]+", s.entity):
            raise HTTPException(400, f"not a device tracker: {s.entity}")
        out.append(s.model_dump())
    S.db.set_settings({"track_sources": json.dumps(out)})
    return out


@app.post("/api/drives/refresh")
async def refresh_drives():
    added = await tracks.ingest_ha(S.db, S.ha) if (tracks.sources(S.db) and S.ha.configured) else 0
    r = await process_drives()
    return {"points_added": added, **r}


def _drive_row(d: dict, places: dict) -> dict:
    d = dict(d)
    d.pop("geometry", None)
    d["from_name"] = (places.get(d["from_place"]) or {}).get("name")
    d["to_name"] = (places.get(d["to_place"]) or {}).get("name")
    d["l_100km"] = round(100 * d["est_litres"] / d["km"], 1) if d.get("est_litres") and d.get("km") else None
    ok = d.get("obd_litres") and (d.get("obd_cover") or 0) >= 0.8 and d.get("km")
    d["obd_l_100km"] = round(100 * d["obd_litres"] / d["km"], 1) if ok else None
    return d


@app.get("/api/drives")
def list_drives(vehicle_id: Optional[int] = None, since: Optional[str] = None, until: Optional[str] = None,
                place: Optional[int] = None, limit: int = 300):
    q, a = "SELECT * FROM drives WHERE 1=1", []
    if vehicle_id:
        q += " AND vehicle_id=?"; a.append(vehicle_id)
    if since:
        q += " AND start_t >= ?"; a.append(since)
    if until:
        q += " AND start_t < ?"; a.append(until)
    if place:
        q += " AND (from_place=? OR to_place=?)"; a += [place, place]
    places = {p["id"]: p for p in S.db.q("SELECT * FROM places")}
    return [_drive_row(d, places) for d in S.db.q(q + " ORDER BY start_t DESC LIMIT ?", a + [min(2000, limit)])]


@app.get("/api/drives/{did}")
def get_drive(did: int):
    d = S.db.q1("SELECT * FROM drives WHERE id=?", (did,))
    if not d:
        raise HTTPException(404, "drive not found")
    places = {p["id"]: p for p in S.db.q("SELECT * FROM places WHERE id IN (?,?)", (d["from_place"], d["to_place"]))}
    out = _drive_row(d, places)
    out["geometry"] = json.loads(d["geometry"] or "[]")
    out["fixes"] = [[p["lat"], p["lon"]] for p in _points(d["source"] if d["source"].startswith("nav:") else d["source"],
                                                          d["start_t"], d["end_t"])][::max(1, d["points"] // 400)]
    return out


class DriveEditIn(BaseModel):
    vehicle_id: Optional[int] = None
    excluded: bool = False
    notes: Optional[str] = None


@app.put("/api/drives/{did}")
async def edit_drive(did: int, body: DriveEditIn):
    d = S.db.q1("SELECT * FROM drives WHERE id=?", (did,))
    if not d:
        raise HTTPException(404, "drive not found")
    if body.vehicle_id != d["vehicle_id"] and body.vehicle_id:
        pts = _points(d["source"], d["start_t"], d["end_t"])
        if len(pts) >= 2:
            a = await analyse_drive(pts, body.vehicle_id, {})
            for k in ("raw_litres", "est_litres", "est_cost", "towing", "trailer_id", "climb_m"):
                S.db.x(f"UPDATE drives SET {k}=? WHERE id=?", (a.get(k), did))
    S.db.x("UPDATE drives SET vehicle_id=?, excluded=?, notes=?, vehicle_locked=1 WHERE id=?",
           (body.vehicle_id, int(body.excluded), body.notes, did))
    return get_drive(did)


@app.get("/api/places")
def list_places():
    return S.db.q("SELECT * FROM places ORDER BY visits DESC")


class PlaceIn(BaseModel):
    name: str


@app.put("/api/places/{pid}")
def rename_place(pid: int, body: PlaceIn):
    S.db.x("UPDATE places SET name=?, name_source='user' WHERE id=?", (body.name.strip()[:80], pid))
    return S.db.q1("SELECT * FROM places WHERE id=?", (pid,))


@app.post("/api/places/{pid}/merge/{into}")
def merge_place(pid: int, into: int):
    """The same place found twice (e.g. two car parks of one school): fold `pid` into `into`."""
    a, b = S.db.q1("SELECT * FROM places WHERE id=?", (pid,)), S.db.q1("SELECT * FROM places WHERE id=?", (into,))
    if not a or not b or pid == into:
        raise HTTPException(404, "place not found")
    n = a["visits"] + b["visits"]
    S.db.x("UPDATE places SET lat=?, lon=?, visits=? WHERE id=?",
           ((a["lat"] * a["visits"] + b["lat"] * b["visits"]) / n, (a["lon"] * a["visits"] + b["lon"] * b["visits"]) / n, n, into))
    S.db.x("UPDATE drives SET from_place=? WHERE from_place=?", (into, pid))
    S.db.x("UPDATE drives SET to_place=? WHERE to_place=?", (into, pid))
    S.db.x("DELETE FROM places WHERE id=?", (pid,))
    return {"ok": True}


@app.get("/api/drive-pairs")
def drive_pairs(days: int = 90, vehicle_id: Optional[int] = None):
    since = datetime.now(timezone.utc) - timedelta(days=max(7, min(730, days)))
    ds = S.db.q("SELECT * FROM drives" + (" WHERE vehicle_id=?" if vehicle_id else ""), (vehicle_id,) if vehicle_id else ())
    places = {p["id"]: p for p in S.db.q("SELECT * FROM places")}
    pairs = tracks.route_pairs(ds, places, ZoneInfo(S.cfg.timezone), since)
    trips = S.db.q("SELECT t.id, t.pair_id, p.from_id, p.to_id FROM trips t JOIN location_pairs p ON p.id=t.pair_id WHERE t.active=1")
    for p in pairs:
        la, lb = places.get(p["a"], {}).get("location_id"), places.get(p["b"], {}).get("location_id")
        p["trip_id"] = next((t["id"] for t in trips if {t["from_id"], t["to_id"]} == {la, lb}), None) if la and lb else None
    return pairs


class MakeRegularIn(BaseModel):
    a: int
    b: int
    weekdays: list[int]
    vehicle_id: Optional[int] = None
    name: Optional[str] = None
    round_trip: bool = True


@app.post("/api/drive-pairs/regular")
async def make_regular(body: MakeRegularIn):
    """Turn a detected route pair into a regular trip (so the refuel planner counts it)."""
    if not body.weekdays or any(not 0 <= d <= 6 for d in body.weekdays):
        raise HTTPException(400, "pick the days")
    ids = []
    for pid in (body.a, body.b):
        p = S.db.q1("SELECT * FROM places WHERE id=?", (pid,))
        if not p:
            raise HTTPException(404, "place not found")
        if not p["location_id"] or not S.db.q1("SELECT 1 FROM locations WHERE id=?", (p["location_id"],)):
            loc = add_location(LocationIn(name=p["name"] or f"Place {pid}", lat=round(p["lat"], 6), lon=round(p["lon"], 6),
                                          notes="from the drive log"))
            S.db.x("UPDATE places SET location_id=? WHERE id=?", (loc["id"], pid))
            ids.append(loc["id"])
        else:
            ids.append(p["location_id"])
    pr = add_pair(PairIn(from_id=ids[0], to_id=ids[1]))
    pair_id = pr["id"] if isinstance(pr, dict) else pr
    try:
        await fetch_pair_route(pair_id)
    except Exception as e:
        log.info("pair route fetch failed: %s", e)
    names = [S.db.q1("SELECT name FROM locations WHERE id=?", (i,))["name"] for i in ids]
    t = add_trip(TripIn(name=body.name or f"{names[0]} ↔ {names[1]}", kind="regular", pair_id=pair_id,
                        vehicle_id=body.vehicle_id, weekdays=",".join(map(str, sorted(set(body.weekdays)))),
                        round_trip=body.round_trip, notes="detected from the drive log"))
    return {"trip_id": t["id"], "pair_id": pair_id}


@app.get("/api/drives-report")
def drives_report(request: Request, vehicle_id: Optional[int] = None, months: int = 12, tz: Optional[str] = None):
    zone = zone_for(request, tz)
    today = datetime.now(zone).date()
    y, m = today.year, today.month - (max(1, min(60, months)) - 1)
    while m <= 0:
        y, m = y - 1, m + 12
    since = datetime(y, m, 1, tzinfo=zone)
    q = "SELECT * FROM drives WHERE excluded=0 AND start_t >= ?" + (" AND vehicle_id=?" if vehicle_id else "")
    ds = S.db.q(q, (tracks.iso(since),) + ((vehicle_id,) if vehicle_id else ()))
    by_month: dict[str, dict] = {}
    for d in ds:
        k = tracks.parse_t(d["start_t"]).astimezone(zone).strftime("%Y-%m")
        r = by_month.setdefault(k, {"month": k, "drives": 0, "km": 0.0, "hours": 0.0, "litres": 0.0, "cost": 0.0, "towing_km": 0.0})
        r["drives"] += 1
        r["km"] += d["km"] or 0
        r["hours"] += (d["duration_s"] or 0) / 3600
        r["litres"] += d["est_litres"] or 0
        r["cost"] += d["est_cost"] or 0
        r["towing_km"] += (d["km"] or 0) if d["towing"] else 0
    months_out = [{k: (round(v, 1) if isinstance(v, float) else v) for k, v in r.items()} for _, r in sorted(by_month.items())]
    tot = {k: round(sum(r[k] for r in months_out), 1) for k in ("drives", "km", "hours", "litres", "cost", "towing_km")}
    sp = [d for d in ds if d["over_limit_pct"] is not None]
    tot["over_limit_pct"] = round(sum(d["over_limit_pct"] * d["km"] for d in sp) / sum(d["km"] for d in sp), 1) if sp else None
    tot["l_100km"] = round(100 * tot["litres"] / tot["km"], 1) if tot["km"] else None
    return {"since": since.date().isoformat(), "months": months_out, "total": tot}


@app.get("/api/efficiency")
async def efficiency(vehicle_id: int):
    """Litres bought between full fills vs the physics estimate for the drives actually made in between."""
    f, _ = await fuel_records(vehicle_id)
    f.sort(key=lambda r: (r["date"], r["odometer"]))
    fills, acc = [], 0.0
    for r in f:
        acc += r["litres"]
        if r["full"] and not r["missed"]:
            fills.append({"t": datetime(r["date"].year, r["date"].month, r["date"].day, 12, tzinfo=ZoneInfo(S.cfg.timezone)),
                          "litres": round(acc, 2), "odometer": r["odometer"]})
            acc = 0.0
        elif r["missed"]:
            acc = 0.0
    ds = S.db.q("SELECT * FROM drives WHERE vehicle_id=?", (vehicle_id,))
    out = tracks.efficiency(fills, ds)
    m = await _vehicle_model(vehicle_id, {})
    if m:
        out["model_calibration"] = round(m["calib"], 3)
        out["suggested_calibration"] = round(out["ratio"], 3) if out.get("ratio") else None
    return out


@app.get("/nav", include_in_schema=False)
def nav_page():
    return FileResponse(STATIC / "nav.html", headers={"Cache-Control": "no-cache"})


@app.get("/manifest.webmanifest", include_in_schema=False)
def manifest():
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(STATIC / "sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/icon.svg", include_in_schema=False)
def icon():
    return FileResponse(STATIC / "icon.svg", media_type="image/svg+xml")


# ---------------------------------------------------------------- stations
@app.get("/api/stations")
def stations(q: str = "", fuel: str = "", lat: Optional[float] = None, lon: Optional[float] = None,
             radius_km: float = 15, limit: int = 50):
    from .geo import bbox_around, haversine_km
    if lat is None and S.db.home():
        lat, lon = S.db.home()
    args: list = []
    where = []
    if q:
        where.append("(s.name LIKE ? OR s.brand LIKE ? OR s.address LIKE ?)")
        args += [f"%{q}%"] * 3
    if lat is not None and not q:
        b = bbox_around([(lat, lon)], radius_km)
        where.append("s.lat BETWEEN ? AND ? AND s.lon BETWEEN ? AND ?")
        args += list(b)
    if fuel:
        where.append("p.fuel = ?")
        args.append(fuel.upper())
    rows = S.db.q(f"""SELECT s.id, s.name, s.brand, s.address, s.state, s.lat, s.lon, p.fuel, p.price, p.reported_at
                      FROM stations s LEFT JOIN current_prices p ON p.station_id = s.id
                      {'WHERE ' + ' AND '.join(where) if where else ''} LIMIT 2000""", args)
    for r in rows:
        r["km"] = round(haversine_km(lat, lon, r["lat"], r["lon"]), 1) if lat is not None and r["lat"] else None
    rows.sort(key=lambda r: (r["km"] if r["km"] is not None else 1e9, r["price"] or 1e9))
    return rows[:limit]


@app.get("/api/brands")
def brands():
    return S.db.q("SELECT brand, COUNT(*) n FROM stations WHERE brand IS NOT NULL GROUP BY brand ORDER BY n DESC")


@app.get("/api/history")
def history(station_id: str, fuel: str, days: int = 60):
    from datetime import timedelta
    return S.db.q("SELECT price, ts FROM price_history WHERE station_id=? AND fuel=? AND ts >= ? ORDER BY ts",
                  (station_id, fuel.upper(), iso(utcnow() - timedelta(days=days))))


# ---------------------------------------------------------------- recommendation
async def recommendation_for(vid: int, zone: ZoneInfo | None = None) -> dict:
    zone = zone or ZoneInfo(S.cfg.timezone)
    key = ("rec", vid, zone.key)
    hit = S.cache.get(key)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    vs_all = await S.ll.vehicles()
    v = next((v for v in vs_all if int(v["id"]) == vid), None)
    if not v:
        raise HTTPException(404, "vehicle not found in LubeLogger")
    profile = await vprofile(v)
    vset = dict(vsettings(vid))
    tr = current_trailer(vset)
    if tr:   # the trailer's physics estimate replaces the flat towing % as the starting guess
        _f = [f.strip().upper() for f in (vset.get("fuels") or ("DL" if profile.is_diesel else "U91")).split(",") if f.strip()]
        k = fuel_kind(_f)
        vset["_trailer_factor"] = round(energy.reference_l_100km(energy.Rig.build(vset, tr, k)) /
                                        energy.reference_l_100km(energy.Rig.build(vset, None, k)), 3)
        vset["_trailer_name"] = tr["name"]
    settings = S.db.settings()
    trips = resolve_trip_rows(S.db.q("SELECT * FROM trips WHERE active=1 AND (vehicle_id IS NULL OR vehicle_id=?)", (vid,)))
    discounts = S.db.q("SELECT * FROM discounts WHERE active=1")
    from .planner import load_legs
    legs = load_legs(planned.upcoming(S.db, vid, datetime.now(zone).date().isoformat()))
    start_pos, start_name = car_position(vid) if legs else (None, None)
    fuels = [f.strip().upper() for f in (vset.get("fuels") or ("DL" if profile.is_diesel else "U91,E10")).split(",") if f.strip()]
    drift = await asyncio.get_running_loop().run_in_executor(None, lambda: wholesale_drift(fuels))
    fc = Forecaster(S.db, zone.key, int(float(settings.get("horizon_days") or 10)), drift=drift)
    now = datetime.now(zone)
    res = await asyncio.get_running_loop().run_in_executor(
        None, lambda: plan(S.db, fc, profile, vset, settings, trips, discounts, now,
                           legs=legs, start_pos=start_pos, start_name=start_name))
    if isinstance(res, dict) and res.get("ok"):
        res["car_position"] = {"lat": start_pos[0], "lon": start_pos[1], "name": start_name} if start_pos else None
        home_state = home_state_guess()
        by_product = {}
        for f in fuels:      # one line per wholesale series (PDL and DL both follow diesel)
            if wholesale.product_for(f) and home_state:
                by_product.setdefault(wholesale.product_for(f), f)
        res["wholesale"] = await asyncio.get_running_loop().run_in_executor(
            None, lambda: [wholesale_card(f, home_state) for f in by_product.values()])
        res["renewals"] = [r for r in costs.renewals(S.db, [vid], now.date()) if r["status"] != "ok"]
        for r in res["renewals"]:
            res.setdefault("warnings", []).append(
                f"{r['label']} {'expired' if r['days_left'] < 0 else 'due'} {r['period_end']}"
                + (f" ({-r['days_left']} days ago)" if r["days_left"] < 0 else f" (in {r['days_left']} days)"))
    S.cache[key] = (time.time(), res)
    return res


# ---------------------------------------------------------------- wholesale trend
def wholesale_drift(fuels: list[str]) -> dict[tuple[str, str], float]:
    """Expected 7-day pump-price change by (state, fuel), cached for an hour."""
    key = ("wdrift", tuple(fuels))
    hit = S.cache.get(key)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    states = [r["state"] for r in S.db.q("SELECT DISTINCT state FROM stations WHERE state IS NOT NULL")]
    out = {}
    for st in states:
        for f in fuels:
            d = wholesale.drift_for(S.db, st, f)
            if d is not None:
                out[(st, f)] = d
    S.cache[key] = (time.time(), out)
    return out


def home_state_guess() -> str | None:
    h = S.db.home()
    return wholesale.state_at(h[0], h[1]) if h else None


def wholesale_card(fuel: str, state: str | None, city: str | None = None) -> dict:
    product = wholesale.product_for(fuel)
    city = city or wholesale.city_for(state)
    if not product or not city:
        return {"ok": False, "fuel": fuel, "why": "no wholesale series for this fuel/state"}
    o = wholesale.outlook(S.db, product, city, fuel, state)
    o["fuel"] = fuel
    return o


async def wholesale_loop():
    await asyncio.sleep(20)
    while True:
        try:
            async with httpx.AsyncClient(timeout=90) as c:
                r = await wholesale.refresh(S.db, c)
            S.db.provider_status("wholesale", not r["errors"], error="; ".join(r["errors"]) or None,
                                 prices=S.db.q1("SELECT COUNT(*) AS n FROM tgp")["n"])
            for k in [k for k in S.cache if k and k[0] in ("wdrift", "rec")]:
                S.cache.pop(k, None)
        except Exception as e:
            log.warning("wholesale refresh failed: %s", e)
            S.db.provider_status("wholesale", False, error=f"{type(e).__name__}: {e}")
        await asyncio.sleep(6 * 3600)


@app.get("/api/wholesale")
async def wholesale_api(fuel: Optional[str] = None, state: Optional[str] = None, city: Optional[str] = None,
                        vehicle_id: Optional[int] = None, lat: Optional[float] = None, lon: Optional[float] = None,
                        fuels: Optional[str] = None):
    """Wholesale (terminal gate) price trend and next-week pump price outlook.
    city: one of the capitals; else the capital nearest lat/lon (your position); else your home state's.
    fuels: comma list (DL,U91,E10,P95,P98); PDL is folded into DL."""
    if not city and not state and lat is not None and lon is not None:
        city = wholesale.nearest_city(lat, lon)
    if not city and not state:
        h = S.db.home()
        if h:
            city = wholesale.nearest_city(*h)
    if city and not state:   # the retail margin comparison uses that city's state
        state = next((st for st, c in wholesale.STATE_CITY.items() if c == city and st != "ACT"), None)
    state = (state or home_state_guess() or "").upper() or None
    if fuel or fuels:
        want = [f.strip().upper() for f in (fuels or fuel or "").split(",") if f.strip()]
    else:
        vs = vsettings(vehicle_id) if vehicle_id else {}
        want = [f.strip().upper() for f in (vs.get("fuels") or "DL,U91").split(",") if f.strip()]
        for f in ("DL", "U91"):
            if f not in want and all(wholesale.product_for(x) != wholesale.product_for(f) for x in want):
                want.append(f)
    want = list(dict.fromkeys("DL" if f == "PDL" else f for f in want if wholesale.product_for(f))) or ["DL", "U91"]
    loop = asyncio.get_running_loop()
    out = await loop.run_in_executor(None, lambda: [wholesale_card(f, state, city) for f in want])
    prem = premium_diesel_spread(state)
    for c in out:
        if c.get("fuel") == "DL" and prem:
            c["premium_diesel"] = prem
    names = CANONICAL_FUELS
    return {"state": state, "city": city or wholesale.city_for(state), "cities": wholesale.CITIES, "cards": out,
            "fuel_options": [{"code": f, "name": names.get(f, f)} for f in wholesale.OUTLOOK_FUELS], "fuels": want,
            "status": S.db.q1("SELECT * FROM provider_state WHERE provider='wholesale'"),
            "sources": {"tgp": wholesale.AIP_PAGE, "crude": "US EIA Brent spot; Frankfurter (ECB) AUD/USD"}}


def premium_diesel_spread(state: str | None) -> dict | None:
    """How much more premium diesel costs than diesel at the same stations right now (median)."""
    if not state:
        return None
    rows = S.db.q("""SELECT a.price dl, b.price pdl FROM current_prices a JOIN current_prices b
                     ON a.station_id = b.station_id AND a.fuel = 'DL' AND b.fuel = 'PDL'
                     JOIN stations s ON s.id = a.station_id WHERE s.state = ?""", (state,))
    if len(rows) < 5:
        return None
    return {"median_cpl": round(statistics.median(r["pdl"] - r["dl"] for r in rows), 1), "stations": len(rows)}


@app.post("/api/wholesale/refresh")
async def wholesale_refresh():
    async with httpx.AsyncClient(timeout=90) as c:
        r = await wholesale.refresh(S.db, c)
    S.db.provider_status("wholesale", not r["errors"], error="; ".join(r["errors"]) or None,
                         prices=S.db.q1("SELECT COUNT(*) AS n FROM tgp")["n"])
    for k in [k for k in S.cache if k and k[0] in ("wdrift", "rec")]:
        S.cache.pop(k, None)
    return r


@app.get("/api/recommendation")
async def recommendation(request: Request, vehicle_id: Optional[int] = None, tz: Optional[str] = None):
    if vehicle_id is None:
        vs = await S.ll.vehicles()
        if not vs:
            raise HTTPException(404, "no vehicles in LubeLogger")
        vehicle_id = int(vs[0]["id"])
    res = await recommendation_for(vehicle_id, zone_for(request, tz))
    return {**res, "timezone": zone_for(request, tz).key} if isinstance(res, dict) else res


# ---------------------------------------------------------------- Android app
class AppPoint(BaseModel):
    t: str
    lat: float
    lon: float
    speed_kmh: Optional[float] = None
    alt_m: Optional[float] = None
    acc_m: Optional[float] = None


class AppObd(BaseModel):
    t: str
    speed_kmh: Optional[float] = None
    rpm: Optional[float] = None
    fuel_pct: Optional[float] = None
    fuel_litres: Optional[float] = None
    fuel_rate_lph: Optional[float] = None
    maf_gps: Optional[float] = None
    load_pct: Optional[float] = None
    coolant_c: Optional[float] = None
    intake_c: Optional[float] = None
    map_kpa: Optional[float] = None
    odometer: Optional[float] = None
    voltage: Optional[float] = None


class AppUpload(BaseModel):
    device: str
    device_name: Optional[str] = None
    app_version: Optional[str] = None
    vehicle_id: Optional[int] = None
    trip: str
    car: Optional[str] = None             # the Bluetooth name of the head unit that started the trip
    obd: Optional[str] = None             # adapter status: connected | not found | no data ...
    points: list[AppPoint] = []
    samples: list[AppObd] = []
    ended: bool = False


def _app_auth(request: Request) -> None:
    if S.cfg.torque_key and request.headers.get("x-fuelwise-key") != S.cfg.torque_key:
        raise HTTPException(403, "wrong or missing device key (X-Fuelwise-Key)")


def _clean_t(t: str) -> str:
    try:
        dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(400, f"bad time {t!r}")
    if dt.tzinfo is None:
        raise HTTPException(400, "times must include a UTC offset")
    return iso(dt.astimezone(timezone.utc))


@app.get("/api/app/config")
async def app_config(request: Request):
    """What the phone app needs to set itself up."""
    _app_auth(request)
    out = []
    for v in await S.ll.vehicles():
        vid = int(v["id"])
        vs = vsettings(vid)
        out.append({"id": vid, "name": " ".join(str(v.get(k) or "") for k in ("year", "make", "model")).strip(),
                    "plate": v.get("licensePlate") or None, "diesel": bool(v.get("isDiesel")),
                    "tank_litres": vs.get("tank_litres"), "towing": bool(vs.get("towing"))})
    tc = {r["vehicle_id"]: r for r in S.db.q("SELECT * FROM telemetry_config")}
    for v in out:
        c = tc.get(v["id"]) or {}
        v["sensor_capacity_litres"] = c.get("sensor_capacity_litres")
    ll = S.cfg.lubelogger_public_url or S.cfg.lubelogger_url
    if re.match(r"https?://(127\.|localhost)", ll):
        ll = ""                     # only reachable inside the server: the app asks the user instead
    return {"version": fuelwise_pkg.__version__, "vehicles": out, "key_required": bool(S.cfg.torque_key),
            "lubelogger_url": ll}


@app.post("/api/app/upload")
async def app_upload(body: AppUpload, request: Request):
    _app_auth(request)
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", body.device):
        raise HTTPException(400, "bad device id")
    src = f"app:{body.device}"
    vid = body.vehicle_id
    towing, trailer = 0, None
    if vid:
        vs = vsettings(vid)
        towing, trailer = int(bool(vs.get("towing"))), vs.get("trailer_id")
    pts = 0
    for p in body.points:
        if p.acc_m is not None and p.acc_m > 100:
            continue
        S.db.x("""INSERT OR IGNORE INTO drive_points(source, session, vehicle_id, towing, trailer_id, t, lat, lon,
                  speed_kmh, alt_m, acc_m) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
               (src, body.trip, vid, towing, trailer, _clean_t(p.t), p.lat, p.lon, p.speed_kmh, p.alt_m, p.acc_m))
        pts += 1
    obd = 0
    last_pos = (body.points[-1].lat, body.points[-1].lon) if body.points else (None, None)
    for smp in sorted(body.samples, key=lambda s: s.t):
        t = _clean_t(smp.t)
        vals = smp.model_dump(exclude={"t"})
        S.db.x(f"""INSERT OR IGNORE INTO obd_samples(vehicle_id, device, trip, t, {','.join(phoneapp.OBD_COLS)})
                   VALUES (?,?,?,?,{','.join('?' * len(phoneapp.OBD_COLS))})""",
               [vid, body.device, body.trip, t] + [vals[c] for c in phoneapp.OBD_COLS])
        obd += 1
        if vid and (smp.fuel_pct is not None or smp.fuel_litres is not None or smp.odometer is not None):
            cap = capacity_for(vid, tconfig(vid) or {})
            litres = smp.fuel_litres if smp.fuel_litres is not None else (
                cap * smp.fuel_pct / 100 if smp.fuel_pct is not None else None)
            pct = smp.fuel_pct if smp.fuel_pct is not None else (100 * litres / cap if litres is not None and cap else None)
            await ingest_sample(vid, {"fuel_litres": litres, "fuel_pct": pct, "odometer": smp.odometer,
                                      "lat": last_pos[0], "lon": last_pos[1], "speed": smp.speed_kmh},
                                "app", datetime.fromisoformat(t.replace("Z", "+00:00")),
                                feed=(utcnow() - datetime.fromisoformat(t.replace("Z", "+00:00"))).total_seconds() < 1800)
    S.db.x("""INSERT INTO app_devices(device, name, last_seen, last_vehicle, app_version, last_trip, obd)
              VALUES (?,?,?,?,?,?,?) ON CONFLICT(device) DO UPDATE SET name=COALESCE(excluded.name, name),
              last_seen=excluded.last_seen, last_vehicle=COALESCE(excluded.last_vehicle, last_vehicle),
              app_version=excluded.app_version, last_trip=excluded.last_trip, obd=COALESCE(excluded.obd, obd)""",
           (body.device, body.device_name, iso(utcnow()), vid, body.app_version, body.trip, body.obd))
    if body.ended:
        asyncio.create_task(_process_drives_soon())
    return {"ok": True, "points": pts, "samples": obd}


async def _process_drives_soon():
    await asyncio.sleep(tracks.OPEN_DRIVE_WAIT_S + 5)
    try:
        await process_drives()
    except Exception as e:
        log.warning("drive processing after app upload failed: %s", e)


@app.get("/api/app/devices")
def app_devices():
    return S.db.q("SELECT * FROM app_devices ORDER BY last_seen DESC")


# ---------------------------------------------------------------- Home Assistant overview
async def overview(zone: ZoneInfo | None = None) -> dict:
    """Everything the Home Assistant dashboard shows: per-vehicle fuel, petrol/diesel prices near home and
    on today's trips, the price outlook, bills coming up and service reminders."""
    from .geo import bbox_around
    from .planner import load_trips
    zone = zone or ZoneInfo(S.cfg.timezone)
    now = datetime.now(zone)
    today = now.date()
    st = S.db.settings()
    notes: list[str] = []
    vs_all = [v for v in await S.ll.vehicles() if not v.get("isElectric")]
    slugs = hadash.vehicle_slugs(vs_all)
    names = await _vehicle_names()
    vehicles, service = [], []
    for v in vs_all:
        vid = int(v["id"])
        if not vsettings(vid).get("enabled", 1):
            continue
        short = str(v.get("model") or v.get("make") or f"Vehicle {vid}")
        item = {"vehicle_id": vid, "slug": slugs[vid], "short_name": short, "name": names.get(vid, short)}
        try:
            r = await recommendation_for(vid, zone)
            if not r.get("ok"):
                raise RuntimeError(r.get("error") or r.get("headline") or "no plan")
            vv = r["vehicle"]
            item.update(ok=True, level_pct=vv["level_pct"], level_litres=vv["level_litres"],
                        tank_litres=vv["tank_litres"], reserve_litres=vv.get("reserve_litres"),
                        range_km=vv["range_km"], level_source=vv.get("level_basis"), action=r["action"],
                        headline=r["headline"], next_fill=r["fills"][0] if r["fills"] else None,
                        estimated_saving=r.get("estimated_saving"), warnings=r.get("warnings", []))
            odo = vv.get("odometer")
        except Exception as e:
            item.update(ok=False, error=str(e))
            odo = None
        vehicles.append(item)
        try:
            service += hadash.service_items(await S.ll.reminders(vid), short, odo, today, S.cfg.lubelogger_date_format)
        except Exception as e:
            notes.append(f"LubeLogger reminders for {short}: {e}")
    home = S.db.home()
    prices = {}
    if not home:
        notes.append("Set a home location in Fuelwise to get nearby prices.")
    else:
        home_r = float(st.get("home_radius_km") or 8)
        market_r = float(st.get("market_radius_km") or 40)
        max_age = float(st.get("max_price_age_days") or 4)
        trips = load_trips(resolve_trip_rows(S.db.q("SELECT * FROM trips WHERE active=1")), home,
                           float(st.get("road_factor") or 1.25))
        state = home_state_guess()
        for kind, _label, fuel in hadash.PRICE_KINDS:
            near_rows = S.db.stations_in_bbox(bbox_around([home], max(home_r, market_r)), [fuel], max_age)
            route_rows = []
            paths = [t.path for t in trips if t.days(today) and len(t.path) >= 2]
            if paths:
                route_rows = S.db.stations_in_bbox(bbox_around([p for path in paths for p in path], 5), [fuel], max_age)
            ids = [r["id"] for r in near_rows if r.get("state") == state]
            loop = asyncio.get_running_loop()
            drift = await loop.run_in_executor(None, lambda: wholesale_drift([fuel]))
            fc = Forecaster(S.db, zone.key, 8, drift=drift)
            market = (await loop.run_in_executor(None, lambda: fc.build_market(
                f"{state} near home", fuel, ids, drift_key=(state, fuel)))).summary() if ids else None
            ws = await loop.run_in_executor(None, lambda: wholesale_card(fuel, state)) if state else None
            prices[kind] = {"fuel": fuel, "nearby": hadash.nearby_prices(near_rows, home, home_r),
                            "route": hadash.route_prices(route_rows, trips, today, home),
                            "outlook": hadash.outlook(market, ws)}
        if not any(p["nearby"]["count"] for p in prices.values()):
            notes.append(f"No current prices near home{f' ({state})' if state else ''}: enable the price feed "
                         f"for {state or 'your state'} in Fuelwise"
                         + (" (Queensland needs a free Fuel Prices QLD data-consumer token)." if state == "QLD" else "."))
    bills = []
    for b in costs.renewals(S.db, None, today):
        bills.append({"vehicle": names.get(b["vehicle_id"], f"Vehicle {b['vehicle_id']}") if b["vehicle_id"] else "All",
                      "label": b["label"], "due": b["period_end"], "days_left": b["days_left"],
                      "last_cost": b["last_cost"], "vendor": b["vendor"], "status": b["status"]})
    return {"updated": iso(utcnow()), "timezone": zone.key, "vehicles": vehicles, "prices": prices,
            "bills": bills, "service": service, "notes": notes, "url": st.get("public_url") or None}


@app.get("/api/ha/overview")
async def ha_overview(request: Request, tz: Optional[str] = None):
    return await overview(zone_for(request, tz))


@app.get("/api/ha/sensors")
async def ha_sensors_preview(request: Request, tz: Optional[str] = None):
    """What Fuelwise pushes to Home Assistant (entity id, state, attributes)."""
    return [{"entity_id": e, "state": s, "attributes": a} for e, s, a in hadash.sensors(await overview(zone_for(request, tz)))]


async def push_ha_sensors() -> dict:
    sens = hadash.sensors(await overview())
    ok = 0
    for e, s, a in sens:
        await S.ha.set_state(e, s, a)
        ok += 1
    S.cache["ha_sensors"] = (time.time(), {"pushed": ok, "at": iso(utcnow())})
    return {"pushed": ok, "entities": [e for e, _, _ in sens]}


@app.get("/api/ha/dashboard")
async def ha_dashboard(request: Request, tz: Optional[str] = None):
    """A ready-made Home Assistant dashboard view for these sensors (paste into the raw configuration editor)."""
    ov = await overview(zone_for(request, tz))
    return hadash.dashboard_view(ov["vehicles"], ov.get("url") or str(request.base_url).rstrip("/"))


@app.post("/api/ha/push")
async def ha_push_now():
    if not S.ha.configured:
        raise HTTPException(400, "Home Assistant is not configured (FUELWISE_HA_URL / FUELWISE_HA_TOKEN)")
    return await push_ha_sensors()


async def ha_sensors_loop():
    """Keep the Fuelwise sensors in Home Assistant fresh (they also come back within minutes of an HA restart)."""
    await asyncio.sleep(20)
    while True:
        if S.ha.configured and str(S.db.settings().get("ha_sensors", "1")) != "0":
            try:
                await push_ha_sensors()
            except Exception as e:
                log.warning("pushing sensors to Home Assistant failed: %s", e)
        await asyncio.sleep(300)


@app.get("/api/summary")
async def summary(request: Request, tz: Optional[str] = None):
    """Compact output for Home Assistant REST sensors and the LubeLogger widget."""
    out = []
    for v in await S.ll.vehicles():
        vid = int(v["id"])
        vs = vsettings(vid)
        if v.get("isElectric") or not vs.get("enabled", 1):
            continue
        try:
            r = await recommendation_for(vid, zone_for(request, tz))
        except Exception as e:
            out.append({"vehicle_id": vid, "ok": False, "error": str(e)})
            continue
        if not r.get("ok"):
            out.append({"vehicle_id": vid, **r})
            continue
        nxt = r["fills"][0] if r["fills"] else None
        out.append({"vehicle_id": vid, "ok": True, "vehicle": r["vehicle"]["name"], "action": r["action"],
                    "headline": r["headline"], "level_pct": r["vehicle"]["level_pct"],
                    "level_litres": r["vehicle"]["level_litres"], "range_km": r["vehicle"]["range_km"],
                    "towing": r["vehicle"].get("towing"), "towing_factor": r["vehicle"].get("towing_factor"),
                    "next_fill": nxt, "estimated_saving": r["estimated_saving"],
                    "cheapest_now": r["cheapest_now"][:3], "warnings": r["warnings"],
                    "market": r["markets"][0] if r["markets"] else None})
    return JSONResponse(out)
