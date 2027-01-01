"""Everything a scan needs before a session opens, from data published before it.

`prepare(session)` reads files dated up to the previous session only, so running it for a
past date gives what was known that morning. The exception is the Nifty 500 list.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time

import pandas as pd

from ..marketdata import MARKET_CLOSE
from ..scanner.calendar import TradingCalendar
from ..scanner.nse import NotPublished, NseError
from . import actions as corporate
from .config import ScanConfig
from .daily import DailyStore
from .filters import PASS, Verdict, judge
from .indicators import atr, average_volume
from .nse_files import TRADE_TO_TRADE, Member, NseFiles

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Stock:
    symbol: str
    name: str
    sector: str
    size: str | None  # Large / Mid / Small Cap
    series: str | None
    band_pct: float | None  # None = no fixed price band
    previous_close: float | None  # in the session's share units (after splits and bonuses)
    avg_volume: float | None
    atr: float | None
    atr_pct: float | None
    market_cap: float | None  # crore
    flags: tuple[str, ...]
    verdict: Verdict
    actions: tuple[corporate.Action, ...] = ()  # splits, bonuses... up to the session


@dataclass(frozen=True)
class Prepared:
    session: date
    data_day: date  # newest daily file used
    stocks: list[Stock]
    size_list: date | None
    candles_added: int
    files_downloaded: int

    @property
    def passing(self) -> list[Stock]:
        return [s for s in self.stocks if s.verdict.status == PASS]


def upcoming_session(now: datetime, cal: TradingCalendar) -> date:
    """Today until the close, then the next trading day."""
    today = now.date()
    return today if cal.is_trading_day(today) and now.time() < MARKET_CLOSE else cal.next(today)


def calendar_for(files: NseFiles, day: date) -> TradingCalendar:
    """Covers the history before `day` and, late in December, the start of the next year."""
    years = {day.year}
    if day.month <= 4:
        years.add(day.year - 1)
    holidays = files.holidays_in(years)
    if day.month == 12 and day.day >= 25:
        try:
            holidays += files.holidays_in([day.year + 1])
        except NseError as exc:
            log.warning("Next year's holidays aren't available: %s", exc)
    return TradingCalendar(holidays)


def prepare(
    session: date, cal: TradingCalendar, files: NseFiles, store: DailyStore, cfg: ScanConfig
) -> Prepared:
    if not cal.is_trading_day(session):
        raise ValueError(f"{session:%d %b %Y} isn't a trading day")
    downloads = files.downloads
    days = [cal.previous(session, n) for n in range(cfg.history_sessions, 0, -1)]
    last = days[-1]
    members = files.universe()
    try:
        added = store.sync(members, days, files.prices)
        bands, surveillance = files.bands(last), files.surveillance(last)
        caps = files.daily(last)
    except NotPublished as exc:
        raise NseError(
            f"NSE's daily files up to {last:%d %b %Y} aren't all available. They come out in "
            f"the evening after each session. ({exc})"
        ) from None
    acts = corporate.parse(files.corporate_actions(days[0], session))
    sizes = files.sizes(session)
    frames = store.frames(members, days[0], last)
    stocks = [
        _stock(
            sym,
            member,
            frames.get(sym),
            [a for a in acts.get(sym, []) if a.ex_date <= session],
            bands.get(sym),
            surveillance.get(sym),
            caps.get(sym),
            sizes[1] if sizes else {},
            session,
            last,
            cfg,
        )
        for sym, member in sorted(members.items())
    ]
    result = Prepared(
        session, last, stocks, sizes[0] if sizes else None, added, files.downloads - downloads
    )
    log.info(
        "Prepared %s from data up to %s: %d of %d stocks pass, %d daily candles added",
        session,
        last,
        len(result.passing),
        len(stocks),
        added,
    )
    return result


def _stock(
    symbol: str,
    member: Member,
    bars: pd.DataFrame | None,
    acts: list[corporate.Action],
    listing: tuple[str, float | None] | None,
    watched: tuple[str, ...] | None,
    cap: tuple[float, float] | None,
    sizes: dict[str, str],
    session: date,
    last: date,
    cfg: ScanConfig,
) -> Stock:
    flags = [a.label for a in acts]
    close = volume = value = None
    if bars is None or bars.index[-1] != datetime.combine(last, time.min):
        flags.append(f"no trades on {last:%d %b}")
    else:
        bars = corporate.adjust(bars, acts, session)
        no_gap_on = {a.ex_date for a in acts if a.factor is None}
        close = float(bars["close"].iloc[-1])
        volume = average_volume(bars, cfg.avg_volume_sessions)
        value = atr(bars, cfg.atr_sessions, no_gap_on)
        if volume is None or value is None:
            flags.append(f"only {len(bars)} sessions of history")
    if listing is None:
        flags.append("series and price band unknown")
    if watched is None:
        flags.append("ASM/GSM not checked")
    if cap is None:
        flags.append("market cap missing")
    atr_pct = value / close * 100 if value is not None and close else None
    market_cap = cap[1] if cap else None
    trade_to_trade = None if listing is None else listing[0] in TRADE_TO_TRADE
    return Stock(
        symbol=symbol,
        name=member.name,
        sector=member.sector,
        size=sizes.get(symbol) or sizes.get(member.isin),
        series=listing[0] if listing else None,
        band_pct=listing[1] if listing else None,
        previous_close=close,
        avg_volume=volume,
        atr=value,
        atr_pct=atr_pct,
        market_cap=market_cap,
        flags=(*(watched or ()), *flags),
        verdict=judge(trade_to_trade, close, volume, atr_pct, market_cap, cfg),
        actions=tuple(acts),
    )
