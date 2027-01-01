"""Gap scan: stocks whose pre-open price is far from the previous close.

NSE ends pre-open order entry at a random moment between 9:08 and 9:10 and finishes matching
by 9:12, so the scan runs after that. The whole Nifty 500 snapshot is saved first, because
NSE only shows the latest session.
"""

from __future__ import annotations

import logging
from datetime import datetime, time

from ..db import PreopenSnapshot
from ..scanner.nse import NseError
from . import sectors
from .actions import share_units
from .base import Result, Scan, ScanContext, ScanReport, circuit_flag, rank, register
from .news import NewsCheck
from .nse_files import Member
from .preopen import PreopenStore
from .prepare import Stock

log = logging.getLogger(__name__)

EARLIEST_CLOSE = time(9, 8)  # order entry can't end before this
READY = time(9, 12, 15)
MIN_COVERAGE = 0.9  # of the Nifty 500


@register
class GapScan(Scan):
    name = "gap"
    title = "Gap scan"
    help = "opening gaps after the pre-open price is set (run after 9:12)"
    first_run = READY

    def run(self, ctx: ScanContext) -> ScanReport:
        now = ctx.clock()
        if now < datetime.combine(ctx.session, READY):
            raise ValueError("The pre-open price is final at about 9:12. Run this after that")
        store = PreopenStore(ctx.db)
        members = ctx.files.universe()
        snapshot = take_snapshot(ctx, store, members, now)
        prepared = ctx.prepared()
        passing = [s for s in prepared.passing if s.symbol in snapshot]
        found = [s for s in passing if abs(gap_pct(snapshot[s.symbol])) >= ctx.cfg.gap_min_pct]
        minimum = ctx.cfg.preopen_min
        kept = [s for s in found if not minimum or snapshot[s.symbol].quantity > minimum]

        usual = {s.symbol: _usual_quantity(s, ctx, store) for s in kept}
        relative = bool(kept) and None not in usual.values()
        values = {
            s.symbol: snapshot[s.symbol].quantity / usual[s.symbol]
            if relative
            else snapshot[s.symbol].quantity / s.avg_volume * 100
            for s in kept
        }
        after = ctx.cal.news_window(ctx.session)[0]
        until = now if now.date() == ctx.session else datetime.combine(ctx.session, READY)
        news = NewsCheck(ctx.files, after, until, ctx.news_cfg)
        indices, index_note = sectors.opening_gaps(ctx.files, ctx.session, prepared.data_day)
        results = [
            _result(s, snapshot[s.symbol], values[s.symbol], indices, news, ctx) for s in kept
        ]
        saved = store.days_saved(ctx.session)
        notes = [
            f"{len(prepared.passing)} stocks pass the common filters, {len(found)} of them gap "
            f"at least {ctx.cfg.gap_min_pct:g}%",
            f"{len(snapshot)} of {len(members)} pre-open results saved; "
            f"sessions saved so far: {saved}",
        ]
        if minimum:
            notes.append(f"{len(found) - len(kept)} dropped: pre-open quantity <= {minimum:,.0f}")
        else:
            notes.append("preopen_min isn't set, so no gap is dropped for low pre-open quantity")
        if not relative:
            notes.append(
                f"Ranked by pre-open quantity as % of average daily volume until "
                f"{ctx.cfg.avg_volume_sessions} earlier sessions are saved"
            )
        if absent := [s.symbol for s in prepared.passing if s.symbol not in snapshot]:
            notes.append(f"No pre-open price: {', '.join(absent)}")
        if news.error:
            notes.append(f"News not checked: {news.error}")
        if index_note:
            notes.append(index_note[0].upper() + index_note[1:])
        return ScanReport(
            self.name,
            self.title,
            ctx.session,
            until,
            "x usual pre-open" if relative else "% of avg day",
            rank(results, ctx.cfg.sector_move_min),
            notes,
        )


def take_snapshot(
    ctx: ScanContext, store: PreopenStore, members: dict[str, Member], now: datetime
) -> dict[str, PreopenSnapshot]:
    """NSE's snapshot if it is this session's (saved at once), else the saved one."""
    as_of, quotes = ctx.files.preopen()
    if as_of.date() != ctx.session:
        if saved := store.day(ctx.session):
            return saved
        raise NseError(
            f"NSE's pre-open data is from {as_of:%d %b %Y %H:%M}, not {ctx.session:%d %b %Y}, "
            "and none is saved for that session"
        )
    if as_of.time() < EARLIEST_CLOSE:
        raise NseError(f"NSE's pre-open data is from {as_of:%H:%M}, before orders were matched")
    rows = [
        PreopenSnapshot(
            day=ctx.session,
            symbol=sym,
            price=q.price,
            previous_close=q.base_price,
            quantity=q.quantity,
            captured_at=now,
        )
        for sym, q in quotes.items()
        if sym in members
    ]
    if len(rows) < MIN_COVERAGE * len(members):
        raise NseError(f"NSE's pre-open data covers only {len(rows)} of {len(members)} stocks")
    store.save(rows)
    log.info("Saved %d pre-open results for %s", len(rows), ctx.session)
    return {r.symbol: r for r in rows}


def gap_pct(row: PreopenSnapshot) -> float:
    return (row.price / row.previous_close - 1) * 100


def _usual_quantity(stock: Stock, ctx: ScanContext, store: PreopenStore) -> float | None:
    """Average pre-open quantity of the last sessions, in today's share units. None until
    enough of them are saved."""
    n = ctx.cfg.avg_volume_sessions
    days = [ctx.cal.previous(ctx.session, k) for k in range(1, n + 1)]
    history = store.quantities(stock.symbol, days)
    if len(history) < n:
        return None
    total = sum(q * share_units(stock.actions, day, ctx.session) for day, q in history.items())
    return total / n if total else None


def _result(
    stock: Stock,
    row: PreopenSnapshot,
    value: float,
    indices: dict[str, float],
    news: NewsCheck,
    ctx: ScanContext,
) -> Result:
    gap = gap_pct(row)
    flags = list(stock.flags)
    if circuit := circuit_flag(
        row.price, row.previous_close, stock.band_pct, ctx.cfg.near_circuit_pct
    ):
        flags.append(circuit)
    if abs(row.previous_close / stock.previous_close - 1) > 0.001:
        flags.append(
            f"NSE's base price {row.previous_close:,.2f} differs from our adjusted "
            f"close {stock.previous_close:,.2f}"
        )
    return Result(
        stock=stock,
        price=row.price,
        gap_pct=gap,
        day_change_pct=gap,  # the pre-open price is the only trade so far
        volume=row.quantity,
        rank_value=value,
        nifty_pct=indices.get(sectors.NIFTY),
        sector_pct=indices.get(sectors.SECTOR_INDEX.get(stock.sector, "")),
        news=news.status(stock.symbol),
        flags=tuple(flags),
    )
