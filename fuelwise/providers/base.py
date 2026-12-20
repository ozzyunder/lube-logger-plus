"""Provider interface. A provider turns a state's price feed into normalised stations + prices.

Adding a state = one new module with a Provider subclass registered in providers/__init__.py.
Canonical fuel codes (NSW style): U91 E10 P95 P98 DL PDL LPG E85 B20.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import httpx

from ..db import DB

log = logging.getLogger("fuelwise.providers")

CANONICAL_FUELS = {
    "U91": "Unleaded 91", "E10": "E10", "P95": "Premium 95", "P98": "Premium 98",
    "DL": "Diesel", "PDL": "Premium Diesel", "LPG": "LPG", "E85": "E85", "B20": "Biodiesel 20",
}


@dataclass
class FetchResult:
    stations: list[dict] = field(default_factory=list)   # id, provider, name, brand, address, postcode, state, lat, lon
    prices: list[dict] = field(default_factory=list)     # station_id, fuel, price (c/L), reported_at (ISO UTC)
    scheduled: list[dict] = field(default_factory=list)  # station_id, fuel, day (YYYY-MM-DD), price


class Provider:
    name = "base"
    state = ""
    # Seconds between polls when the config doesn't say otherwise.
    default_poll_minutes = 30

    def __init__(self, options: dict, db: DB):
        self.options = options
        self.db = db

    @property
    def configured(self) -> bool:
        return True

    async def fetch(self, client: httpx.AsyncClient) -> FetchResult:  # pragma: no cover - interface
        raise NotImplementedError

    async def poll(self, client: httpx.AsyncClient) -> dict:
        res = await self.fetch(client)
        if res.stations:
            self.db.upsert_stations(res.stations)
        changed = self.db.record_prices(res.prices)
        if res.scheduled:
            self.db.record_scheduled(res.scheduled)
        counts = {"stations": len(res.stations), "prices": len(res.prices), "changed": changed}
        self.db.provider_status(self.name, True, **counts)
        log.info("%s: %s", self.name, counts)
        return counts
