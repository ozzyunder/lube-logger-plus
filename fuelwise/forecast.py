"""Price forecasting from our own collected history.

Petrol prices in the big east-coast cities move in retailer-driven *cycles*: a sharp jump
("restoration") followed by a slow decline over 1-6 weeks. Diesel cycles far less.
For each market (stations of one state near home) we build a daily median series, look for
troughs, and if the series is cyclic we project the average cycle shape forward from where we
are now. Without a cycle we fall back to a day-of-week effect plus a damped trend.
Station prices = market forecast + that station's usual offset from the median.
"""
from __future__ import annotations

import bisect
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .db import DB


@dataclass
class MarketModel:
    key: str
    fuel: str
    days: list[date] = field(default_factory=list)
    median: list[float] = field(default_factory=list)
    forecast: list[float] = field(default_factory=list)   # index 0 = today
    kind: str = "flat"                                    # 'cycle' | 'weekday' | 'flat'
    confidence: str = "low"
    period_days: float | None = None
    amplitude: float | None = None
    days_since_trough: int | None = None
    next_rise_in_days: int | None = None
    station_offsets: dict[str, float] = field(default_factory=dict)
    note: str = ""
    wholesale_drift: float | None = None

    def summary(self) -> dict:
        d = {"market": self.key, "fuel": self.fuel, "model": self.kind, "confidence": self.confidence,
             "history_days": len(self.median), "note": self.note,
             "today_median": round(self.median[-1], 1) if self.median else None,
             "forecast_median": [round(x, 1) for x in self.forecast],
             "wholesale_drift_7d": self.wholesale_drift}
        if self.kind == "cycle":
            d.update(period_days=round(self.period_days, 1), amplitude=round(self.amplitude, 1),
                     days_since_trough=self.days_since_trough, next_rise_in_days=self.next_rise_in_days)
        return d


def daily_matrix(rows: list[dict], days: list[date], tz: ZoneInfo, hour: int = 12) -> dict[str, list[float | None]]:
    """Last-observation-carried-forward price per station at `hour` local time each day."""
    by_station: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for r in rows:
        by_station[r["station_id"]].append((r["ts"], r["price"]))
    cutoffs = [datetime.combine(d, time(hour), tz).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
               for d in days]
    out = {}
    for sid, obs in by_station.items():
        obs.sort()
        ts_list = [o[0] for o in obs]
        series = []
        for c in cutoffs:
            i = bisect.bisect_right(ts_list, c) - 1
            series.append(obs[i][1] if i >= 0 else None)
        out[sid] = series
    return out


def find_troughs(s: list[float], min_amp: float = 4.0, window: int = 3) -> list[int]:
    troughs = []
    n = len(s)
    for i in range(1, n - 1):
        lo, hi = max(0, i - window), min(n, i + window + 1)
        if s[i] != min(s[lo:hi]):
            continue
        after = s[i + 1:min(n, i + 9)]
        before = s[max(0, i - 15):i]
        if not after or max(after) - s[i] < min_amp:
            continue
        if before and max(before) - s[i] < min_amp / 2:
            continue
        if troughs and i - troughs[-1] < 4:
            if s[i] < s[troughs[-1]]:
                troughs[-1] = i
            continue
        troughs.append(i)
    return troughs


def model_series(median: list[float], horizon: int, first_day: date) -> dict:
    """Returns dict(kind, forecast, ...) for a daily median series ending today."""
    n = len(median)
    cur = median[-1] if median else 0.0
    flat = {"kind": "flat", "forecast": [cur] * horizon, "confidence": "low",
            "note": "not enough history yet; assuming prices stay where they are"}
    if n < 14:
        return flat

    troughs = find_troughs(median)
    if len(troughs) >= 2:
        gaps = [b - a for a, b in zip(troughs, troughs[1:])]
        period = statistics.median(gaps)
        regularity = 1 - (statistics.pstdev(gaps) / statistics.mean(gaps)) if len(gaps) > 1 else 0.5
        # Average shape: price above the trough, by days since trough.
        prof_vals: dict[int, list[float]] = defaultdict(list)
        amps = []
        for a, b in zip(troughs, troughs[1:]):
            amps.append(max(median[a:b]) - median[a])
            for t in range(0, b - a):
                prof_vals[t].append(median[a + t] - median[a])
        last = troughs[-1]
        for t in range(0, n - last):
            prof_vals[t].append(median[last + t] - median[last])
        P = max(1, int(round(period)))
        profile = [statistics.mean(prof_vals[t]) if prof_vals.get(t) else 0.0 for t in range(P)]
        t0 = n - 1 - last
        base_trough = median[last]
        fc = []
        for k in range(horizon):
            t = t0 + k
            if t < P:
                fc.append(base_trough + profile[t])
            else:  # a new cycle: assume the next trough sits at the recent average trough level
                avg_trough = statistics.mean(median[i] for i in troughs[-3:])
                fc.append(avg_trough + profile[t % P])
        shift = cur - fc[0]  # anchor today's forecast to today's actual median
        fc = [cur] + [f + shift * (0.5 ** k) for k, f in enumerate(fc) if k > 0]
        rise = next((k for k in range(1, horizon) if fc[k] - fc[k - 1] > max(2.0, statistics.median(amps) / 3)), None)
        n_cycles = len(gaps)
        conf = "high" if n_cycles >= 3 and regularity > 0.7 else "medium" if n_cycles >= 2 or regularity > 0.6 else "low"
        return {"kind": "cycle", "forecast": fc, "confidence": conf, "period": period,
                "amplitude": statistics.median(amps), "days_since_trough": t0, "next_rise": rise,
                "note": f"{n_cycles} past cycles, ~{period:.0f} day period, ~{statistics.median(amps):.0f} c/L swing"}

    if n >= 28:
        # Day-of-week effect relative to a centred 7-day mean.
        eff: dict[int, list[float]] = defaultdict(list)
        for i in range(3, n - 3):
            eff[(first_day + timedelta(days=i)).weekday()].append(median[i] - statistics.mean(median[i - 3:i + 4]))
        w = {d: statistics.mean(v) if v else 0.0 for d, v in eff.items()}
        # Damped linear trend over the last 14 days.
        ys = median[-14:]
        xs = list(range(len(ys)))
        mx, my = statistics.mean(xs), statistics.mean(ys)
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sum((x - mx) ** 2 for x in xs) or 1)
        today_wd = (first_day + timedelta(days=n - 1)).weekday()
        fc = []
        for k in range(horizon):
            wd = (today_wd + k) % 7
            trend = slope * sum(0.85 ** j for j in range(1, k + 1))
            fc.append(cur + trend + w.get(wd, 0) - w.get(today_wd, 0))
        spread = max(w.values()) - min(w.values()) if w else 0
        return {"kind": "weekday", "forecast": fc, "confidence": "medium" if spread > 1.5 else "low",
                "note": f"no price cycle; weekday effect up to {spread:.1f} c/L, trend {slope:+.2f} c/L/day"}
    flat["note"] = "no clear cycle in the history so far"
    return flat


class Forecaster:
    def __init__(self, db: DB, tz: str, horizon: int, lookback_days: int = 120,
                 drift: dict[tuple[str, str], float] | None = None):
        self.db = db
        # expected pump-price change over the next 7 days by (state, fuel), from wholesale prices
        self.drift = drift or {}
        self.tz = ZoneInfo(tz)
        self.horizon = horizon
        self.lookback = lookback_days
        self.markets: dict[tuple[str, str], MarketModel] = {}

    def today(self) -> date:
        return datetime.now(self.tz).date()

    def build_market(self, key: str, fuel: str, station_ids: list[str],
                     drift_key: tuple[str, str] | None = None) -> MarketModel:
        today = self.today()
        days = [today - timedelta(days=i) for i in range(self.lookback - 1, -1, -1)]
        since = datetime.combine(days[0], time(0), self.tz)
        rows = self.db.history_for(station_ids, fuel, since)
        mat = daily_matrix(rows, days, self.tz)
        # today's column should reflect the latest price, not the noon cut-off
        latest = {r["station_id"]: r["price"] for r in rows}
        for sid, series in mat.items():
            if sid in latest:
                series[-1] = latest[sid]
        med, kept_days = [], []
        for j, d in enumerate(days):
            vals = [mat[s][j] for s in mat if mat[s][j] is not None]
            if len(vals) >= max(3, len(mat) // 5):
                med.append(statistics.median(vals))
                kept_days.append(d)
        m = MarketModel(key=key, fuel=fuel, days=kept_days, median=med)
        if not med:
            m.note = "no price history for this market yet"
            return m
        # keep only the contiguous tail (gaps break the cycle maths)
        start = 0
        for i in range(len(kept_days) - 1, 0, -1):
            if (kept_days[i] - kept_days[i - 1]).days > 1:
                start = i
                break
        m.days, m.median = kept_days[start:], med[start:]
        res = model_series(m.median, self.horizon, m.days[0])
        m.kind, m.forecast, m.confidence, m.note = res["kind"], res["forecast"], res["confidence"], res["note"]
        if drift_key and self.drift.get(drift_key):
            d7 = self.drift[drift_key]
            m.forecast = [f + d7 * min(k, 7) / 7 for k, f in enumerate(m.forecast)]
            m.note += f"; wholesale trend {d7:+.1f} c/L over the next week"
            m.wholesale_drift = d7
        m.period_days, m.amplitude = res.get("period"), res.get("amplitude")
        m.days_since_trough, m.next_rise_in_days = res.get("days_since_trough"), res.get("next_rise")
        # station offsets vs median over the last 30 kept days
        idx = {d: j for j, d in enumerate(days)}
        recent = m.days[-30:]
        for sid, series in mat.items():
            diffs = [series[idx[d]] - m.median[m.days.index(d)] for d in recent if series[idx[d]] is not None]
            if diffs:
                m.station_offsets[sid] = statistics.median(diffs)
        self.markets[(key, fuel)] = m
        return m

    def station_price(self, station: dict, fuel: str, k: int, market: MarketModel | None,
                      scheduled: dict | None = None) -> float:
        """Forecast c/L at `station` k days from today (k=0 -> current price)."""
        cur = station["price"]
        if k == 0:
            return cur
        day = (self.today() + timedelta(days=k)).isoformat()
        if scheduled and (station["id"], fuel, day) in scheduled:
            return scheduled[(station["id"], fuel, day)]
        if not market or not market.forecast or not market.median:
            d7 = self.drift.get((station.get("state"), fuel))
            return cur + d7 * min(k, 7) / 7 if d7 else cur
        k = min(k, len(market.forecast) - 1)
        cur_off = cur - market.median[-1]
        typ_off = market.station_offsets.get(station["id"], cur_off)
        w = 0.5 ** k
        return market.forecast[k] + w * cur_off + (1 - w) * typ_off
