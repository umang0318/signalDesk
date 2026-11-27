"""Walk a day's bars one at a time: enter long on a trigger, then exit at the target,
the stop or the square-off, whichever comes first. One position per stock at a time and
never added to, so a losing position is never averaged down."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time

import numpy as np
import pandas as pd

from ..base import BUY, NONE, SELL
from .risk import RiskLimits

# Never place a stop closer than this to the entry (guards against a near-zero risk
# per share blowing up the position size).
MIN_STOP_BP = 5


@dataclass(frozen=True)
class Bracket:
    target_bp: float  # used when target_rr is 0
    stop_cap_bp: float  # the stop is never further than this below the entry
    first_entry: time
    last_entry: time
    square_off_bar: time  # the candle at whose close everything is squared off
    square_off_label: str
    # Target as a multiple of the stop distance (2.0 = risk:reward 1:2). 0 = use target_bp.
    target_rr: float = 0.0


def target_price(entry: float, stop: float, br: Bracket) -> float:
    """Target at `target_rr` x the stop distance above the entry, else `target_bp` above it."""
    if br.target_rr > 0:
        return round(entry + br.target_rr * (entry - stop), 2)
    return round(entry * (1 + br.target_bp / 10_000), 2)


def stop_price(entry: float, stop_ref: float, cap_bp: float) -> float:
    """Stop at the reference level, but no more than `cap_bp` below the entry and no
    less than MIN_STOP_BP below it."""
    floor = entry * (1 - cap_bp / 10_000)
    ceiling = entry * (1 - MIN_STOP_BP / 10_000)
    ref = stop_ref if stop_ref == stop_ref else floor  # NaN -> cap
    return round(min(max(ref, floor), ceiling), 2)


def walk(
    df: pd.DataFrame, eligible: pd.Series, stop_ref: pd.Series, br: Bracket, risk: RiskLimits
) -> pd.DataFrame:
    """Add `signal`, `quantity`, `stop`, `target`, `exit_price`, `exit_reason` and
    `in_trade` to `df`. Exit checks start on the candle after the entry; when one candle
    reaches both the stop and the target, the stop is assumed (conservative). A candle
    that opens past a level fills at its open."""
    n = len(df)
    signal = np.full(n, NONE)
    qty = np.full(n, np.nan)
    stop_col = np.full(n, np.nan)
    target_col = np.full(n, np.nan)
    exit_px = np.full(n, np.nan)
    reason = np.full(n, "", dtype=object)
    in_trade = np.zeros(n, dtype=bool)

    o, h, lo, c = (df[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    times = df.index.time
    dates = df.index.date
    ok = eligible.to_numpy(bool)
    ref = stop_ref.to_numpy(float)

    day = None
    pos: tuple[float, float, float] | None = None  # entry, stop, target
    entries, lost = 0, False
    for i in range(n):
        if dates[i] != day:
            day, pos, entries, lost = dates[i], None, 0, False
        t = times[i]
        if pos is not None:
            entry, stop, target = pos
            fill, why = None, ""
            if o[i] <= stop:
                fill, why = o[i], "stop (gap)"
            elif lo[i] <= stop:
                fill, why = stop, "stop"
            elif o[i] >= target:
                fill, why = o[i], "target (gap)"
            elif h[i] >= target:
                fill, why = target, "target"
            elif t >= br.square_off_bar:
                fill, why = c[i], br.square_off_label
            if fill is None:
                in_trade[i] = True
                stop_col[i], target_col[i] = stop, target
                continue
            signal[i], exit_px[i], reason[i] = SELL, round(fill, 2), why
            lost = lost or fill < entry
            pos = None
            continue
        if not ok[i] or t < br.first_entry or t > br.last_entry or t >= br.square_off_bar:
            continue
        if entries >= risk.max_entries_per_stock or (lost and not risk.reenter_after_loss):
            continue
        entry = c[i]
        stop = stop_price(entry, ref[i], br.stop_cap_bp)
        q = risk.quantity(entry, stop)
        if q <= 0:
            continue
        target = target_price(entry, stop, br)
        signal[i], qty[i] = BUY, q
        stop_col[i], target_col[i], in_trade[i] = stop, target, True
        pos, entries = (entry, stop, target), entries + 1

    out = df.copy()
    out["signal"] = signal
    out["quantity"] = qty
    out["stop"] = stop_col
    out["target"] = target_col
    out["exit_price"] = exit_px
    out["exit_reason"] = reason
    out["in_trade"] = in_trade
    return out
