"""Small brand logos for station lists: the brand's site icon, fetched once and kept on disk; brands
without a known site get a generated initials badge (so the list never shows a broken image)."""
from __future__ import annotations

import hashlib
import html
import logging
import re
import time
from pathlib import Path

import httpx

from . import user_agent

log = logging.getLogger("fuelwise.logos")

# brand name (lower case) starting with / containing a key -> the brand's website. First match wins,
# so specific names ("ampol foodary", "lowes petroleum bp") come before generic ones.
BRAND_SITES: list[tuple[str, str]] = [
    ("7-eleven", "7eleven.com.au"), ("7 eleven", "7eleven.com.au"),
    ("eg ampol", "ampol.com.au"), ("ampol", "ampol.com.au"), ("ebm ampol", "ampol.com.au"), ("caltex", "ampol.com.au"),
    ("lowes petroleum bp", "www.bp.com"), ("bp", "www.bp.com"),
    ("shell", "shell.com.au"), ("coles express", "shell.com.au"), ("reddy express", "reddyexpress.com.au"),
    ("mobil", "mobil.com.au"), ("united", "unitedpetroleum.com.au"), ("liberty", "libertyoil.com.au"),
    ("metro", "metropetroleum.com.au"), ("pearl energy", "pearlenergy.com.au"), ("speedway", "speedwaypetroleum.com.au"),
    ("nrma", "mynrma.com.au"), ("budget", "budgetpetrol.com.au"), ("costco", "costco.com.au"),
    ("puma", "pumaenergy.com"), ("u-go", "ugo.com.au"), ("ugo", "ugo.com.au"), ("freedom fuels", "freedomfuels.com.au"),
    ("apco", "apco.com.au"), ("tas petroleum", "taspetroleum.com.au"), ("astron", "astronenergy.com.au"),
    ("lowes", "lowes.com.au"), ("westside", "westsidepetroleum.com.au"), ("woolworths", "woolworths.com.au"),
    ("tesla", "tesla.com"), ("agl", "agl.com.au"), ("chargefox", "chargefox.com"), ("evie", "goevie.com.au"),
    ("jolt", "jolt.co"), ("chargepoint", "chargepoint.com"), ("exploren", "exploren.com.au"), ("everty", "everty.com.au"),
]
NEG_TTL = 7 * 86400


def site_for(brand: str) -> str | None:
    b = (brand or "").strip().lower()
    for key, site in BRAND_SITES:
        if b == key or b.startswith(key + " ") or b.startswith(key) and not b[len(key):len(key) + 1].isalnum():
            return site
    return None


def initials(brand: str) -> str:
    words = [w for w in re.split(r"[^A-Za-z0-9]+", brand or "") if w]
    if not words:
        return "?"
    if len(words) == 1:
        return words[0][:2].upper() if not words[0][0].isdigit() else words[0][:2]
    return (words[0][0] + words[1][0]).upper()


def badge_svg(brand: str) -> bytes:
    h = int(hashlib.sha1((brand or "").lower().encode()).hexdigest()[:6], 16) % 360
    t = html.escape(initials(brand))
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="7" '
            f'fill="hsl({h},45%,42%)"/><text x="16" y="21" font-family="system-ui,sans-serif" font-size="13" '
            f'font-weight="700" fill="#fff" text-anchor="middle">{t}</text></svg>').encode()


class Logos:
    def __init__(self, cache_dir: Path):
        self.dir = cache_dir
        self.dir.mkdir(parents=True, exist_ok=True)

    async def get(self, brand: str) -> tuple[bytes, str]:
        site = site_for(brand)
        if not site:
            return badge_svg(brand), "image/svg+xml"
        f, neg = self.dir / f"{site}.png", self.dir / f"{site}.none"
        if f.is_file() and f.stat().st_size > 0:
            return f.read_bytes(), "image/png"
        if neg.is_file() and time.time() - neg.stat().st_mtime < NEG_TTL:
            return badge_svg(brand), "image/svg+xml"
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=True,
                                         headers={"User-Agent": user_agent()}) as c:
                r = await c.get("https://www.google.com/s2/favicons", params={"domain": site, "sz": 64})
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/") and len(r.content) > 100:
                f.write_bytes(r.content)
                return r.content, r.headers["content-type"].split(";")[0]
            neg.touch()
        except httpx.HTTPError as e:
            log.info("logo for %s failed: %s", site, e)     # try again next time
        return badge_svg(brand), "image/svg+xml"
