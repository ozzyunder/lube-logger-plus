from fuelwise import config


def test_maps_default_to_public_osm(tmp_path, monkeypatch):
    monkeypatch.delenv("FUELWISE_TILE_URL", raising=False)
    cfg = config.load(str(tmp_path / "missing.toml"))
    assert cfg.tile_url.startswith("https://tile.openstreetmap.org/") and cfg.maxspeed_url == ""
    assert "openstreetmap" in cfg.fallback_tile_url


def test_maps_from_toml_and_env(tmp_path, monkeypatch):
    p = tmp_path / "c.toml"
    p.write_text('[maps]\ntile_url = "https://tiles.example/{z}/{x}/{y}.png"\nfallback_tile_url = ""\n')
    monkeypatch.delenv("FUELWISE_TILE_URL", raising=False)
    cfg = config.load(str(p))
    assert cfg.tile_url == "https://tiles.example/{z}/{x}/{y}.png"
    assert cfg.fallback_tile_url == ""
    monkeypatch.setenv("FUELWISE_TILE_URL", "https://other/{z}/{x}/{y}.png")
    assert config.load(str(p)).tile_url == "https://other/{z}/{x}/{y}.png"


def test_choose_fuel_prefers_premium_within_tolerance():
    from fuelwise.db import choose_fuel, fuel_bonus, fuel_tolerance
    vs = {"fuels": "PDL,DL", "fuel_extra": '{"PDL": 3}'}
    f, b = ["PDL", "DL"], fuel_bonus(vs)
    pick = lambda pdl, dl: choose_fuel([{"fuel": "DL", "price": dl}, {"fuel": "PDL", "price": pdl}], f, b)["fuel"]
    assert pick(229.0, 226.0) == "PDL"      # exactly 3 c dearer: take premium
    assert pick(229.1, 226.0) == "DL"       # more than 3 c: regular
    assert pick(220.0, 226.0) == "PDL"
    assert choose_fuel([{"fuel": "PDL", "price": 229.7}], f, b)["fuel"] == "PDL"   # premium-only station
    assert fuel_tolerance({}) == {"U91": 0.0, "E10": 0.0}
    # legacy % setting still maps to a c/L figure for the first fuel
    assert fuel_bonus({"fuels": "PDL,DL", "fuel_tolerance_pct": 2}) == {"DL": 0.0, "PDL": 4.4}


def test_fuel_ladder_cumulative():
    from fuelwise.db import choose_fuel, fuel_bonus
    # 95 over 98 over 91 over E10 for one car; extras are per step down the list
    vs = {"fuels": "P95,P98,U91,E10", "fuel_extra": '{"P95": 2, "P98": 5, "U91": 1}'}
    b = fuel_bonus(vs)
    assert b == {"E10": 0.0, "U91": 1.0, "P98": 6.0, "P95": 8.0}
    rows = lambda **p: [{"fuel": k, "price": v} for k, v in p.items()]
    f = vs["fuels"].split(",")
    assert choose_fuel(rows(P95=208, P98=208, U91=203, E10=201), f, b)["fuel"] == "P95"   # 95 is 7 c over E10, worth 8
    assert choose_fuel(rows(P98=207, U91=203, E10=201), f, b)["fuel"] == "P98"            # 98 +4 over 91 (<=5)
    assert choose_fuel(rows(P98=209, U91=203, E10=201), f, b)["fuel"] == "E10"            # 98 +6 over 91 and 91 +2 over E10: no
    assert choose_fuel(rows(U91=203, E10=201), f, b)["fuel"] == "E10"                     # 91 +2 > 1
    # another car: E10 preferred over 91 by 3 c
    b2 = fuel_bonus({"fuels": "E10,U91", "fuel_extra": '{"E10": 3}'})
    assert choose_fuel(rows(E10=205, U91=203), ["E10", "U91"], b2)["fuel"] == "E10"


def test_check_fuels_rejects_mixing():
    import pytest
    from fastapi import HTTPException
    from fuelwise.app import check_fuels
    assert check_fuels("pdl, dl", {"PDL": 3, "XX": 9}) == ("PDL,DL", '{"PDL": 3.0}')
    for bad in ("DL,U91", "U91,U91", "U92"):
        with pytest.raises(HTTPException):
            check_fuels(bad, None)


def test_blank_env_values_mean_unset(tmp_path, monkeypatch):
    monkeypatch.setenv("FUELWISE_TILE_URL", "")
    monkeypatch.setenv("FUELWISE_NSW_ENABLED", "true")
    monkeypatch.setenv("FUELWISE_NSW_API_KEY", "k")
    monkeypatch.setenv("FUELWISE_QLD_TOKEN", "")
    cfg = config.load(str(tmp_path / "missing.toml"))
    assert cfg.tile_url.startswith("https://tile.openstreetmap.org/")
    assert cfg.providers["nsw"].enabled and cfg.providers["nsw"].options["api_key"] == "k"
    assert "token" not in cfg.providers["qld"].options
