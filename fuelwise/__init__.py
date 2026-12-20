"""Fuelwise: refuelling planner, navigator and running costs for LubeLogger."""
__version__ = "1.0.0"

# Set from the config at startup (configure()); used for every outgoing request so public services
# (OpenStreetMap, OSRM, ...) can tell who is calling, as their usage policies ask.
_ua = f"fuelwise/{__version__}"
geocoder_url = "https://nominatim.openstreetmap.org"


def configure(source_url: str = "", contact: str = "", geocoder: str = "") -> None:
    global _ua, geocoder_url
    extra = "; ".join(x for x in (f"+{source_url}" if source_url else "", contact) if x)
    _ua = f"fuelwise/{__version__}" + (f" ({extra})" if extra else "")
    if geocoder:
        geocoder_url = geocoder.rstrip("/")


def user_agent() -> str:
    return _ua
