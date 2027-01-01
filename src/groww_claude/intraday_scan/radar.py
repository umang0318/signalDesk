"""Volume radar: stocks trading far more than usual for the time of day, and moving.

Volume so far comes from closed 5-minute candles and is compared with the same time of day
over the last 20 sessions. It stops at 15:15: until 6 Dec 2026 F&O stocks had their closing
auction from about then, so later volumes aren't comparable.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta

from ..broker import BrokerError, LoginError
from ..marketdata import BAR
from ..scanner.volume import VolumeReading, measure
from . import sectors
from .actions import adjust
from .base import Result, Scan, ScanContext, ScanReport, StaleData, circuit_flag, rank, register
from .news import NOT_CHECKED, NewsCheck
from .prepare import Stock

log = logging.getLogger(__name__)

EXCHANGE = "NSE_"  # how candles are stored
START, STOP = time(9, 20), time(15, 15)
SETTLE = timedelta(seconds=15)  # Groww needs a moment to finish a candle
PRICE_MARGIN = 0.5  # % points; live prices run ahead of the last closed candle
MAX_FAILURES = 3  # in a row, then Groww is treated as down


@register
class VolumeRadar(Scan):
    name = "radar"
    title = "Volume radar"
    help = "unusual volume for the time of day, with a price move (9:20 to 15:15)"
    first_run = (datetime.combine(date.min, START) + SETTLE).time()
    every = BAR
    last_run = (datetime.combine(date.min, STOP) + SETTLE).time()

    def warm_up(self, ctx: ScanContext) -> None:
        """Log in early, so a missing key or approval shows well before 9:20, and download past
        candles, so that the first round only needs today's."""
        stocks = ctx.prepared().passing
        _worth_checking(stocks, ctx)
        first = ctx.cal.previous(ctx.session, ctx.cfg.avg_volume_sessions)
        last = ctx.cal.previous(ctx.session)
        _each(stocks, lambda s: ctx.candles.frame(EXCHANGE + s.symbol, first, last))

    def run(self, ctx: ScanContext) -> ScanReport:
        if ctx.clock() < datetime.combine(ctx.session, START):
            raise ValueError("The first 5-minute candle closes at 9:20. Run this after that")
        prepared = ctx.prepared()
        chosen, price_note = _worth_checking(prepared.passing, ctx)
        readings: dict[str, tuple[VolumeReading, float]] = {}
        unread: dict[str, str] = {}

        def read(stock: Stock) -> None:
            found = _read(stock, ctx)
            if isinstance(found, str):
                unread[stock.symbol] = found
            else:
                readings[stock.symbol] = found

        unread |= _each(chosen, read)
        if len(unread) > max(2, len(chosen) // 10):
            raise StaleData(
                f"No usable candles for {len(unread)} of {len(chosen)} stocks "
                f"(for example {_listed(dict(list(unread.items())[:3]))})"
            )
        cfg = ctx.cfg
        busy = [s for s in chosen if s.symbol in readings and _busy(readings[s.symbol][0], cfg)]
        kept = [
            s for s in busy if abs(_move(s, readings[s.symbol][0])) >= cfg.volradar_min_move_pct
        ]
        until = _cutoff(ctx)
        notes = [
            f"{len(prepared.passing)} stocks pass the common filters, {len(chosen)} checked for "
            f"volume, {len(busy)} of them at {cfg.volradar_multiple:g}x or more, {len(kept)} of "
            f"those moved at least {cfg.volradar_min_move_pct:g}%",
            price_note,
        ]
        if unread:
            notes.append(f"Not checked: {_listed(unread)}")
        indices, index_note = sectors.changes_at(ctx.files, ctx.session, prepared.data_day, until)
        if index_note:
            notes.append(index_note[0].upper() + index_note[1:])
        news = None
        if kept:
            after = ctx.cal.news_window(ctx.session)[0]
            news = NewsCheck(ctx.files, after, until, ctx.news_cfg)
            if news.error:
                notes.append(f"News not checked: {news.error}")
        results = [_result(s, *readings[s.symbol], indices, news, ctx) for s in kept]
        return ScanReport(
            self.name,
            self.title,
            ctx.session,
            until,
            "x usual volume",
            rank(results, cfg.sector_move_min),
            notes,
        )


def _cutoff(ctx: ScanContext) -> datetime:
    """Nothing after this counts, whatever is already stored."""
    return min(ctx.clock(), datetime.combine(ctx.session, STOP))


def _each(stocks: list[Stock], work) -> dict[str, str]:
    """Run `work` per stock. {ticker: error} for single failures; raises if Groww is down."""
    failed: dict[str, str] = {}
    in_a_row = 0
    for s in stocks:
        try:
            work(s)
            in_a_row = 0
        except LoginError:
            raise
        except BrokerError as exc:
            failed[s.symbol] = str(exc)
            in_a_row += 1
            if in_a_row >= MAX_FAILURES:
                raise
    return failed


def _worth_checking(stocks: list[Stock], ctx: ScanContext) -> tuple[list[Stock], str]:
    """Stocks whose live price has moved enough, else all: candle requests are scarce."""
    everything = "Live prices not used, so every stock's candles were read"
    live = ctx.clock() < datetime.combine(ctx.session, STOP) + BAR
    if ctx.prices is None or not live or not stocks:
        return stocks, everything
    try:
        prices = ctx.prices([s.symbol for s in stocks])
    except LoginError:
        raise
    except BrokerError as exc:
        log.warning("Live prices not available: %s", exc)
        return stocks, f"{everything} ({exc})"
    moves = {
        s.symbol: (prices[s.symbol] / s.previous_close - 1) * 100
        for s in stocks
        if prices.get(s.symbol)
    }
    if sum(m != 0 for m in moves.values()) < len(stocks) / 2:
        return stocks, f"{everything} (Groww's prices look old or incomplete)"
    enough = ctx.cfg.volradar_min_move_pct - PRICE_MARGIN
    chosen = [s for s in stocks if abs(moves.get(s.symbol, enough)) >= enough]
    return chosen, "Live prices picked the stocks whose candles were read"


def _read(stock: Stock, ctx: ScanContext) -> tuple[VolumeReading, float] | str:
    """(volume reading, day's open), or why there is none."""
    n = ctx.cfg.avg_volume_sessions
    bars = ctx.candles.frame(EXCHANGE + stock.symbol, ctx.cal.previous(ctx.session, n), ctx.session)
    until = _cutoff(ctx)
    bars = bars[bars.index <= until - BAR]
    if bars.empty:
        return "no candles"
    bars = adjust(bars, list(stock.actions), ctx.session)
    reading = measure(bars, ctx.session, n, n)
    if reading is None:
        return "no candle today"
    if reading.ratio is None:
        return f"only {reading.sessions} of {n} past sessions"
    newest = until.replace(minute=until.minute // 5 * 5, second=0, microsecond=0)
    if reading.as_of < newest - BAR:
        return f"last candle ended {reading.as_of:%H:%M}"
    day_open = bars.loc[bars.index.date == ctx.session, "open"].iloc[0]
    return reading, float(day_open)


def _busy(r: VolumeReading, cfg) -> bool:
    return r.ratio >= cfg.volradar_multiple


def _move(stock: Stock, r: VolumeReading) -> float:
    """From NSE's official previous close, adjusted for splits and bonuses."""
    return (r.price / stock.previous_close - 1) * 100


def _listed(reasons: dict[str, str]) -> str:
    return "; ".join(f"{sym}: {why}" for sym, why in reasons.items())


def _result(
    stock: Stock,
    r: VolumeReading,
    day_open: float,
    indices: dict[str, float],
    news: NewsCheck | None,
    ctx: ScanContext,
) -> Result:
    near = ctx.cfg.near_circuit_pct
    circuit = circuit_flag(r.price, stock.previous_close, stock.band_pct, near)
    return Result(
        stock=stock,
        price=r.price,
        gap_pct=(day_open / stock.previous_close - 1) * 100,
        day_change_pct=_move(stock, r),
        volume=r.volume,
        rank_value=r.ratio,
        nifty_pct=indices.get(sectors.NIFTY),
        sector_pct=indices.get(sectors.SECTOR_INDEX.get(stock.sector, "")),
        news=news.status(stock.symbol) if news else NOT_CHECKED,
        flags=(*stock.flags, circuit) if circuit else stock.flags,
        as_of=r.as_of,
    )
