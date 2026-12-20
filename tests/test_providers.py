import json
from pathlib import Path

import pytest

from fuelwise.providers import nsw, qld, wa

FX = Path(__file__).parent / "fixtures"


def test_nsw_parse():
    res = nsw.parse_payload(json.loads((FX / "nsw_prices.json").read_text()))
    ids = {s["id"] for s in res.stations}
    assert ids == {"nsw:1001", "tas:55"}
    st = next(s for s in res.stations if s["id"] == "nsw:1001")
    assert st["postcode"] == "2485" and st["lat"] == -28.18
    fuels = {(p["station_id"], p["fuel"]) for p in res.prices}
    assert fuels == {("nsw:1001", "DL"), ("nsw:1001", "E10"), ("tas:55", "U91")}  # EV dropped
    dl = next(p for p in res.prices if p["fuel"] == "DL")
    assert dl["reported_at"] == "2026-12-17T08:21:00Z"  # feed timestamps are UTC
    tas = next(p for p in res.prices if p["fuel"] == "U91")
    assert tas["reported_at"] == "2026-12-16T17:00:00Z"


@pytest.mark.parametrize("name,code", [
    ("Unleaded", "U91"), ("Diesel", "DL"), ("Premium Diesel", "PDL"), ("e10", "E10"),
    ("Premium Unleaded 95", "P95"), ("Premium Unleaded 98", "P98"), ("LPG", "LPG"),
    ("e85", "E85"), ("OPAL", None), ("Compressed natural gas", None), ("Premium e5", "P95"),
])
def test_qld_fuel_names(name, code):
    assert qld.canonical_fuel(name) == code


def test_qld_parse():
    sites = {"S": [{"S": 61401234, "A": "1 Gympie Rd", "N": "Liberty Kedron", "B": 5, "P": 4031,
                    "Lat": -27.40, "Lng": 153.03}]}
    brands = {"Brands": [{"BrandId": 5, "Name": "Liberty"}]}
    fuels = {"Fuels": [{"FuelId": 3, "Name": "Diesel"}, {"FuelId": 2, "Name": "Unleaded"}, {"FuelId": 21, "Name": "OPAL"}]}
    prices = {"SitePrices": [
        {"SiteId": 61401234, "FuelId": 3, "CollectionMethod": "T", "TransactionDateUtc": "2026-12-16T22:10:00.123", "Price": 1899.0},
        {"SiteId": 61401234, "FuelId": 2, "TransactionDateUtc": "2026-12-16T22:10:00", "Price": 9999.0},
        {"SiteId": 61401234, "FuelId": 21, "TransactionDateUtc": "2026-12-16T22:10:00", "Price": 1500.0},
    ]}
    res = qld.parse(sites, brands, fuels, prices)
    assert res.stations[0]["brand"] == "Liberty" and res.stations[0]["id"] == "qld:61401234"
    assert res.prices == [{"station_id": "qld:61401234", "fuel": "DL", "price": 189.9,
                           "reported_at": "2026-12-16T22:10:00Z"}]


def test_wa_parse():
    st, pr = wa.parse_rss((FX / "wa.xml").read_text(), "DL")
    assert len(st) == 1 and st[0]["brand"] == "Caltex" and pr[0]["price"] == 179.9


def test_wa_rejects_entities():
    with pytest.raises(ValueError):
        wa.parse_rss('<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "b">]><rss/>', "DL")


def test_nsw_local_option():
    res = nsw.parse_payload(json.loads((FX / "nsw_prices.json").read_text()), nsw.SYD)
    assert next(p for p in res.prices if p["fuel"] == "DL")["reported_at"] == "2026-12-16T21:21:00Z"
