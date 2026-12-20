"""Live vehicle data (OBD2) from either:

* a cheap Bluetooth ELM327 adapter + Torque Pro on an Android phone, whose
  "web upload" points straight at Fuelwise (/api/torque); Fuelwise then also
  publishes the readings into Home Assistant, or
* a WiCAN (or any adapter/integration) that already puts sensors into Home
  Assistant; Fuelwise reads those entities over HA's REST API.

Either way each reading becomes a telemetry sample. Samples are smoothed (fuel
sloshes while driving), fed to the planner as the current fuel level, used to
detect fill-ups (logged to LubeLogger on request), and to measure consumption.
"""
from __future__ import annotations

import logging
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

log = logging.getLogger("fuelwise.telemetry")

# Torque Pro standard keys (web upload sends k<key>=value)
TQ_FUEL_PCT = "2f"          # Fuel Level (from Engine ECU), %
TQ_SPEED_OBD = "d"          # Speed (OBD), km/h
TQ_LAT, TQ_LON = "ff1006", "ff1005"
TQ_SPEED_GPS = "ff1001"     # km/h
TQ_COOLANT = "5"
TQ_RPM = "c"
TQ_VOLTAGE = "ff1238"       # Voltage (OBD adapter)

SAMPLE_EVERY_S = 30         # store at most one sample per vehicle per this many seconds
SETTLE_WINDOW_MIN = 10      # median of the samples in this window = "settled" level
FILL_MIN_FRACTION = 0.08    # a rise of 8 % of the sensor's capacity (and >= 8 L) is a fill


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


# ---------------------------------------------------------------- Home Assistant
class HomeAssistant:
    """HA REST client. Tries each URL in order (e.g. the HTTPS name, then the LAN IP) and sticks with
    the first one that answers until it stops answering."""

    def __init__(self, url: str | list[str], token: str, timeout: float = 10):
        urls = [url] if isinstance(url, str) else list(url)
        self.urls = [u.rstrip("/") for u in urls if u]
        self.token = token
        self.timeout = timeout
        self.active = self.urls[0] if self.urls else ""

    @property
    def url(self) -> str:
        return self.active

    @property
    def configured(self) -> bool:
        return bool(self.urls and self.token)

    async def _request(self, method: str, path: str, **kw) -> httpx.Response:
        order = [self.active] + [u for u in self.urls if u != self.active]
        last: Exception | None = None
        for base in order:
            try:
                async with httpx.AsyncClient(base_url=base, timeout=self.timeout,
                                             headers={"Authorization": f"Bearer {self.token}"}) as c:
                    r = await c.request(method, path, **kw)
            except httpx.TransportError as e:   # DNS, connect, TLS, timeout: try the next URL
                last = e
                log.info("Home Assistant at %s unreachable (%s), trying next", base, e)
                continue
            self.active = base
            return r
        raise last or httpx.ConnectError("no Home Assistant URL configured")

    async def state(self, entity_id: str) -> dict | None:
        r = await self._request("GET", f"/api/states/{entity_id}")
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    async def states(self) -> list[dict]:
        r = await self._request("GET", "/api/states")
        r.raise_for_status()
        return r.json()

    async def set_state(self, entity_id: str, state: Any, attributes: dict) -> None:
        r = await self._request("POST", f"/api/states/{entity_id}", json={"state": state, "attributes": attributes})
        r.raise_for_status()

    async def gps_see(self, dev_id: str, lat: float, lon: float, name: str) -> None:
        r = await self._request("POST", "/api/services/device_tracker/see",
                                json={"dev_id": dev_id, "gps": [lat, lon], "host_name": name})
        r.raise_for_status()


def ha_fuel(state: dict | None, capacity: float, unit_hint: str | None = None) -> tuple[float | None, float | None]:
    """(litres, percent) from an HA fuel sensor state, using its unit (% or L)."""
    if not state:
        return None, None
    v = num(state.get("state"))
    if v is None:
        return None, None
    unit = (unit_hint or state.get("attributes", {}).get("unit_of_measurement") or "%").strip().lower()
    if unit in ("l", "litre", "litres", "liter", "liters"):
        return v, 100 * v / capacity if capacity else None
    if unit in ("gal", "gallons"):
        litres = v * 3.785
        return litres, 100 * litres / capacity if capacity else None
    return capacity * v / 100, v


def ha_odometer(state: dict | None) -> float | None:
    if not state:
        return None
    v = num(state.get("state"))
    if v is None:
        return None
    unit = (state.get("attributes", {}).get("unit_of_measurement") or "km").lower()
    return v * 1.609344 if unit in ("mi", "miles") else v


def ha_location(state: dict | None) -> tuple[float | None, float | None]:
    if not state:
        return None, None
    a = state.get("attributes", {})
    return num(a.get("latitude")), num(a.get("longitude"))


# ---------------------------------------------------------------- Torque Pro
@dataclass
class TorqueUpload:
    kind: str                     # 'data' | 'names' | 'other'
    values: dict[str, float]      # key -> value (data uploads)
    names: dict[str, dict]        # key -> {name, short, unit} (name uploads)
    time: datetime | None
    session: str | None


def parse_torque(params: dict[str, str]) -> TorqueUpload:
    """Torque Pro web upload: names arrive as userFullName<key>, userShortName<key>, userUnit<key>
    (and default* variants); values as k<key>=<value>. time is epoch milliseconds."""
    values: dict[str, float] = {}
    names: dict[str, dict] = {}
    for k, v in params.items():
        for prefix, field in (("userFullName", "name"), ("userShortName", "short"), ("userUnit", "unit"),
                              ("defaultUnit", "default_unit")):
            if k.startswith(prefix) and len(k) > len(prefix):
                names.setdefault(k[len(prefix):].lower(), {})[field] = v
                break
        else:
            if len(k) > 1 and k[0] == "k" and all(c in "0123456789abcdefABCDEF" for c in k[1:]):
                f = num(v)
                if f is not None:
                    values[k[1:].lower()] = f
    t = None
    if params.get("time"):
        ms = num(params["time"])
        if ms:
            t = datetime.fromtimestamp(ms / 1000, timezone.utc)
    kind = "data" if values else "names" if names else "other"
    return TorqueUpload(kind, values, names, t, params.get("session"))


def torque_sample(up: TorqueUpload, cfg: dict, capacity: float) -> dict:
    """Map a Torque data upload to a telemetry sample using the vehicle's key mapping."""
    v = up.values
    fuel_key = (cfg.get("torque_fuel_key") or TQ_FUEL_PCT).lower().lstrip("k")
    fuel_unit = (cfg.get("fuel_unit") or "%").lower()
    fuel = v.get(fuel_key)
    litres = pct = None
    if fuel is not None:
        if fuel_unit in ("l", "litres", "liters"):
            litres, pct = fuel, (100 * fuel / capacity if capacity else None)
        else:
            pct, litres = fuel, capacity * fuel / 100
    odo_key = (cfg.get("torque_odometer_key") or "").lower().lstrip("k")
    return {"fuel_litres": litres, "fuel_pct": pct, "odometer": v.get(odo_key) if odo_key else None,
            "lat": v.get(TQ_LAT), "lon": v.get(TQ_LON),
            "speed": v.get(TQ_SPEED_OBD, v.get(TQ_SPEED_GPS)),
            "extra": {"coolant_c": v.get(TQ_COOLANT), "rpm": v.get(TQ_RPM), "voltage": v.get(TQ_VOLTAGE)}}


# ---------------------------------------------------------------- analysis
def settled_level(samples: list[dict], now: datetime, window_min: int = SETTLE_WINDOW_MIN) -> float | None:
    """Median fuel litres over the last `window_min` minutes, preferring samples taken while stopped
    (the reading is steadier with the fuel not sloshing)."""
    cut = now - timedelta(minutes=window_min)
    recent = [s for s in samples if s.get("fuel_litres") is not None and parse_ts(s["ts"]) >= cut]
    if not recent:
        return None
    still = [s for s in recent if (s.get("speed") or 0) < 3]
    pool = still if len(still) >= 2 else recent
    return statistics.median(s["fuel_litres"] for s in pool)


def detect_fill(prev_level: float | None, new_level: float | None, capacity: float) -> float | None:
    """Litres added if the settled level rose enough to be a fill-up, else None."""
    if prev_level is None or new_level is None:
        return None
    rise = new_level - prev_level
    return round(rise, 1) if rise >= max(8.0, FILL_MIN_FRACTION * capacity) else None


def measured_consumption(samples: list[dict], fills: list[dict], min_km: float = 80) -> dict | None:
    """L/100km from fuel used between readings with known odometer, skipping spans that contain a fill.
    samples: ascending, with fuel_litres + odometer. Returns {l_100km, km} or None."""
    pts = [s for s in samples if s.get("fuel_litres") is not None and s.get("odometer") is not None]
    if len(pts) < 2:
        return None
    fill_times = sorted(parse_ts(f["ts"]) for f in fills)
    used = km = 0.0
    seg = [pts[0]]
    for p in pts[1:]:
        t0, t1 = parse_ts(seg[-1]["ts"]), parse_ts(p["ts"])
        if any(t0 < ft <= t1 for ft in fill_times) or p["fuel_litres"] > seg[-1]["fuel_litres"] + 5:
            if len(seg) >= 2:
                used += seg[0]["fuel_litres"] - seg[-1]["fuel_litres"]
                km += seg[-1]["odometer"] - seg[0]["odometer"]
            seg = [p]
        else:
            seg.append(p)
    if len(seg) >= 2:
        used += seg[0]["fuel_litres"] - seg[-1]["fuel_litres"]
        km += seg[-1]["odometer"] - seg[0]["odometer"]
    if km < min_km or used <= 0:
        return None
    return {"l_100km": round(100 * used / km, 2), "km": round(km)}
