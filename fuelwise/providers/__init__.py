from .base import CANONICAL_FUELS, FetchResult, Provider
from .nsw import NSWProvider
from .qld import QLDProvider
from .wa import WAProvider

# To add a state: write a Provider subclass and register it here.
REGISTRY: dict[str, type[Provider]] = {
    "nsw": NSWProvider,   # NSW + TAS
    "qld": QLDProvider,   # also usable for SA (same Informed Sources platform) via base_url
    "wa": WAProvider,
}

__all__ = ["CANONICAL_FUELS", "FetchResult", "Provider", "REGISTRY"]
