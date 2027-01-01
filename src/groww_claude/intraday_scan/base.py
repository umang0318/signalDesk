"""What a scan is. A new one (momentum, reversal, ...) subclasses Scan in its own module,
adds @register, and becomes a subcommand of `intraday-scan`."""

from __future__ import annotations

import importlib
import pkgutil
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import ClassVar, Protocol

import pandas as pd
from sqlalchemy.orm import sessionmaker

from ..scanner.calendar import TradingCalendar
from ..scanner.config import ScannerConfig
from .config import ScanConfig
from .daily import DailyStore
from .news import NewsStatus
from .nse_files import NseFiles
from .prepare import Prepared, Stock, prepare


class StaleData(RuntimeError):
    """Too much of the data is missing or old for the result to be trusted."""


class Candles(Protocol):
    """5-minute candles; `marketdata.CandleStore` in real use."""

    def frame(self, symbol: str, start: date, end: date) -> pd.DataFrame: ...


@dataclass
class ScanContext:
    """What a scan may use for one session. `prices` is None unless the session is live."""

    session: date
    cal: TradingCalendar
    files: NseFiles
    db: sessionmaker
    cfg: ScanConfig
    news_cfg: ScannerConfig  # which filings count as routine
    clock: Callable[[], datetime]
    candles: Candles | None = None
    prices: Callable[[list[str]], dict[str, float]] | None = None  # {ticker: last price}
    _prepared: Prepared | None = field(default=None, repr=False)

    def prepared(self) -> Prepared:
        """The daily data and filters, worked out once and shared by the session's scans."""
        if self._prepared is None:
            store = DailyStore(self.db)
            self._prepared = prepare(self.session, self.cal, self.files, store, self.cfg)
        return self._prepared


@dataclass(frozen=True)
class Result:
    stock: Stock
    price: float
    gap_pct: float | None
    day_change_pct: float
    volume: float  # shares behind `rank_value`: pre-open or so far today
    rank_value: float  # results are ordered by this, highest first
    nifty_pct: float | None
    sector_pct: float | None
    news: NewsStatus
    flags: tuple[str, ...] = ()
    as_of: datetime | None = None  # end of the last candle used

    @property
    def candidate(self) -> bool:
        return self.news.confirmed


@dataclass(frozen=True)
class ScanReport:
    scan: str
    title: str
    session: date
    as_of: datetime
    rank_label: str
    results: list[Result]
    notes: list[str] = field(default_factory=list)


class Scan:
    name: ClassVar[str]  # also the subcommand and the CSV file name
    title: ClassVar[str]
    help: ClassVar[str]
    # When `intraday-scan run` runs it. No first_run = only by hand.
    first_run: ClassVar[time | None] = None
    every: ClassVar[timedelta | None] = None
    last_run: ClassVar[time] = time(23, 59)

    def warm_up(self, ctx: ScanContext) -> None:
        """Slow downloads that can be done before the market opens."""

    def run(self, ctx: ScanContext) -> ScanReport:
        raise NotImplementedError


SCANS: dict[str, type[Scan]] = {}


def register(cls: type[Scan]) -> type[Scan]:
    SCANS[cls.name] = cls
    return cls


def load_scans() -> dict[str, type[Scan]]:
    """Import every module here, so each scan registers itself."""
    package = importlib.import_module(__package__)
    for m in pkgutil.iter_modules(package.__path__):
        importlib.import_module(f"{__package__}.{m.name}")
    return SCANS


def rank(results: list[Result], sector_move_min: int) -> list[Result]:
    """Highest first, with "sector move" on every result of a sector that has enough."""
    sectors = Counter(r.stock.sector for r in results)
    marked = [
        replace(r, flags=(*r.flags, f"sector move ({sectors[r.stock.sector]} stocks)"))
        if sectors[r.stock.sector] >= sector_move_min
        else r
        for r in results
    ]
    return sorted(marked, key=lambda r: (-r.rank_value, r.stock.symbol))


def circuit_flag(price: float, base: float, band_pct: float | None, near_pct: float) -> str | None:
    """At a limit, or within `near_pct` % of it. None for stocks without a fixed band."""
    if band_pct is None:
        return None
    for side, limit in (
        ("upper", base * (1 + band_pct / 100)),
        ("lower", base * (1 - band_pct / 100)),
    ):
        away = (limit / price - 1) * 100 * (1 if side == "upper" else -1)
        if away <= 0.05:  # limits are rounded to the tick
            return f"at {side} circuit limit"
        if away <= near_pct:
            return f"near {side} circuit limit"
    return None
