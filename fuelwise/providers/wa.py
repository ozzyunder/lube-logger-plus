"""WA FuelWatch RSS (no key). WA prices are fixed for 24 h from 6am and tomorrow's prices are
published at 2:30pm, which the planner uses as a known forecast.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from .base import FetchResult, Provider

URL = "https://www.fuelwatch.wa.gov.au/fuelwatch/fuelWatchRSS"
PRODUCTS = {"U91": 1, "P95": 2, "DL": 4, "LPG": 5, "P98": 6, "E85": 10, "PDL": 11}
PERTH = ZoneInfo("Australia/Perth")


def parse_rss(xml_text: str, fuel: str) -> tuple[list[dict], list[dict]]:
    stations, prices = [], []
    if "<!DOCTYPE" in xml_text[:2000] or "<!ENTITY" in xml_text:
        raise ValueError("refusing XML with DTD/entities")  # no entity expansion from a remote feed
    root = ET.fromstring(xml_text)
    for it in root.iter("item"):
        g = lambda tag: (it.findtext(tag) or "").strip()  # noqa: E731
        name, addr, loc = g("trading-name"), g("address"), g("location")
        sid = "wa:" + (name + "|" + addr).lower().replace(" ", "")
        try:
            lat, lon, price = float(g("latitude")), float(g("longitude")), float(g("price"))
        except ValueError:
            continue
        stations.append({"id": sid, "provider": "wa", "name": name, "brand": g("brand"),
                         "address": f"{addr}, {loc}", "postcode": None, "state": "WA", "lat": lat, "lon": lon})
        prices.append({"station_id": sid, "fuel": fuel, "price": price, "date": g("date")})
    return stations, prices


class WAProvider(Provider):
    name = "wa"
    state = "WA"
    default_poll_minutes = 60

    async def fetch(self, client: httpx.AsyncClient) -> FetchResult:
        res = FetchResult()
        fuels = self.options.get("fuels", ["U91", "DL"])
        regions = self.options.get("regions", [""])  # "" = Perth metro default feed
        now_perth = datetime.now(PERTH)
        tomorrow = (now_perth + timedelta(days=1)).date().isoformat()
        seen = set()
        for fuel in fuels:
            prod = PRODUCTS.get(fuel)
            if not prod:
                continue
            for region in regions:
                days = ["today"] + (["tomorrow"] if now_perth.hour >= 15 else [])
                for day in days:
                    params = {"Product": prod, "Day": day}
                    if region:
                        params["Region"] = region
                    r = await client.get(URL, params=params, headers={"User-Agent": "Mozilla/5.0 fuelwise"})
                    r.raise_for_status()
                    st, pr = parse_rss(r.text, fuel)
                    for s in st:
                        if s["id"] not in seen:
                            seen.add(s["id"])
                            res.stations.append(s)
                    if day == "today":
                        ts = now_perth.replace(hour=6, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
                        for p in pr:
                            res.prices.append({"station_id": p["station_id"], "fuel": fuel, "price": p["price"],
                                               "reported_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ")})
                    else:
                        res.scheduled += [{"station_id": p["station_id"], "fuel": fuel, "day": tomorrow,
                                           "price": p["price"]} for p in pr]
        return res
