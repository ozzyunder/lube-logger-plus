"""Posted speed limits from OpenStreetMap `maxspeed`, read from static tiles (tools/maxspeed/)
(static z12 JSON tiles, see docs/maxspeed-tiles.md).

Lookup snaps a point to the nearest mapped road within ~25 m, preferring roads that run the same
way as the vehicle's heading (so a crossing street or a parallel service road doesn't win).
School zones and other time-dependent limits come from `maxspeed:conditional`."""
from __future__ import annotations

import asyncio
import logging
import math
import re
from collections import OrderedDict
from datetime import datetime

import httpx

log = logging.getLogger("fuelwise.maxspeed")

ZOOM = 12
CELL_DEG = 0.0005          # ~50 m spatial grid inside a tile
IMPLIED = {"AU:urban": 50, "AU:rural": 100, "AU:motorway": 110, "AU:living_street": 10,
           "AU:school": 40, "NZ:urban": 50, "NZ:rural": 100}
DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]


# Australian default limits where a street has no sign: built-up area 50 km/h, shared zones 10 km/h.
UNSIGNED_DEFAULT = {"residential": 50, "living_street": 10}


def parse_limit(v) -> int | None:
    """'60' -> 60, '40 mph' -> 64, 'AU:urban' -> 50; 'none'/'signals'/'walk' -> None."""
    if v is None:
        return None
    s = str(v).strip()
    if s in IMPLIED:
        return IMPLIED[s]
    m = re.match(r"^(\d{1,3})(?:\s*(mph|km/h|kmh|kph))?$", s)
    if not m:
        return None
    n = int(m.group(1))
    return round(n * 1.609) if m.group(2) == "mph" else n


def _in_rule(rule: str, when: datetime) -> bool:
    """Opening-hours subset: 'Mo-Fr 07:00-09:00,14:00-16:00; Sa 08:00-12:00'."""
    for part in rule.split(";"):
        part = part.strip()
        m = re.match(r"^((?:[A-Z][a-z](?:-[A-Z][a-z])?,?)+)?\s*(.*)$", part)
        days, times = (m.group(1) or "Mo-Su"), m.group(2)
        ok_day = False
        for d in days.strip(",").split(","):
            if "-" in d:
                a, b = DAYS.index(d[:2]), DAYS.index(d[3:5])
                rng = list(range(a, b + 1)) if a <= b else list(range(a, 7)) + list(range(0, b + 1))
            else:
                rng = [DAYS.index(d[:2])] if d[:2] in DAYS else []
            ok_day = ok_day or when.weekday() in rng
        if not ok_day:
            continue
        hm = when.hour * 60 + when.minute
        for t in re.findall(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", times):
            a, b = int(t[0]) * 60 + int(t[1]), int(t[2]) * 60 + int(t[3])
            if a <= hm < b:
                return True
    return False


def conditional_limit(cond: str | None, when: datetime | None) -> int | None:
    """'40 @ (Mo-Fr 07:00-09:00,14:00-16:00)' -> 40 while it applies (school holidays aren't known)."""
    if not cond or when is None:
        return None
    for m in re.finditer(r"(\S+)\s*@\s*\(([^)]*)\)", cond):
        lim = parse_limit(m.group(1))
        try:
            if lim and _in_rule(m.group(2), when):
                return lim
        except (ValueError, IndexError):
            continue
    return None


def tile_of(lat: float, lon: float, z: int = ZOOM) -> tuple[int, int]:
    n = 1 << z
    lat = max(-85.0511, min(85.0511, lat))
    return int((lon + 180) / 360 * n), int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)


class Tile:
    """Road segments of one tile with a coarse grid index."""

    def __init__(self, data: dict | None):
        self.ways = []
        self.grid: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for w in (data or {}).get("ways", []):
            wid, hw, ms, extra, pts = w
            fwd, bwd = parse_limit(extra.get("fwd")), parse_limit(extra.get("bwd"))
            lim = parse_limit(ms)
            info = {"id": wid, "highway": hw, "limit": lim if lim is not None else (min(x for x in (fwd, bwd) if x) if (fwd or bwd) else None),
                    "fwd": fwd, "bwd": bwd, "cond": extra.get("cond"), "name": extra.get("name") or extra.get("ref"),
                    "raw": ms, "oneway": extra.get("oneway") in ("yes", "1", "true", "-1")}
            wi = len(self.ways)
            self.ways.append((info, pts))
            for si in range(len(pts) - 1):
                a, b = pts[si], pts[si + 1]
                for cy in range(int(min(a[0], b[0]) / CELL_DEG) - 1, int(max(a[0], b[0]) / CELL_DEG) + 2):
                    for cx in range(int(min(a[1], b[1]) / CELL_DEG) - 1, int(max(a[1], b[1]) / CELL_DEG) + 2):
                        self.grid.setdefault((cy, cx), []).append((wi, si))

    def nearest(self, lat: float, lon: float, heading: float | None, max_m: float):
        kx, ky = 111320.0 * math.cos(math.radians(lat)), 110540.0
        best = None
        seen = set()
        cy, cx = int(lat / CELL_DEG), int(lon / CELL_DEG)
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for wi, si in self.grid.get((cy + dy, cx + dx), ()):
                    if (wi, si) in seen:
                        continue
                    seen.add((wi, si))
                    info, pts = self.ways[wi]
                    a, b = pts[si], pts[si + 1]
                    ax, ay = (a[1] - lon) * kx, (a[0] - lat) * ky
                    bx, by = (b[1] - lon) * kx, (b[0] - lat) * ky
                    vx, vy = bx - ax, by - ay
                    L2 = vx * vx + vy * vy or 1e-9
                    t = max(0.0, min(1.0, -(ax * vx + ay * vy) / L2))
                    d = math.hypot(ax + t * vx, ay + t * vy)
                    if d > max_m:
                        continue
                    seg_brg = (math.degrees(math.atan2(vx, vy)) + 360) % 360
                    forward = True
                    pen = 0.0
                    if heading is not None:
                        diff = abs((heading - seg_brg + 180) % 360 - 180)
                        forward = diff <= 90
                        along = min(diff, 180 - diff)      # either direction of a two-way road
                        pen = along / 90 * 20              # up to 20 m penalty for crossing roads
                    score = d + pen
                    if best is None or score < best[0]:
                        best = (score, d, info, forward)
        return best


class MaxSpeed:
    def __init__(self, url: str, cache_tiles: int = 96, timeout: float = 20):
        self.url = url
        self.tiles: OrderedDict[tuple[int, int], Tile] = OrderedDict()
        self.cache_tiles = cache_tiles
        self.timeout = timeout
        self.failed: dict[tuple[int, int], float] = {}
        self.lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(self.url)

    async def tile(self, x: int, y: int, client: httpx.AsyncClient | None = None) -> Tile | None:
        key = (x, y)
        if key in self.tiles:
            self.tiles.move_to_end(key)
            return self.tiles[key]
        if self.failed.get(key, 0) > asyncio.get_running_loop().time() - 300:
            return None
        own = client is None
        c = client or httpx.AsyncClient(timeout=self.timeout)
        try:
            r = await c.get(self.url.format(z=ZOOM, x=x, y=y))
            if r.status_code == 404:
                t = Tile(None)
            else:
                r.raise_for_status()
                t = await asyncio.get_running_loop().run_in_executor(None, lambda: Tile(r.json()))
        except (httpx.HTTPError, ValueError) as e:
            log.info("maxspeed tile %s/%s unavailable: %s", x, y, e)
            self.failed[key] = asyncio.get_running_loop().time()
            return None
        finally:
            if own:
                await c.aclose()
        self.tiles[key] = t
        while len(self.tiles) > self.cache_tiles:
            self.tiles.popitem(last=False)
        return t

    async def lookup(self, lat: float, lon: float, heading: float | None = None, when: datetime | None = None,
                     max_m: float = 25.0) -> dict | None:
        t = await self.tile(*tile_of(lat, lon))
        if t is None:
            return None
        return self._answer(t.nearest(lat, lon, heading, max_m), when)

    @staticmethod
    def _answer(best, when):
        if not best:
            return {"limit": None, "matched": False}
        _, d, info, forward = best
        lim = info["fwd"] if forward and info["fwd"] else info["bwd"] if not forward and info["bwd"] else info["limit"]
        implied = False
        if lim is None and info["highway"] in UNSIGNED_DEFAULT:
            lim, implied = UNSIGNED_DEFAULT[info["highway"]], True     # untagged local streets: the urban default
        now_lim = conditional_limit(info["cond"], when)
        return {"limit": lim, "now": now_lim or lim, "conditional": info["cond"], "road": info["name"],
                "highway": info["highway"], "way": info["id"], "off_m": round(d, 1), "matched": True, "implied": implied}

    async def along(self, pts: list[tuple[float, float, float]], when: datetime | None = None,
                    step_m: float = 50.0) -> list[list]:
        """pts: [(km, lat, lon), ...] along a route. Returns runs [[km_from, limit|None, conditional|None], ...]."""
        if not pts:
            return []
        need = sorted({tile_of(la, lo) for _, la, lo in pts})
        async with httpx.AsyncClient(timeout=self.timeout) as c:
            sem = asyncio.Semaphore(6)

            async def get(k):
                async with sem:
                    return k, await self.tile(*k, client=c)
            got = dict(await asyncio.gather(*(get(k) for k in need)))
        runs: list[list] = []
        last_km = -1e9
        for i, (km, la, lo) in enumerate(pts):
            if (km - last_km) * 1000 < step_m and i != len(pts) - 1:
                continue
            last_km = km
            j = min(i + 1, len(pts) - 1)
            k = max(0, i - 1)
            dlat, dlon = pts[j][1] - pts[k][1], (pts[j][2] - pts[k][2]) * math.cos(math.radians(la))
            hd = (math.degrees(math.atan2(dlon, dlat)) + 360) % 360 if (dlat or dlon) else None
            t = got.get(tile_of(la, lo))
            a = self._answer(t.nearest(la, lo, hd, 25.0), when) if t else None
            lim, cond = (a or {}).get("limit"), (a or {}).get("conditional")
            if runs and runs[-1][1] == lim and runs[-1][2] == cond:
                continue
            runs.append([round(km, 3), lim, cond])
        return runs
