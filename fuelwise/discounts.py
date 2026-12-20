"""Coupon / docket / membership discounts.

A discount applies to a fill if scope matches (brand, a specific station, or any), the fuel matches,
the date is within validity and on an allowed weekday, and the fill is >= min_litres and >= min_spend.

Combining rules: at most one non-stackable discount per fill; any number of stackable ones on top.
Discounts with uses_remaining (coupons/dockets) are "limited": the planner tracks which limited
discounts a plan has used so a single coupon isn't spent twice.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .db import brand_key


@dataclass
class Discount:
    id: int
    name: str
    scope: str
    brand_key: str
    station_id: str | None
    cents_off: float
    percent_off: float
    fixed_off: float
    min_spend: float
    fuels: set[str]
    min_litres: float
    max_litres: float | None
    valid_from: str | None
    valid_until: str | None
    weekdays: set[int]
    uses_remaining: int | None
    stackable: bool

    @property
    def limited(self) -> bool:
        return self.uses_remaining is not None

    @classmethod
    def from_row(cls, r: dict) -> "Discount":
        return cls(
            id=r["id"], name=r["name"], scope=r.get("scope") or "brand", brand_key=brand_key(r.get("brand")),
            station_id=r.get("station_id") or None, cents_off=float(r.get("cents_off") or 0),
            percent_off=float(r.get("percent_off") or 0), fixed_off=float(r.get("fixed_off") or 0),
            min_spend=float(r.get("min_spend") or 0),
            fuels={f.strip().upper() for f in (r.get("fuels") or "").split(",") if f.strip()},
            min_litres=float(r.get("min_litres") or 0),
            max_litres=float(r["max_litres"]) if r.get("max_litres") not in (None, "") else None,
            valid_from=r.get("valid_from") or None, valid_until=r.get("valid_until") or None,
            weekdays={int(d) for d in (r.get("weekdays") or "").split(",") if d.strip().isdigit()},
            uses_remaining=r.get("uses_remaining") if r.get("uses_remaining") not in ("",) else None,
            stackable=bool(r.get("stackable")),
        )

    def eligible(self, station: dict, fuel: str, day: date) -> bool:
        if self.uses_remaining is not None and self.uses_remaining <= 0:
            return False
        if self.scope == "station" and station.get("id") != self.station_id:
            return False
        if self.scope == "brand" and station.get("brand_key", brand_key(station.get("brand"))) != self.brand_key:
            return False
        if self.fuels and fuel not in self.fuels:
            return False
        d = day.isoformat()
        if self.valid_from and d < self.valid_from:
            return False
        if self.valid_until and d > self.valid_until:
            return False
        if self.weekdays and day.weekday() not in self.weekdays:
            return False
        return True

    def saving(self, price_cpl: float, litres: float) -> float:
        """$ saved on a fill of `litres` at `price_cpl`, or 0 if conditions aren't met."""
        if litres < self.min_litres or litres <= 0:
            return 0.0
        if price_cpl * litres / 100 < self.min_spend:
            return 0.0
        covered = min(litres, self.max_litres) if self.max_litres else litres
        s = covered * (self.cents_off + price_cpl * self.percent_off / 100) / 100 + self.fixed_off
        return max(0.0, s)


def best_fill_cost(price_cpl: float, litres: float, discounts: list[Discount],
                   used_limited: frozenset[int] = frozenset()) -> tuple[float, list[Discount]]:
    """Cheapest $ cost for this fill given already-eligible discounts.
    Returns (cost, discounts applied). Considers: none, each single non-stackable,
    plus all stackables added on top (stackables never hurt)."""
    base = price_cpl * litres / 100
    usable = [d for d in discounts if not (d.limited and d.id in used_limited)]
    stack = [d for d in usable if d.stackable]
    solo = [d for d in usable if not d.stackable]
    stack_saving = sum(d.saving(price_cpl, litres) for d in stack)
    stack_used = [d for d in stack if d.saving(price_cpl, litres) > 0]

    best_cost, best_used = base - stack_saving, stack_used
    for d in solo:
        s = d.saving(price_cpl, litres)
        if s <= 0:
            continue
        # Limited coupons are only worth spending if they actually save money; ties prefer unlimited.
        cost = base - s - stack_saving
        if cost < best_cost - 1e-9 or (abs(cost - best_cost) < 1e-9 and not d.limited and best_used and best_used[0].limited):
            best_cost, best_used = cost, [d] + stack_used
    return max(0.0, best_cost), best_used
