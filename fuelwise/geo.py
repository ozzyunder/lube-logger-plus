"""Small geometry helpers (no external deps)."""
from __future__ import annotations

import math
from typing import Iterable, Sequence

EARTH_KM = 6371.0088


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_KM * math.asin(min(1.0, math.sqrt(a)))


def _project(lat: float, lon: float, lat0: float) -> tuple[float, float]:
    x = math.radians(lon) * EARTH_KM * math.cos(math.radians(lat0))
    y = math.radians(lat) * EARTH_KM
    return x, y


def point_segment_km(p, a, b) -> float:
    lat0 = (a[0] + b[0] + p[0]) / 3
    px, py = _project(p[0], p[1], lat0)
    ax, ay = _project(a[0], a[1], lat0)
    bx, by = _project(b[0], b[1], lat0)
    dx, dy = bx - ax, by - ay
    seg2 = dx * dx + dy * dy
    if seg2 == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def point_polyline_km(p, line: Sequence[tuple[float, float]]) -> float:
    if not line:
        return float("inf")
    if len(line) == 1:
        return haversine_km(p[0], p[1], line[0][0], line[0][1])
    return min(point_segment_km(p, line[i], line[i + 1]) for i in range(len(line) - 1))


def polyline_length_km(line: Iterable[tuple[float, float]]) -> float:
    pts = list(line)
    return sum(haversine_km(*pts[i], *pts[i + 1]) for i in range(len(pts) - 1))


def bbox_around(line: Sequence[tuple[float, float]], pad_km: float) -> tuple[float, float, float, float]:
    """(min_lat, max_lat, min_lon, max_lon) padded by pad_km, for cheap SQL prefiltering."""
    lats = [p[0] for p in line]
    lons = [p[1] for p in line]
    dlat = pad_km / 111.0
    mid = (min(lats) + max(lats)) / 2
    dlon = pad_km / (111.0 * max(0.1, math.cos(math.radians(mid))))
    return min(lats) - dlat, max(lats) + dlat, min(lons) - dlon, max(lons) + dlon


def locate_on_polyline(p, line: Sequence[tuple[float, float]]) -> tuple[float, float]:
    """(distance from the line km, distance along the line km) for the nearest point on `line`."""
    if len(line) < 2:
        return (haversine_km(p[0], p[1], line[0][0], line[0][1]) if line else float("inf")), 0.0
    best = (float("inf"), 0.0)
    along = 0.0
    for i in range(len(line) - 1):
        a, b = line[i], line[i + 1]
        lat0 = (a[0] + b[0] + p[0]) / 3
        px, py = _project(p[0], p[1], lat0)
        ax, ay = _project(a[0], a[1], lat0)
        bx, by = _project(b[0], b[1], lat0)
        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        t = 0.0 if seg2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
        d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
        seg_len = math.sqrt(seg2)
        if d < best[0]:
            best = (d, along + t * seg_len)
        along += seg_len
    return best


def simplify(line: Sequence[tuple[float, float]], tol_km: float = 0.1) -> list[tuple[float, float]]:
    """Douglas-Peucker simplification (keeps road geometry small enough to store and scan)."""
    pts = list(line)
    if len(pts) < 3:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        i, j = stack.pop()
        dmax, idx = 0.0, None
        for k in range(i + 1, j):
            d = point_segment_km(pts[k], pts[i], pts[j])
            if d > dmax:
                dmax, idx = d, k
        if idx is not None and dmax > tol_km:
            keep[idx] = True
            stack += [(i, idx), (idx, j)]
    return [p for p, k in zip(pts, keep) if k]
