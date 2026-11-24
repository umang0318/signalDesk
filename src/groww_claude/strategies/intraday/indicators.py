"""Intraday indicators on 5-minute OHLCV bars (DatetimeIndex in IST, several days)."""

from __future__ import annotations

from datetime import datetime, time, timedelta

import pandas as pd


def _days(df: pd.DataFrame) -> pd.Index:
    return pd.Index(df.index.date)


def session_vwap(df: pd.DataFrame) -> pd.Series:
    """VWAP that restarts every session: cumulative(typical price x volume) / cumulative
    volume. Bars with no volume at all (indices) fall back to the running average of the
    typical price, so an index still gets a usable 'VWAP' line."""
    typical = (df["high"] + df["low"] + df["close"]) / 3
    vol = df["volume"].fillna(0).astype(float)
    days = _days(df)
    cum_pv = (typical * vol).groupby(days).cumsum()
    cum_v = vol.groupby(days).cumsum()
    plain = typical.groupby(days).cumsum() / typical.groupby(days).cumcount().add(1)
    vwap = cum_pv / cum_v.where(cum_v > 0)
    return vwap.fillna(plain)


def ema(series: pd.Series, length: int) -> pd.Series:
    """Exponential moving average, continuous across days (like the SMA strategies)."""
    return series.ewm(span=length, adjust=False, min_periods=length).mean()


def opening_range(df: pd.DataFrame, minutes: int, open_at: time = time(9, 15)) -> pd.DataFrame:
    """High/low of each day's first `minutes`, known only once the range is complete.
    Returns columns `or_high`, `or_low` (NaN before the range ends) and `or_done`."""
    end = (datetime.combine(datetime.min, open_at) + timedelta(minutes=minutes)).time()
    in_range = pd.Series(df.index.time < end, index=df.index)
    days = _days(df)
    hi = df["high"].where(in_range).groupby(days).transform("max")
    lo = df["low"].where(in_range).groupby(days).transform("min")
    done = ~in_range
    return pd.DataFrame(
        {"or_high": hi.where(done), "or_low": lo.where(done), "or_done": done}, index=df.index
    )


def daily_turnover(df: pd.DataFrame) -> pd.Series:
    """Rupee turnover (close x volume) per day, indexed by date."""
    return (df["close"] * df["volume"].fillna(0)).groupby(_days(df)).sum()


def avg_turnover_before(df: pd.DataFrame, days: int) -> pd.Series:
    """Per bar: average daily turnover over the previous `days` sessions (today excluded,
    so it's known at the open). NaN until enough history."""
    per_day = daily_turnover(df)
    prior = per_day.shift(1).rolling(days, min_periods=days).mean()
    return pd.Series(prior.reindex(_days(df)).to_numpy(), index=df.index)


def relative_volume(df: pd.DataFrame, days: int) -> pd.Series:
    """Per bar: today's cumulative volume so far / the average cumulative volume at the
    same bar of the day over the previous `days` sessions. 1.0 = a normal day."""
    vol = df["volume"].fillna(0).astype(float)
    day_idx = _days(df)
    slot = pd.Series(df.index.time, index=df.index)
    cum = vol.groupby(day_idx).cumsum()
    table = pd.DataFrame({"day": day_idx, "slot": slot.to_numpy(), "cum": cum.to_numpy()})
    wide = table.pivot_table(index="day", columns="slot", values="cum", aggfunc="last")
    baseline = wide.shift(1).rolling(days, min_periods=days).mean()
    lookup = baseline.stack(future_stack=True)
    keys = pd.MultiIndex.from_arrays([day_idx, slot.to_numpy()])
    base = pd.Series(lookup.reindex(keys).to_numpy(), index=df.index)
    return cum / base.where(base > 0)


def align(reference: pd.DataFrame, index: pd.DatetimeIndex) -> pd.DataFrame:
    """Reference bars (e.g. an index) lined up to another symbol's bar times. A missing
    bar takes the previous one from the same day; nothing carries over between days."""
    if reference.empty:
        return pd.DataFrame(index=index, columns=reference.columns, dtype=float)
    out = reference.reindex(reference.index.union(index))
    out = out.groupby(out.index.date).ffill()
    return out.reindex(index)
