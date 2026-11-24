"""Pluggable entry signals for long intraday trades.

An entry looks at bars that already carry `vwap` (and the opening range columns) and
returns, per bar, whether to buy at that candle's close and the reference level for the
stop (the low the trade is wrong below). Add one by subclassing `EntrySignal` and
decorating it with `@register_entry`; a strategy that offers a choice of entries then
lists it automatically.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar

import pandas as pd

from ..base import Param


@dataclass
class EntryResult:
    trigger: pd.Series  # bool: buy at this candle's close
    stop_ref: pd.Series  # float: the swing low the stop is based on


class EntrySignal(ABC):
    key: ClassVar[str]
    label: ClassVar[str]
    params: ClassVar[list[Param]] = []

    @abstractmethod
    def evaluate(self, df: pd.DataFrame, settings: dict[str, Any]) -> EntryResult: ...


ENTRIES: dict[str, type[EntrySignal]] = {}


def register_entry(cls: type[EntrySignal]) -> type[EntrySignal]:
    ENTRIES[cls.key] = cls
    return cls


def entry_choices() -> tuple[tuple[str, str], ...]:
    return tuple((k, c.label) for k, c in ENTRIES.items())


def entry_params() -> list[Param]:
    """Every registered entry's params (names are unique across entries)."""
    return [p for cls in ENTRIES.values() for p in cls.params]


def get_entry(key: str) -> EntrySignal:
    if key not in ENTRIES:
        raise ValueError(f"Unknown entry {key!r}")
    return ENTRIES[key]()


@register_entry
class VwapPullback(EntrySignal):
    """Trend above a rising VWAP, a dip that touches VWAP and holds it, then a green
    candle that closes back above the previous candle's high."""

    key = "vwap_pullback"
    label = "VWAP pullback"
    params = [
        Param(
            "touch_bp",
            "Pullback: touch zone above VWAP (bp)",
            10.0,
            "float",
            0,
            100,
            help="A candle 'touches' VWAP when its low comes within this many basis points "
            "above VWAP (or goes below it).",
        ),
        Param(
            "pullback_bars",
            "Pullback: look-back candles",
            3,
            "int",
            1,
            12,
            help="The touch must have happened within this many candles (including the "
            "trigger candle). The lowest low of these candles is the pullback low.",
        ),
    ]

    def evaluate(self, df: pd.DataFrame, settings: dict[str, Any]) -> EntryResult:
        n = int(settings["pullback_bars"])
        touch = float(settings["touch_bp"]) / 10_000
        vwap = df["vwap"]
        touched = df["low"] <= vwap * (1 + touch)
        # Held: no candle in the window closed below VWAP by more than the touch zone.
        broke = df["close"] < vwap * (1 - touch)
        days = pd.Index(df.index.date)

        def window(s: pd.Series, how: str) -> pd.Series:
            return s.groupby(days).transform(lambda x: getattr(x.rolling(n, min_periods=1), how)())

        recent_touch = window(touched.astype(float), "max") > 0
        recent_break = window(broke.astype(float), "max") > 0
        # Before the dip, price was trading above VWAP.
        before = df["close"].groupby(days).shift(n) > vwap.groupby(days).shift(n)
        rising = vwap > vwap.groupby(days).shift(n)
        resume = (
            (df["close"] > df["open"])
            & (df["close"] > vwap)
            & (df["close"] > df["high"].groupby(days).shift(1))
        )
        trigger = resume & recent_touch & ~recent_break & before.fillna(False) & rising
        stop_ref = window(df["low"], "min")
        return EntryResult(trigger.fillna(False).astype(bool), stop_ref)


@register_entry
class OpeningRangeBreak(EntrySignal):
    """First close above the opening-range high, on a green candle with a volume surge."""

    key = "orb_volume"
    label = "Opening-range break + volume"
    params = [
        Param(
            "or_minutes",
            "ORB: opening range (minutes)",
            15,
            "int",
            5,
            120,
            help="The opening range is the high/low of the first N minutes from 09:15.",
        ),
        Param(
            "orb_volume_mult",
            "ORB: volume vs average (x)",
            1.5,
            "float",
            0,
            20,
            help="The breakout candle's volume must be at least this multiple of the "
            "average of the previous candles.",
        ),
        Param("orb_volume_bars", "ORB: volume average candles", 10, "int", 1, 100),
    ]

    def evaluate(self, df: pd.DataFrame, settings: dict[str, Any]) -> EntryResult:
        days = pd.Index(df.index.date)
        avg_vol = (
            df["volume"].shift(1).rolling(int(settings["orb_volume_bars"]), min_periods=1).mean()
        )
        surge = df["volume"] >= float(settings["orb_volume_mult"]) * avg_vol
        above = df["close"] > df["or_high"]
        first_close_above = above & ~above.groupby(days).shift(1, fill_value=False).astype(bool)
        trigger = df["or_done"] & first_close_above & (df["close"] > df["open"]) & surge
        return EntryResult(trigger.fillna(False).astype(bool), df["low"].copy())
