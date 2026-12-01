"""One row per session from 5-minute candles: what was known at the close, and the next
session's open (the thing being predicted)."""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

# Features a model may use; every one is known at the session's close.
FEATURES = {
    "ret_day": "Session return (close / open - 1)",
    "ret_last30": "Last 30 minutes' return",
    "close_vs_vwap": "Close vs the session VWAP",
    "close_vs_vwap30": "Close vs the last 30 minutes' VWAP",
    "range_pos": "Where the close sits in the day's range (-0.5 low .. +0.5 high)",
    "gap_in": "This session's own opening gap",
}

MIN_BARS = 10  # sessions with fewer 5-minute candles are treated as bad data and skipped


def _vwap(day: pd.DataFrame) -> float:
    typical = (day["high"] + day["low"] + day["close"]) / 3
    vol = day["volume"]
    return float((typical * vol).sum() / vol.sum()) if vol.sum() > 0 else float(typical.mean())


def daily_table(bars: pd.DataFrame, complete: set[date] | None = None) -> pd.DataFrame:
    """Session table indexed by date.

    `complete`: sessions that have closed (others, e.g. today mid-session, only lend
    their opening price as the previous session's `next_open`). None = all closed.

    Columns: open high low close vwap vwap30 bars complete, every FEATURES column,
    next_date, next_open and gap (next_open / close - 1; NaN when not known yet)."""
    cols = ["open", "high", "low", "close", "vwap", "vwap30", "bars", "complete", *FEATURES]
    if bars.empty:
        return pd.DataFrame(columns=[*cols, "next_date", "next_open", "gap"])
    rows = []
    for day, g in bars.groupby(bars.index.date):
        g = g.sort_index()
        if len(g) < MIN_BARS and (complete is None or day in complete):
            continue
        close = float(g["close"].iloc[-1])
        hi, lo = float(g["high"].max()), float(g["low"].min())
        last30 = g.iloc[-6:]
        vwap, vwap30 = _vwap(g), _vwap(last30)
        before = float(g["close"].iloc[-7]) if len(g) > 6 else float(g["open"].iloc[0])
        rows.append(
            {
                "date": day,
                "open": float(g["open"].iloc[0]),
                "high": hi,
                "low": lo,
                "close": close,
                "vwap": vwap,
                "vwap30": vwap30,
                "bars": len(g),
                "complete": complete is None or day in complete,
                "ret_day": close / float(g["open"].iloc[0]) - 1,
                "ret_last30": close / before - 1,
                "close_vs_vwap": close / vwap - 1,
                "close_vs_vwap30": close / vwap30 - 1,
                "range_pos": (close - lo) / (hi - lo) - 0.5 if hi > lo else 0.0,
            }
        )
    t = pd.DataFrame(rows).set_index("date")
    t["gap_in"] = (t["open"] / t["close"].shift(1) - 1).fillna(0.0)
    t["next_date"] = pd.Series(t.index, index=t.index).shift(-1)
    t["next_open"] = t["open"].shift(-1)
    t["gap"] = t["next_open"] / t["close"] - 1
    t = t[t["complete"]].copy()
    t[list(FEATURES)] = t[list(FEATURES)].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    return t
