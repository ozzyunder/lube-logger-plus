"""Ground height from Terrarium elevation tiles (terrain_url, e.g. a caching proxy, at
/terrain/{z}/{x}/{y}.png, falling back to the public AWS Open Data copy).

Terrarium encoding: metres = R*256 + G + B/256 - 32768. Tiles are decoded with the standard
library only (zlib + PNG row filters) and kept in a small in-memory cache.
"""
from __future__ import annotations

import asyncio
import logging
import math
import struct
import zlib
from array import array
from collections import OrderedDict

import httpx

from . import user_agent

log = logging.getLogger("fuelwise.elevation")

ZOOM = 12                       # ~30 m per pixel in southern Australia
MAX_TILES = 600                 # in memory: ~130 KB each
MAX_PNG = 2 * 1024 * 1024
_cache: "OrderedDict[tuple[int, int, int], array | None]" = OrderedDict()
_lock = asyncio.Lock()


def decode_png_rgb(data: bytes) -> tuple[int, int, int, bytearray]:
    """(width, height, bytes per pixel, pixel bytes) for an 8-bit RGB/RGBA non-interlaced PNG."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos, idat = 8, []
    w = h = bpp = 0
    while pos + 8 <= len(data):
        ln, typ = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if typ == b"IHDR":
            w, h, depth, ctype, _comp, _filt, interlace = struct.unpack(">IIBBBBB", body[:13])
            if depth != 8 or ctype not in (2, 6) or interlace:
                raise ValueError(f"unsupported PNG (depth {depth}, colour type {ctype}, interlace {interlace})")
            if w > 1024 or h > 1024:
                raise ValueError("PNG too large")
            bpp = 3 if ctype == 2 else 4
        elif typ == b"IDAT":
            idat.append(body)
        elif typ == b"IEND":
            break
    if not bpp:
        raise ValueError("PNG without header")
    stride = w * bpp
    d = zlib.decompressobj()
    raw = d.decompress(b"".join(idat), h * (stride + 1) + 1)
    if len(raw) < h * (stride + 1):
        raise ValueError("truncated PNG data")
    out = bytearray(h * stride)
    prev = bytearray(stride)
    i = 0
    for y in range(h):
        f = raw[i]
        line = bytearray(raw[i + 1:i + 1 + stride])
        i += 1 + stride
        if f == 1:
            for x in range(bpp, stride):
                line[x] = (line[x] + line[x - bpp]) & 255
        elif f == 2:
            line = bytearray((a + b) & 255 for a, b in zip(line, prev))
        elif f == 3:
            for x in range(stride):
                line[x] = (line[x] + (((line[x - bpp] if x >= bpp else 0) + prev[x]) >> 1)) & 255
        elif f == 4:
            for x in range(stride):
                a = line[x - bpp] if x >= bpp else 0
                b = prev[x]
                c = prev[x - bpp] if x >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[x] = (line[x] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        elif f != 0:
            raise ValueError(f"bad PNG filter {f}")
        out[y * stride:(y + 1) * stride] = line
        prev = line
    return w, h, bpp, out


def terrarium_heights(data: bytes) -> array:
    """256x256 heights in whole metres (int16) from a Terrarium tile."""
    w, h, bpp, px = decode_png_rgb(data)
    if (w, h) != (256, 256):
        raise ValueError("terrain tile is not 256x256")
    hs = array("h", bytes(2 * w * h))
    for j in range(w * h):
        o = j * bpp
        v = px[o] * 256 + px[o + 1] + px[o + 2] / 256 - 32768
        hs[j] = max(-500, min(9000, int(round(v))))
    return hs


def tile_xy(lat: float, lon: float, z: int = ZOOM) -> tuple[float, float]:
    """Fractional tile coordinates."""
    n = 2 ** z
    x = (lon + 180) / 360 * n
    lr = math.radians(lat)
    y = (1 - math.log(math.tan(lr) + 1 / math.cos(lr)) / math.pi) / 2 * n
    return x, y


async def _tile(client: httpx.AsyncClient, urls: list[str], z: int, x: int, y: int) -> array | None:
    key = (z, x, y)
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key]
    hs = None
    for u in urls:
        try:
            r = await client.get(u.format(z=z, x=x, y=y))
            if r.status_code == 200 and len(r.content) <= MAX_PNG:
                hs = await asyncio.get_running_loop().run_in_executor(None, terrarium_heights, r.content)
                break
        except Exception as e:     # try the next URL
            log.info("terrain tile %s/%s/%s from %s failed: %s", z, x, y, u, e)
    if hs is not None:      # don't remember failures: the tile server may be back next time
        _cache[key] = hs
    while len(_cache) > MAX_TILES:
        _cache.popitem(last=False)
    return hs


async def heights(points: list[tuple[float, float]], urls: list[str], z: int = ZOOM,
                  concurrency: int = 8) -> list[float | None]:
    """Ground height (m) at each (lat, lon), bilinear between pixels; None where unavailable."""
    pos = [tile_xy(lat, lon, z) for lat, lon in points]
    need = sorted({(int(px), int(py)) for px, py in pos})
    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(timeout=20, headers={"User-Agent": user_agent()},
                                 follow_redirects=True) as c:
        async def one(t):
            async with sem:
                return t, await _tile(c, urls, z, t[0], t[1])
        tiles = dict(await asyncio.gather(*(one(t) for t in need)))
    out: list[float | None] = []
    for px, py in pos:
        tx, ty = int(px), int(py)
        hs = tiles.get((tx, ty))
        if hs is None:
            out.append(None)
            continue
        fx, fy = (px - tx) * 256 - 0.5, (py - ty) * 256 - 0.5
        x0, y0 = max(0, min(255, int(math.floor(fx)))), max(0, min(255, int(math.floor(fy))))
        x1, y1 = min(255, x0 + 1), min(255, y0 + 1)
        ax, ay = max(0.0, min(1.0, fx - x0)), max(0.0, min(1.0, fy - y0))
        v = (hs[y0 * 256 + x0] * (1 - ax) * (1 - ay) + hs[y0 * 256 + x1] * ax * (1 - ay) +
             hs[y1 * 256 + x0] * (1 - ax) * ay + hs[y1 * 256 + x1] * ax * ay)
        out.append(v)
    return out
