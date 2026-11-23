"""What a strategy's raw signals mean for an intraday trader who buys first.

Strategies only emit BUY (+1) / SELL (-1). This module labels them, the same way for
every strategy, so pages, alerts and backtests agree.
"""

from __future__ import annotations

import pandas as pd

from .strategies import Strategy

BUY, SELL, SHORT = "BUY", "SELL", "SHORT"


def label_signals(df: pd.DataFrame, strategy: Strategy) -> pd.Series:
    """Turn raw signals into what they mean for a long-only intraday trader.

    BUY   - buy call
    SELL  - exit call: a sell signal while a long from an earlier BUY that day is open
    SHORT - a sell signal with no long open, i.e. a short-sell call (informational only)
    Positions are intraday: they reset each day and close at the square-off time.
    """
    square_off = strategy.square_off()
    labels = pd.Series("", index=df.index, dtype=object)
    long_open, day = False, None
    for ts, sig in df["signal"].items():
        if ts.date() != day:
            day, long_open = ts.date(), False
        if long_open and ts.time() >= square_off:
            long_open = False
        if sig > 0:
            labels[ts] = "BUY"
            long_open = True
        elif sig < 0:
            labels[ts] = "SELL" if long_open else "SHORT"
            long_open = False
    return labels
