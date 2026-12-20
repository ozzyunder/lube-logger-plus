"""Queensland Fuel Prices "Direct API" (Informed Sources, fuelpricesqld.com.au).

Auth header: `Authorization: FPDAPI SubscriberToken=<token>`.
Prices are integer tenths of a cent (1899 -> 189.9 c/L); 9999 means "not available".
Site, brand and fuel lists change rarely, so they are refreshed every 24 h; prices every poll.
The same platform runs SA's scheme; reuse this class with base_url/country/region options.
"""
from __future__ import annotations

import time

import httpx

from .base import FetchResult, Provider

DEFAULT_BASE = "https://fppdirectapi-prod.fuelpricesqld.com.au"

NAME_MAP = [  # (substring of the QLD fuel name, lower-case) -> canonical; first match wins
    ("premium diesel", "PDL"), ("diesel", "DL"), ("e10", "E10"), ("e85", "E85"), ("lpg", "LPG"),
    ("premium unleaded 98", "P98"), ("98", "P98"), ("premium unleaded 95", "P95"), ("95", "P95"),
    ("unleaded", "U91"), ("biodiesel", "B20"),
]


def canonical_fuel(name: str) -> str | None:
    n = (name or "").lower()
    if "opal" in n or "cng" in n or "natural gas" in n or "lrp" in n or "adblue" in n:
        return None
    if "premium e5" in n:
        return "P95"
    for key, code in NAME_MAP:
        if key in n:
            return code
    return None


def parse(sites: dict, brands: dict, fuels: dict, prices: dict, state: str = "QLD") -> FetchResult:
    res = FetchResult()
    brand_names = {b.get("BrandId"): b.get("Name") for b in brands.get("Brands", [])}
    fuel_codes = {f.get("FuelId"): canonical_fuel(f.get("Name", "")) for f in fuels.get("Fuels", [])}
    prefix = state.lower()
    for s in sites.get("S", []):
        res.stations.append({
            "id": f"{prefix}:{s.get('S')}", "provider": prefix, "name": s.get("N"),
            "brand": brand_names.get(s.get("B"), str(s.get("B"))), "address": s.get("A"),
            "postcode": str(s.get("P") or "") or None, "state": state,
            "lat": s.get("Lat"), "lon": s.get("Lng"),
        })
    for p in prices.get("SitePrices", []):
        code = fuel_codes.get(p.get("FuelId"))
        raw = p.get("Price")
        if not code or raw is None or raw >= 9999:
            continue
        ts = p.get("TransactionDateUtc")
        if ts and not ts.endswith("Z"):
            ts = ts.split(".")[0] + "Z"
        res.prices.append({"station_id": f"{prefix}:{p.get('SiteId')}", "fuel": code,
                           "price": round(raw / 10.0, 1), "reported_at": ts})
    return res


class QLDProvider(Provider):
    name = "qld"
    state = "QLD"
    default_poll_minutes = 15

    def __init__(self, options, db):
        super().__init__(options, db)
        self._ref: dict | None = None
        self._ref_at = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.options.get("token"))

    def _params(self) -> dict:
        return {"countryId": self.options.get("country_id", 21),
                "geoRegionLevel": self.options.get("geo_region_level", 3),
                "geoRegionId": self.options.get("geo_region_id", 1)}

    async def _get(self, client: httpx.AsyncClient, path: str, params: dict) -> dict:
        base = self.options.get("base_url", DEFAULT_BASE).rstrip("/")
        r = await client.get(base + path, params=params,
                             headers={"Authorization": f"FPDAPI SubscriberToken={self.options['token']}",
                                      "Content-Type": "application/json"})
        r.raise_for_status()
        return r.json()

    async def fetch(self, client: httpx.AsyncClient) -> FetchResult:
        cid = {"countryId": self.options.get("country_id", 21)}
        refresh = self._ref is None or time.time() - self._ref_at > 24 * 3600
        if refresh:
            self._ref = {
                "sites": await self._get(client, "/Subscriber/GetFullSiteDetails", self._params()),
                "brands": await self._get(client, "/Subscriber/GetCountryBrands", cid),
                "fuels": await self._get(client, "/Subscriber/GetCountryFuelTypes", cid),
            }
            self._ref_at = time.time()
        prices = await self._get(client, "/Price/GetSitesPrices", self._params())
        res = parse(self._ref["sites"], self._ref["brands"], self._ref["fuels"], prices, self.state)
        if not refresh:
            res.stations = []  # unchanged; skip the upsert
        return res
