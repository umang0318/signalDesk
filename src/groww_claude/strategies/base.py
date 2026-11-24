"""The contract every strategy implements.

To add a strategy: create a module in this package with a `Strategy` subclass and
decorate it with `@register`. It then gets its own page, side-panel link and a
place in the backtester automatically.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import time
from typing import Any, ClassVar

import pandas as pd

BUY, SELL, NONE = 1, -1, 0


@dataclass(frozen=True)
class Param:
    """A user-tunable setting, rendered as a form field."""

    name: str
    label: str
    default: Any
    kind: str = "int"  # int | float | time | str | choice
    min: float | None = None
    max: float | None = None
    help: str = ""
    # For kind="choice": (value, label) pairs, rendered as a dropdown.
    choices: tuple[tuple[str, str], ...] = ()

    def coerce(self, raw: Any) -> Any:
        if raw is None or raw == "":
            return self.default
        if self.kind == "int":
            val: Any = int(float(raw))
        elif self.kind == "float":
            val = float(raw)
        elif self.kind == "time":
            hh, mm = str(raw).split(":")[:2]
            val = f"{int(hh):02d}:{int(mm):02d}"
        elif self.kind == "choice":
            val = str(raw)
            if val not in {v for v, _ in self.choices}:
                options = ", ".join(v for v, _ in self.choices)
                raise ValueError(f"{self.label} must be one of: {options}")
            return val
        else:
            val = str(raw)
        if self.min is not None and val < self.min:
            raise ValueError(f"{self.label} must be at least {self.min}")
        if self.max is not None and val > self.max:
            raise ValueError(f"{self.label} must be at most {self.max}")
        return val


@dataclass(frozen=True)
class Indicator:
    """A column the strategy adds that should be drawn on the price chart."""

    column: str
    label: str
    color: str = "#2962ff"


@dataclass
class Strategy(ABC):
    slug: ClassVar[str]
    name: ClassVar[str]
    description: ClassVar[str]
    params: ClassVar[list[Param]]
    indicators: ClassVar[list[Indicator]] = []
    # How many previous trading days of bars to load before the first day shown,
    # so indicators are warmed up.
    warmup_days: ClassVar[int] = 3

    settings: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_form(cls, form: dict[str, Any], defaults: dict[str, Any] | None = None) -> Strategy:
        """Build from submitted form values. `defaults` (e.g. from config.toml) fill in
        anything the form leaves blank, before the Param's own default."""
        defaults = defaults or {}
        values = {}
        for p in cls.params:
            raw = form.get(p.name)
            values[p.name] = p.coerce(defaults.get(p.name) if raw in (None, "") else raw)
        return cls(values)

    def __post_init__(self) -> None:
        for p in self.params:
            self.settings.setdefault(p.name, p.default)

    @abstractmethod
    def compute(self, bars: pd.DataFrame) -> pd.DataFrame:
        """Take OHLCV bars (DatetimeIndex, IST) and return a copy with at least:
        `signal` (BUY/SELL/NONE on the bar where the alert fires) and
        `side` (BUY/SELL: which side the ticker is currently on)."""

    def lookback_days(self) -> int:
        """Trading days of history needed before the first bar of interest."""
        return self.warmup_days

    def square_off(self) -> time:
        """Time at which intraday positions are closed (backtests, long/short labelling).
        Strategies expose it as a `square_off_time` param; 15:20 otherwise."""
        return _hhmm(self.settings.get("square_off_time", "15:20"))

    # ---- Optional hooks (generic code calls these for every strategy) ----------------
    #
    # `compute()` may also add these per-bar columns; the backtester and live scan use
    # them when present:
    #   quantity     on a BUY bar: shares to buy (instead of `size(price)`)
    #   exit_price   on a SELL bar: the exit fill (e.g. a stop or target level) instead
    #                of the candle close
    #   exit_reason  on a SELL bar: why the position was closed (shown in backtests)

    def reference_symbols(self) -> list[str]:
        """Other symbols the strategy reads (e.g. an index for a market filter). Their
        bars are loaded for the same dates and passed to `use_references()` first."""
        return []

    def use_references(self, frames: dict[str, pd.DataFrame]) -> None:
        """Receive bars for `reference_symbols()` (missing ones are left out)."""
        self.references = frames

    def daily_loss_cap(self) -> float | None:
        """Rupees of realised loss per day, across all tickers, after which no new
        entries are taken that day. None = no cap."""
        return None

    def size(self, price: float) -> int:
        capital = float(self.settings.get("capital", 0) or 0)
        return int(capital // price) if price > 0 else 0


def _hhmm(raw: Any) -> time:
    hh, mm = map(int, str(raw).split(":")[:2])
    return time(hh, mm)
