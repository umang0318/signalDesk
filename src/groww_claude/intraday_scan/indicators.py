"""ATR and average volume from daily bars (oldest first)."""

from __future__ import annotations

from collections.abc import Collection
from datetime import date

import pandas as pd


def true_range(bars: pd.DataFrame, no_gap_on: Collection[date] = ()) -> pd.Series:
    """Largest of high-low, |high - previous close| and |low - previous close|. On the days
    in `no_gap_on` (e.g. a demerger) it is high-low. The first bar has no previous close,
    so it is left out."""
    prev = bars["close"].shift()
    high_low = bars["high"] - bars["low"]
    full = pd.concat(
        [high_low, (bars["high"] - prev).abs(), (bars["low"] - prev).abs()], axis=1
    ).max(axis=1)
    skip = pd.Series([d in no_gap_on for d in bars.index.date], index=bars.index, dtype=bool)
    return full.where(~skip, high_low).iloc[1:]


def atr(bars: pd.DataFrame, sessions: int = 14, no_gap_on: Collection[date] = ()) -> float | None:
    """Wilder's ATR: the average of the first `sessions` true ranges, then smoothed.
    None with too little history."""
    ranges = true_range(bars, no_gap_on).tolist()
    if len(ranges) < sessions:
        return None
    value = sum(ranges[:sessions]) / sessions
    for r in ranges[sessions:]:
        value = (value * (sessions - 1) + r) / sessions
    return value


def average_volume(bars: pd.DataFrame, sessions: int = 20) -> float | None:
    """None with fewer than `sessions` bars."""
    return float(bars["volume"].iloc[-sessions:].mean()) if len(bars) >= sessions else None
