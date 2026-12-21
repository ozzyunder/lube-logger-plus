"""Configuration: a TOML file holds secrets/infrastructure; everything else lives in the DB (editable in the UI).

Environment variables override the file: FUELWISE_CONFIG, FUELWISE_DB_PATH, FUELWISE_LUBELOGGER_URL,
FUELWISE_NSW_API_KEY, FUELWISE_NSW_API_SECRET, FUELWISE_QLD_TOKEN, ...
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class ProviderCfg:
    enabled: bool = False
    poll_minutes: int = 30
    options: dict = field(default_factory=dict)


@dataclass
class Config:
    db_path: str = "/var/lib/fuelwise/fuelwise.db"
    host: str = "0.0.0.0"
    port: int = 5080
    root_path: str = ""
    cors_origins: list[str] = field(default_factory=lambda: ["*"])
    timezone: str = "Australia/Sydney"
    lubelogger_url: str = "http://127.0.0.1:5000"
    lubelogger_public_url: str = ""   # LubeLogger's address for browsers / the phone app ("" = same as lubelogger_url)
    lubelogger_user: str = ""
    lubelogger_password: str = ""
    lubelogger_date_format: str = "%d/%m/%Y"
    history_days: int = 400
    # Map tiles. Point tile_url at your own tile cache if you have one; browsers fall back to
    # fallback_tile_url if it's unreachable, so maps never go blank.
    tile_url: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    fallback_tile_url: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    tile_attribution: str = "© OpenStreetMap contributors"
    terrain_url: str = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
    fallback_terrain_url: str = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
    # Posted speed limits (OSM maxspeed) as static z12 JSON tiles (see docs/maxspeed-tiles.md); blank = off
    maxspeed_url: str = ""
    source_url: str = "https://github.com/ozzyunder/lube-logger-plus"   # shown in the app (AGPL: users can get the source)
    geocoder_url: str = "https://nominatim.openstreetmap.org"
    contact: str = ""           # sent in the User-Agent to OSM services (their usage policy asks for one)
    # Home Assistant (OBD2 data: read WiCAN/other sensors, publish Torque Pro uploads)
    ha_url: str = ""
    ha_fallback_url: str = ""   # tried when ha_url is unreachable (e.g. the LAN IP)
    ha_token: str = ""
    torque_key: str = ""        # optional shared secret for /api/torque (?key=...)
    # Invoice/receipt reading with a local vision model (Ollama). Blank url = scanning off.
    ai_url: str = ""
    ai_model: str = "qwen2.5vl:7b"
    ai_num_ctx: int = 8192
    ai_keep_alive: str = "2m"
    ai_timeout_s: int = 180
    ai_api: str = "ollama"      # "ollama" (direct) or "scheduler" (OpenAI-style queueing proxy)
    ai_token: str = ""          # scheduler bearer token
    ai_task: str = "fuelwise-invoice"
    # Renewal reminders by email (blank host = email off). Recipients are set in the app.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_tls: str = "starttls"  # starttls | ssl | none
    files_dir: str = ""         # invoices/receipts; default: next to the database
    providers: dict[str, ProviderCfg] = field(default_factory=dict)


def _env(name: str, default=None):
    """FUELWISE_<NAME>; set-but-empty counts as not set (docker .env files list every option)."""
    v = os.environ.get(f"FUELWISE_{name.upper()}")
    return default if v is None or v.strip() == "" else v


def load(path: str | None = None) -> Config:
    path = path or _env("config", "/etc/fuelwise/config.toml")
    raw: dict = {}
    if path and Path(path).exists():
        raw = tomllib.loads(Path(path).read_text())

    srv = raw.get("server", {})
    ll = raw.get("lubelogger", {})
    cfg = Config(
        db_path=_env("db_path", srv.get("db_path", Config.db_path)),
        host=srv.get("host", Config.host),
        port=int(_env("port", srv.get("port", Config.port))),
        root_path=srv.get("root_path", ""),
        cors_origins=srv.get("cors_origins", ["*"]),
        timezone=_env("timezone", srv.get("timezone", Config.timezone)),
        lubelogger_url=_env("lubelogger_url", ll.get("url", Config.lubelogger_url)).rstrip("/"),
        lubelogger_public_url=_env("lubelogger_public_url", ll.get("public_url", "")).rstrip("/"),
        lubelogger_user=_env("lubelogger_user", ll.get("username", "")),
        lubelogger_password=_env("lubelogger_password", ll.get("password", "")),
        lubelogger_date_format=_env("lubelogger_date_format", ll.get("date_format", Config.lubelogger_date_format)),
        history_days=int(srv.get("history_days", 400)),
        tile_url=_env("tile_url", raw.get("maps", {}).get("tile_url", Config.tile_url)),
        fallback_tile_url=_env("fallback_tile_url",
                               raw.get("maps", {}).get("fallback_tile_url", Config.fallback_tile_url)),
        tile_attribution=raw.get("maps", {}).get("attribution", Config.tile_attribution),
        terrain_url=_env("terrain_url", raw.get("maps", {}).get("terrain_url", Config.terrain_url)),
        maxspeed_url=_env("maxspeed_url", raw.get("maps", {}).get("maxspeed_url", Config.maxspeed_url)),
        fallback_terrain_url=_env("fallback_terrain_url",
                                  raw.get("maps", {}).get("fallback_terrain_url", Config.fallback_terrain_url)),
        ha_url=_env("ha_url", raw.get("homeassistant", {}).get("url", "")).rstrip("/"),
        ha_fallback_url=_env("ha_fallback_url", raw.get("homeassistant", {}).get("fallback_url", "")).rstrip("/"),
        ha_token=_env("ha_token", raw.get("homeassistant", {}).get("token", "")),
        torque_key=_env("torque_key", raw.get("torque", {}).get("key", "")),
        ai_url=_env("ai_url", raw.get("ai", {}).get("url", "")).rstrip("/"),
        ai_model=_env("ai_model", raw.get("ai", {}).get("model", Config.ai_model)),
        ai_num_ctx=int(raw.get("ai", {}).get("num_ctx", Config.ai_num_ctx)),
        ai_keep_alive=str(raw.get("ai", {}).get("keep_alive", Config.ai_keep_alive)),
        ai_timeout_s=int(raw.get("ai", {}).get("timeout_s", Config.ai_timeout_s)),
        ai_api=str(_env("ai_api", raw.get("ai", {}).get("api", Config.ai_api))),
        ai_token=_env("ai_token", raw.get("ai", {}).get("token", "")),
        ai_task=str(_env("ai_task", raw.get("ai", {}).get("task", Config.ai_task))),
        smtp_host=_env("smtp_host", raw.get("smtp", {}).get("host", "")),
        smtp_port=int(_env("smtp_port", raw.get("smtp", {}).get("port", Config.smtp_port))),
        smtp_user=_env("smtp_user", raw.get("smtp", {}).get("user", "")),
        smtp_password=_env("smtp_password", raw.get("smtp", {}).get("password", "")),
        smtp_from=_env("smtp_from", raw.get("smtp", {}).get("from", "")),
        smtp_tls=str(_env("smtp_tls", raw.get("smtp", {}).get("tls", Config.smtp_tls))),
        files_dir=_env("files_dir", srv.get("files_dir", "")),
        source_url=_env("source_url", srv.get("source_url", Config.source_url)),
        geocoder_url=_env("geocoder_url", raw.get("maps", {}).get("geocoder_url", Config.geocoder_url)).rstrip("/"),
        contact=_env("contact", srv.get("contact", "")),
    )
    names = set(raw.get("providers", {})) | {"nsw", "qld", "wa"}
    for name in names:
        p = raw.get("providers", {}).get(name, {})
        opts = {k: v for k, v in p.items() if k not in ("enabled", "poll_minutes")}
        for k in set(opts) | {"api_key", "api_secret", "token"}:
            v = _env(f"{name}_{k}")
            if v:
                opts[k] = v
        cfg.providers[name] = ProviderCfg(
            enabled=bool(_env(f"{name}_enabled", p.get("enabled", False)) in (True, "1", "true", "yes")),
            poll_minutes=int(p.get("poll_minutes", 30)),
            options=opts,
        )
    return cfg
