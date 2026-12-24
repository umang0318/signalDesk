"""Volume so far in a session against the usual volume by the same time of day."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

import pandas as pd

from ..marketdata import BAR, MARKET_CLOSE, MARKET_OPEN


@dataclass(frozen=True)
class VolumeReading:
    as_of: datetime  # end of the last candle counted
    price: float
    previous_close: float | None  # last candle of the previous session (a fallback only)
    volume: float
    average: float | None
    ratio: float | None
    sessions: int  # past sessions behind the average
    # {past session: volume by the same time of day}, oldest first
    history: dict[date, float] = field(default_factory=dict, repr=False)


def measure(
    bars: pd.DataFrame, session: date, lookback: int = 20, min_sessions: int = 10
) -> VolumeReading | None:
    """None when the session has no candle yet. Only 09:15-15:30 candles count, so
    pre-open and post-close prints never distort the comparison."""
    if bars.empty:
        return None
    times = bars.index.time
    bars = bars[(times >= MARKET_OPEN) & (times < MARKET_CLOSE)]
    days = bars.index.date
    today, past = bars[days == session], bars[days < session]
    if today.empty:
        return None
    last = today.index[-1]
    recent = sorted(set(past.index.date))[-lookback:]
    average = ratio = None
    volume = float(today["volume"].sum())
    same_time = past["volume"].where(past.index.time <= last.time(), 0.0)
    totals = same_time.groupby(past.index.date).sum()
    history = {d: float(totals[d]) for d in recent}
    if recent and len(recent) >= min_sessions:
        average = sum(history.values()) / len(recent)
        ratio = volume / average if average > 0 else None
    return VolumeReading(
        as_of=(last + BAR).to_pydatetime(),
        price=float(today["close"].iloc[-1]),
        previous_close=float(past["close"].iloc[-1]) if len(past) else None,
        volume=volume,
        average=average,
        ratio=ratio,
        sessions=len(recent),
        history=history,
    )
