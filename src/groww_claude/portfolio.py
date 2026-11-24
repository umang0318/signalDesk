"""Portfolio-level rules that span tickers. Strategy-agnostic: a strategy opts in through
`Strategy.daily_loss_cap()`.

Daily loss cap: once the trades closed so far that day have lost `cap` rupees in total
(across all tickers), no new entries are taken that day. Trades already open run to
their normal exit.
"""

from __future__ import annotations

from collections import defaultdict


def cap_daily_loss_trades(trades: list, cap: float | None) -> tuple[list, list]:
    """Backtest trades (with entry_time, exit_time, pnl). Returns (kept, blocked)."""
    if not cap:
        return list(trades), []
    kept, blocked = [], []
    for t in sorted(trades, key=lambda t: (t.entry_time, t.symbol)):
        realised = sum(
            k.pnl
            for k in kept
            if k.exit_time.date() == t.entry_time.date() and k.exit_time <= t.entry_time
        )
        (blocked if realised <= -cap else kept).append(t)
    return kept, blocked


def cap_daily_loss_events(events: list[dict], cap: float | None) -> tuple[list[dict], dict]:
    """Live alert events (symbol, time, signal BUY/SELL, price, quantity) for one day.
    Returns (kept events, {symbol: time of the first blocked buy})."""
    if not cap:
        return list(events), {}
    realised = 0.0
    open_: dict[str, tuple[float, int]] = {}
    skipping: set[str] = set()
    blocked: dict[str, str] = {}
    kept: list[dict] = []
    for ev in sorted(events, key=lambda e: e["time"]):
        sym, sig = ev["symbol"], ev["signal"]
        if sig == "BUY":
            if sym in open_:
                kept.append(ev)
                continue
            if realised <= -cap:
                skipping.add(sym)
                blocked.setdefault(sym, ev["time"])
                continue
            skipping.discard(sym)
            open_[sym] = (ev["price"], ev["quantity"] or 0)
        elif sig == "SELL":
            if sym in skipping:
                continue  # exit of a blocked entry
            if sym in open_:
                price, qty = open_.pop(sym)
                realised += (ev["price"] - price) * qty
        kept.append(ev)
    return kept, blocked


def by_symbol(events: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for ev in events:
        out[ev["symbol"]].append(ev)
    return out
