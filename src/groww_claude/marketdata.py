"""Candle download + Postgres cache.

`CandleStore.frame()` returns 5-minute bars for a symbol, downloading only the days
that aren't already stored. Two sources are available:
  * `groww`  - real data from the Groww historical candles API
  * `sample` - deterministic synthetic bars for building/testing without API access
"""

from __future__ import annotations

import logging
import math
import random
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import delete, func, select
from sqlalchemy.orm import sessionmaker

from . import trace
from .broker import ReadOnlyGroww
from .db import Candle, FetchLog

log = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
MARKET_OPEN = time(9, 15)
MARKET_CLOSE = time(15, 30)
INTERVAL = "5minute"
BAR = timedelta(minutes=5)
COLUMNS = ["open", "high", "low", "close", "volume"]


def now_ist() -> datetime:
    return datetime.now(IST).replace(tzinfo=None, microsecond=0)


def split_symbol(symbol: str) -> tuple[str, str]:
    exchange, _, ticker = symbol.partition("_")
    return (exchange, ticker) if ticker else ("NSE", exchange)


def trading_days(start: date, end: date) -> list[date]:
    """Weekdays in [start, end]. Exchange holidays simply come back empty from the source."""
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def is_market_open(at: datetime | None = None) -> bool:
    at = at or now_ist()
    return at.weekday() < 5 and MARKET_OPEN <= at.time() < MARKET_CLOSE


@dataclass
class Bar:
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


class CandleSource(Protocol):
    """Anything that can supply 5-minute bars. Register new ones with `register_source`."""

    name: str  # also the cache key in the database, so keep it stable
    max_days_per_request: int

    def fetch(self, symbol: str, start: datetime, end: datetime) -> list[Bar]: ...


class GrowwSource:
    name = "groww"
    # Groww allows up to 30 days of 5-minute candles per request; fewer, bigger
    # requests keep us well inside the rate limits.
    max_days_per_request = 30

    def __init__(self, broker: ReadOnlyGroww) -> None:
        self.broker = broker

    def fetch(self, symbol: str, start: datetime, end: datetime) -> list[Bar]:
        exchange, ticker = split_symbol(symbol)
        payload = self.broker.historical_candles(
            exchange, ticker, start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")
        )
        return [b for row in payload.get("candles") or [] if (b := _parse_row(row))]


def _parse_ts(raw) -> datetime:
    if isinstance(raw, int | float):
        secs = raw / 1000 if raw > 1e12 else raw
        return datetime.fromtimestamp(secs, IST).replace(tzinfo=None)
    ts = pd.Timestamp(raw)
    if ts.tzinfo is not None:
        ts = ts.tz_convert(IST).tz_localize(None)
    return ts.to_pydatetime()


def _parse_row(row) -> Bar | None:
    try:
        if isinstance(row, dict):
            vals = [row.get(k) for k in ("timestamp", "open", "high", "low", "close", "volume")]
        else:
            vals = list(row[:6])
        ts = _parse_ts(vals[0])
        o, h, low, c = (float(v) for v in vals[1:5])
        return Bar(ts, o, h, low, c, float(vals[5] or 0))
    except (TypeError, ValueError, IndexError):
        return None


class SampleSource:
    """Synthetic but repeatable 5-minute bars with trends, so SMA crosses actually occur."""

    name = "sample"
    max_days_per_request = 31

    def fetch(self, symbol: str, start: datetime, end: datetime) -> list[Bar]:
        bars: list[Bar] = []
        for day in trading_days(start.date(), end.date()):
            bars.extend(b for b in self._day(symbol, day) if start <= b.ts <= end)
        return bars

    @staticmethod
    def _day(symbol: str, day: date) -> list[Bar]:
        sym_seed = zlib.crc32(symbol.encode())
        rng = random.Random(sym_seed ^ day.toordinal())
        base = 200 + sym_seed % 2800
        n = day.toordinal()
        price = base * (1 + 0.08 * math.sin(n / 9 + sym_seed % 7) + 0.03 * math.sin(n / 2.3))
        drift = 0.0
        bars = []
        ts = datetime.combine(day, MARKET_OPEN)
        for i in range(75):
            if i % 12 == 0:
                drift = rng.uniform(-0.0012, 0.0012)
            o = price
            c = o * (1 + drift + rng.gauss(0, 0.0018))
            h = max(o, c) * (1 + abs(rng.gauss(0, 0.0007)))
            low = min(o, c) * (1 - abs(rng.gauss(0, 0.0007)))
            vol = float(int(rng.uniform(5_000, 80_000)))
            bars.append(Bar(ts, round(o, 2), round(h, 2), round(low, 2), round(c, 2), vol))
            price = c
            ts += BAR
        return bars


@dataclass(frozen=True)
class SourceSpec:
    name: str
    label: str  # shown in the Data dropdowns
    factory: Callable[[ReadOnlyGroww], CandleSource]
    uses_api: bool = False  # True if it calls the Groww API (rate limits, chunk size apply)


SOURCES: dict[str, SourceSpec] = {}


def register_source(spec: SourceSpec) -> SourceSpec:
    SOURCES[spec.name] = spec
    return spec


@dataclass
class FetchStats:
    """What the last downloads did, so the UI can show cache hits vs API calls."""

    requests: int = 0
    bars_downloaded: int = 0
    days_from_cache: int = 0
    days_downloaded: int = 0

    def as_dict(self) -> dict:
        return dict(self.__dict__)


class CandleStore:
    """Candles cached in the database.

    mode="incremental" (default): per ticker, only what's missing is downloaded:
      * whole past days that were never fetched, grouped into runs of consecutive
        missing days (a day already stored is never re-requested in between), and
      * for a day fetched while the market was open (usually today), only the bars
        after the last stored candle.
    mode="refresh": re-download the whole requested range every time.
    """

    def __init__(
        self,
        session_factory: sessionmaker,
        source: GrowwSource | SampleSource,
        clock: Callable[[], datetime] = now_ist,
        mode: str = "incremental",
        max_days_per_request: int | None = None,
    ) -> None:
        if mode not in ("incremental", "refresh"):
            raise ValueError("cache mode must be 'incremental' or 'refresh'")
        self.Session = session_factory
        self.source = source
        self.clock = clock
        self.mode = mode
        self.max_days = max_days_per_request or source.max_days_per_request
        self.stats = FetchStats()

    def _status(
        self, symbol: str, start: date, end: date
    ) -> tuple[set[date], dict[date, datetime]]:
        """(days fully stored, last stored bar for partly stored days)."""
        with self.Session() as s:
            logs = s.execute(
                select(FetchLog.day, FetchLog.complete).where(
                    FetchLog.source == self.source.name,
                    FetchLog.symbol == symbol,
                    FetchLog.interval == INTERVAL,
                    FetchLog.day.between(start, end),
                )
            ).all()
            complete = {d for d, c in logs if c}
            partial: dict[date, datetime] = {}
            for day in (d for d, c in logs if not c):
                last = s.scalar(
                    select(func.max(Candle.ts)).where(
                        Candle.source == self.source.name,
                        Candle.symbol == symbol,
                        Candle.interval == INTERVAL,
                        Candle.ts.between(
                            datetime.combine(day, MARKET_OPEN), datetime.combine(day, MARKET_CLOSE)
                        ),
                    )
                )
                if last is not None:
                    partial[day] = last
        return complete, partial

    def ensure(self, symbol: str, start: date, end: date) -> None:
        now = self.clock()
        end = min(end, now.date())
        days = trading_days(start, end)
        if not days:
            return
        if self.mode == "refresh":
            for run in _runs(days, set(days), self.max_days):
                self._download(symbol, run[0], run[-1], now)
            return

        complete, partial = self._status(symbol, start, end)
        self.stats.days_from_cache += len(complete)
        missing = {d for d in days if d not in complete}
        trace.event(
            "cache.status",
            days=len(days),
            cached=len(complete),
            partial=len(partial),
            missing=len(missing),
        )
        for run in _runs(days, missing, self.max_days):
            first = run[0]
            resume = partial.get(first)
            if resume is not None:
                # Only bars after the last one we have.
                from_ts = resume + BAR
                if from_ts + BAR > now and len(run) == 1:
                    continue  # nothing new has closed yet
                self._download(symbol, first, run[-1], now, from_ts=from_ts)
            else:
                self._download(symbol, first, run[-1], now)

    def _download(
        self, symbol: str, first: date, last: date, now: datetime, from_ts: datetime | None = None
    ) -> None:
        start = from_ts or datetime.combine(first, MARKET_OPEN)
        end = min(datetime.combine(last, MARKET_CLOSE), now)
        if start >= end:
            return
        self.stats.requests += 1
        with trace.span(
            "cache.download",
            source=self.source.name,
            _range=f"{start:%Y-%m-%d %H:%M}..{end:%Y-%m-%d %H:%M}",
        ) as sp:
            bars = [b for b in self.source.fetch(symbol, start, end) if b.ts + BAR <= now]
            sp["bars"] = len(bars)
        self.stats.bars_downloaded += len(bars)
        log.info(
            "Downloaded %d candles for %s from %s (%s to %s)",
            len(bars),
            symbol,
            self.source.name,
            start.strftime("%Y-%m-%d %H:%M"),
            end.strftime("%Y-%m-%d %H:%M"),
        )
        self.stats.days_downloaded += len(trading_days(first, last))
        with self.Session.begin() as s, trace.span("cache.write", bars=len(bars)):
            s.execute(
                delete(Candle).where(
                    Candle.source == self.source.name,
                    Candle.symbol == symbol,
                    Candle.interval == INTERVAL,
                    Candle.ts.between(start, end),
                )
            )
            s.add_all(
                Candle(
                    source=self.source.name,
                    symbol=symbol,
                    interval=INTERVAL,
                    ts=b.ts,
                    open=b.open,
                    high=b.high,
                    low=b.low,
                    close=b.close,
                    volume=b.volume,
                )
                for b in {b.ts: b for b in bars}.values()
            )
            for day in trading_days(first, last):
                complete = datetime.combine(day, MARKET_CLOSE) <= now
                s.merge(
                    FetchLog(
                        source=self.source.name,
                        symbol=symbol,
                        interval=INTERVAL,
                        day=day,
                        complete=complete,
                    )
                )

    def frame(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """Bars between start and end (inclusive), indexed by IST bar-start time."""
        with trace.span("cache.frame", _sym=symbol, _range=f"{start}..{end}") as sp:
            df = self._frame(symbol, start, end)
            sp["rows"] = len(df)
        return df

    def _frame(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        self.ensure(symbol, start, end)
        with self.Session() as s, trace.span("cache.read"):
            rows = s.execute(
                select(Candle.ts, Candle.open, Candle.high, Candle.low, Candle.close, Candle.volume)
                .where(
                    Candle.source == self.source.name,
                    Candle.symbol == symbol,
                    Candle.interval == INTERVAL,
                    Candle.ts >= datetime.combine(start, time.min),
                    Candle.ts <= datetime.combine(end, time.max),
                )
                .order_by(Candle.ts)
            ).all()
        df = pd.DataFrame(rows, columns=["ts", *COLUMNS])
        return df.set_index("ts")


def _runs(days: list[date], wanted: set[date], max_days: int) -> list[list[date]]:
    """Split `days` (in order) into runs of consecutive wanted days. A day that isn't
    wanted always breaks a run, so stored days are never re-downloaded. Each run spans
    at most `max_days` calendar days (one API request each)."""
    out: list[list[date]] = []
    prev_wanted = False
    for d in days:
        if d not in wanted:
            prev_wanted = False
            continue
        if prev_wanted and (d - out[-1][0]).days < max_days:
            out[-1].append(d)
        else:
            out.append([d])
        prev_wanted = True
    return out


register_source(SourceSpec("groww", "Groww API", GrowwSource, uses_api=True))
register_source(SourceSpec("sample", "Sample (synthetic)", lambda _broker: SampleSource()))
