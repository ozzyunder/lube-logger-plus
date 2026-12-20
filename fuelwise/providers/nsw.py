"""NSW FuelCheck API v2 (api.nsw.gov.au "Fuel API"). Also covers Tasmania via states=TAS.

Auth: OAuth client-credentials token from the API key + secret, then each call sends
`Authorization: Bearer <token>`, `apikey`, `transactionid` and `requesttimestamp` headers.

The free plan is rate-limited (a few thousand calls per month), so we pull everything once
(/fuel/prices) and then only deltas (/fuel/prices/new), with a full refresh every 24 h.
"""
from __future__ import annotations

import base64
import time
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx

from .base import FetchResult, Provider

BASE = "https://api.onegov.nsw.gov.au"
TOKEN_URL = BASE + "/oauth/client_credential/accesstoken?grant_type=client_credentials"
FUEL_MAP = {"E10": "E10", "U91": "U91", "P95": "P95", "P98": "P98", "DL": "DL", "PDL": "PDL",
            "LPG": "LPG", "E85": "E85", "B20": "B20"}
SYD = ZoneInfo("Australia/Sydney")


def parse_nsw_time(s: str | None, tz=timezone.utc) -> str | None:
    """'17/12/2026 08:21:00' -> ISO UTC.
    Observed live (Dec 2026): v2 `lastupdated` values are UTC, not Sydney time (reading them as
    local put the newest updates 11 h in the past and the daily peak at 2am)."""
    if not s:
        return None
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %I:%M:%S %p", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(s.strip(), fmt).replace(tzinfo=tz)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    return None


def parse_payload(data: dict, tz=timezone.utc) -> FetchResult:
    res = FetchResult()
    code_to_id = {}
    for s in data.get("stations") or []:
        code = str(s.get("code") or s.get("stationcode") or "")
        loc = s.get("location") or {}
        state = (s.get("state") or "NSW").upper()
        sid = f"{state.lower()}:{code}"
        code_to_id[code] = sid
        res.stations.append({
            "id": sid, "provider": "nsw", "name": s.get("name"), "brand": s.get("brand"),
            "address": s.get("address"), "postcode": _postcode(s.get("address")), "state": state,
            "lat": _f(loc.get("latitude")), "lon": _f(loc.get("longitude")),
        })
    for p in data.get("prices") or []:
        fuel = FUEL_MAP.get(str(p.get("fueltype", "")).upper())
        code = str(p.get("stationcode") or "")
        if not fuel or not code:
            continue
        state = (p.get("state") or "NSW").upper()
        res.prices.append({
            "station_id": code_to_id.get(code, f"{state.lower()}:{code}"),
            "fuel": fuel, "price": _f(p.get("price")), "reported_at": parse_nsw_time(p.get("lastupdated"), tz),
        })
    return res


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _postcode(addr: str | None) -> str | None:
    if not addr:
        return None
    tail = addr.strip()[-4:]
    return tail if tail.isdigit() else None


class NSWProvider(Provider):
    name = "nsw"
    state = "NSW"
    default_poll_minutes = 30

    def __init__(self, options, db):
        super().__init__(options, db)
        self._token: str | None = None
        self._token_exp = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.options.get("api_key") and self.options.get("api_secret"))

    async def _get_token(self, client: httpx.AsyncClient) -> str:
        if self._token and time.time() < self._token_exp - 300:
            return self._token
        basic = base64.b64encode(f"{self.options['api_key']}:{self.options['api_secret']}".encode()).decode()
        r = await client.get(TOKEN_URL, headers={"Authorization": f"Basic {basic}"})
        r.raise_for_status()
        j = r.json()
        self._token = j["access_token"]
        self._token_exp = time.time() + float(j.get("expires_in", 43199))
        return self._token

    async def _call(self, client: httpx.AsyncClient, path: str, params: dict) -> dict:
        token = await self._get_token(client)
        headers = {
            "Authorization": f"Bearer {token}",
            "apikey": self.options["api_key"],
            "transactionid": str(uuid.uuid4()),
            "requesttimestamp": datetime.now(timezone.utc).strftime("%d/%m/%Y %I:%M:%S %p"),
            "Content-Type": "application/json; charset=utf-8",
        }
        r = await client.get(BASE + path, params=params, headers=headers)
        if r.status_code == 401:  # token revoked early: retry once with a fresh one
            self._token = None
            headers["Authorization"] = f"Bearer {await self._get_token(client)}"
            r = await client.get(BASE + path, params=params, headers=headers)
        r.raise_for_status()
        return r.json()

    async def fetch(self, client: httpx.AsyncClient) -> FetchResult:
        states = self.options.get("states", "NSW|TAS")
        st = self.db.provider_data(self.name)
        full_due = time.time() - st.get("last_full", 0) > 24 * 3600
        path = "/FuelPriceCheck/v2/fuel/prices" if full_due else "/FuelPriceCheck/v2/fuel/prices/new"
        data = await self._call(client, path, {"states": states})
        if full_due:
            st["last_full"] = time.time()
            self.db.set_provider_data(self.name, st)
        tz = SYD if self.options.get("timestamps", "utc").lower() == "local" else timezone.utc
        return parse_payload(data, tz)
