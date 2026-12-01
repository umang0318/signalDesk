"""Live strategy views: the ticker tiles/alerts scan and per-ticker chart data.

Strategy-agnostic: works with any registered Strategy and any candle source.
"""

from __future__ import annotations

import logging
import time as _time
from datetime import date, timedelta

from . import trace
from .charges import ChargeRates, round_trip
from .marketdata import CandleStore
from .portfolio import by_symbol, cap_daily_loss_events
from .signals import label_signals
from .strategies import Strategy

log = logging.getLogger(__name__)


def _warm_start(strategy: Strategy, start: date) -> date:
    """Calendar date to load from so the strategy's indicators are warmed up."""
    return start - timedelta(days=strategy.lookback_days() * 7 // 5 + 4)


def _load_references(store, strategy, start, end, errors) -> None:
    from .backtest import load_references  # shared with the backtester

    load_references(store, strategy, start, end, errors)


def _event(sym: str, ts, row, strategy: Strategy) -> dict:
    """One labelled candle as an alert event. A strategy may price its exit (stop or
    target inside the candle) and size its entry; otherwise close and `size()` apply."""
    price = float(row["close"])
    exit_px = row.get("exit_price", float("nan"))
    if row["label"] == "SELL" and exit_px == exit_px:
        price = float(exit_px)
    qty = row.get("quantity", float("nan"))
    quantity = int(qty) if row["label"] == "BUY" and qty == qty else strategy.size(price)
    ev = {
        "symbol": sym,
        "time": ts.isoformat(sep=" ", timespec="minutes"),
        "signal": row["label"],
        "price": round(price, 2),
        "quantity": quantity,
    }
    for col in ("stop", "target", "exit_reason"):
        val = row.get(col)
        if val is not None and val == val and val != "":
            ev[col] = round(float(val), 2) if col != "exit_reason" else str(val)
    return ev


def pair_alerts(
    symbol: str, events: list[dict], last_price: float, rates: ChargeRates | None
) -> list[dict]:
    """Turn one ticker's events for the day into alert rows. A BUY and the SELL (exit)
    that follows it become one row with gross P&L, estimated charges and net P&L.
    A BUY not yet exited is "open", valued at the last price. SHORT calls stay separate.
    Extra BUY calls while a buy is already open don't start a new row."""
    rows: list[dict] = []
    open_row: dict | None = None

    def settle(row: dict, exit_price: float) -> None:
        qty, buy = row["quantity"], row["buy_price"]
        gross = round((exit_price - buy) * qty, 2)
        charges = round_trip(rates, symbol, qty, buy, exit_price)["total"] if rates else 0.0
        row.update(gross_pnl=gross, charges=round(charges, 2), net_pnl=round(gross - charges, 2))

    for ev in events:
        if ev["signal"] == "BUY" and open_row is None:
            open_row = {
                "symbol": symbol,
                "signal": "BUY",
                "status": "open",
                "time": ev["time"],
                "buy_time": ev["time"],
                "buy_price": ev["price"],
                "quantity": ev["quantity"],
                "price": ev["price"],
                "exit_time": None,
                "exit_price": None,
            }
            rows.append(open_row)
        elif ev["signal"] == "SELL" and open_row is not None:
            open_row.update(
                signal="EXIT",
                status="closed",
                time=ev["time"],
                exit_time=ev["time"],
                exit_price=ev["price"],
                price=ev["price"],
            )
            settle(open_row, ev["price"])
            open_row = None
        elif ev["signal"] == "SHORT":
            rows.append(
                {
                    "symbol": symbol,
                    "signal": "SHORT",
                    "status": "info",
                    "time": ev["time"],
                    "price": ev["price"],
                    "quantity": ev["quantity"],
                }
            )
    if open_row is not None and open_row["quantity"]:
        # Not exited yet: what it would be worth at the last price (charges estimated
        # as if sold now).
        settle(open_row, last_price)
        open_row["last_price"] = last_price
    return rows


def session_day(store: CandleStore) -> date:
    """The trading session live views show: today (IST, from the store's clock).

    Live pages never fall back to an earlier session. On a new day, before a ticker's
    first candle of the day has closed (pre-open, weekends, holidays), the ticker is not
    shown at all, rather than showing the previous day's state and signals. Earlier
    days stay available through charts and backtests."""
    return store.clock().date()


def _scan_frame(store, strategy, sym, start, today, errors, waiting):
    """Load one ticker's bars and run the strategy on them; None if it can't be shown."""
    try:
        bars = store.frame(sym, start, today)
    except Exception as exc:  # noqa: BLE001 - surfaced per ticker
        errors[sym] = str(exc)
        return None
    if bars.empty:
        errors[sym] = "No candles available"
        return None
    if bars.index[-1].date() != today:
        # Nothing from today yet: don't carry the previous session's state over.
        waiting.append(sym)
        return None
    return compute_and_label(strategy, bars)


def compute_and_label(strategy: Strategy, bars):
    """strategy.compute (indicators + raw +1/-1 signals), then label_signals (BUY/SELL/SHORT)."""
    with trace.span("strategy.compute", _slug=strategy.slug, bars=len(bars)):
        df = strategy.compute(bars)
    with trace.span("signals.label") as sp:
        df["label"] = label_signals(df, strategy)
        sp["calls"] = int((df["label"] != "").sum())
    return df


def scan(
    store: CandleStore,
    strategy: Strategy,
    symbols: list[str],
    show_shorts: bool = False,
    rates: ChargeRates | None = None,
) -> dict:
    """Today's state of every ticker for a live strategy page. Short-sell calls are only
    included when `show_shorts` is on; they never imply a position.

    Only today's session drives what is shown (see `session_day`): earlier days are
    loaded only to warm up indicators. Tickers with no candle yet today are listed in
    `waiting` instead of getting a tile."""
    today = session_day(store)
    started = _time.monotonic()
    start = _warm_start(strategy, today)
    tiles, alerts, events, errors, hidden, hidden_tiles = [], [], [], {}, [], []
    notes: list[str] = []
    waiting: list[str] = []
    last_close: dict[str, float] = {}
    trace.event(
        "scan.plan",
        strategy=strategy.slug,
        symbols=len(symbols),
        session=today,
        warm_from=start,
        refs=",".join(strategy.reference_symbols()) or None,
    )
    _load_references(store, strategy, start, today, errors)
    for sym in symbols:
        with trace.span("scan.symbol", _sym=sym) as sp:
            df = _scan_frame(store, strategy, sym, start, today, errors, waiting)
            sp["result"] = "ok" if df is not None else "waiting" if sym in waiting else "error"
        if df is None:
            continue
        last = df.iloc[-1]
        last_ts = df.index[-1]
        day = today
        wanted = df["label"].isin(["BUY", "SELL", "SHORT"] if show_shorts else ["BUY", "SELL"])
        todays = df[(df.index.date == day) & wanted]
        sym_events = [_event(sym, ts, row, strategy) for ts, row in todays.iterrows()]
        events.extend(sym_events)
        last_close[sym] = round(float(last["close"]), 2)
        extra = {
            ind.column: (
                None if df[ind.column].isna().iloc[-1] else round(float(df[ind.column].iloc[-1]), 2)
            )
            for ind in strategy.indicators
        }
        # What the ticker means for a long-only trader right now:
        #   BUY   - latest call is a buy (or, before any call, price is above the SMA)
        #   SELL  - latest call is an exit of a long bought that day
        #   SHORT - latest call is a short-sell call (or, before any call, price below SMA)
        # Positions are intraday, so only today's calls count; before the
        # first call of the day the tile follows price vs the SMA.
        labelled = df.loc[(df["label"] != "") & (df.index.date == day), "label"]
        fallback = "BUY" if int(last["side"]) > 0 else "SHORT"
        state = labelled.iloc[-1] if len(labelled) else fallback
        tile = {
            "symbol": sym,
            "side": state,
            "close": round(float(last["close"]), 2),
            "bar_time": last_ts.isoformat(sep=" ", timespec="minutes"),
            "quantity": strategy.size(float(last["close"])),
            "indicators": extra,
        }
        if state == "SHORT" and not show_shorts:
            hidden.append(sym)
            hidden_tiles.append(tile)
            continue
        tiles.append(tile)
    # Portfolio rules across tickers (e.g. a daily loss cap), then one alert row per trade.
    if waiting:
        notes.append(
            f"No candles yet today ({today:%a %d %b}) for {len(waiting)} ticker(s); "
            "they appear once the first 5-minute candle closes (09:20 IST on trading "
            "days). The previous session's signals are not carried over."
        )
    trace.event("scan.portfolio", events=len(events), cap=strategy.daily_loss_cap())
    events, blocked = cap_daily_loss_events(events, strategy.daily_loss_cap())
    if blocked:
        first = min(blocked.values())
        notes.append(
            f"Daily loss cap of ₹{strategy.daily_loss_cap():,.0f} reached; "
            f"buy calls from {first[11:]} on are suppressed ({', '.join(sorted(blocked))})."
        )
    per_sym = by_symbol(events)
    for sym, sym_events in per_sym.items():
        alerts.extend(pair_alerts(sym, sym_events, last_close[sym], rates))
    for tile in tiles + hidden_tiles:
        mine = per_sym.get(tile["symbol"], [])
        tile["last_signal"] = mine[-1] if mine else None
        if tile["symbol"] in blocked:
            tile["note"] = f"Buy at {blocked[tile['symbol']][11:]} skipped: daily loss cap"
    alerts.sort(key=lambda a: a["time"], reverse=True)
    for sym, err in errors.items():
        log.warning("Scan %s: %s skipped: %s", strategy.slug, sym, err)
    log.info(
        "Scan %s: %d tickers, %d shown, %d short-side hidden, %d waiting, %d alerts, "
        "%d API requests, %.1fs",
        strategy.slug,
        len(symbols),
        len(tiles),
        len(hidden),
        len(waiting),
        len(alerts),
        store.stats.requests,
        _time.monotonic() - started,
    )
    return {
        "data_stats": store.stats.as_dict(),
        "tiles": tiles,
        "hidden_short": hidden,
        "hidden_tiles": hidden_tiles,
        "alerts": alerts,
        "errors": errors,
        "notes": notes,
        "waiting": waiting,
        "as_of": today.isoformat(),
    }


def chart_data(
    store: CandleStore,
    strategy: Strategy,
    symbol: str,
    start: date,
    end: date,
    show_shorts: bool = False,
) -> dict:
    warm = _warm_start(strategy, start)
    _load_references(store, strategy, warm, end, {})
    df = compute_and_label(strategy, store.frame(symbol, warm, end))
    df = df[df.index.date >= start]

    def epoch(ts) -> int:  # lightweight-charts wants UTC seconds; we label bars in IST
        return int(ts.timestamp())

    candles = [
        {"time": epoch(ts), "open": r.open, "high": r.high, "low": r.low, "close": r.close}
        for ts, r in df.iterrows()
    ]
    # Volume bars, coloured like their candle (up = close >= open).
    volume = [
        {"time": epoch(ts), "value": float(r.volume or 0), "up": bool(r.close >= r.open)}
        for ts, r in df.iterrows()
    ]
    lines = {
        ind.column: {
            "label": ind.label,
            "color": ind.color,
            "data": [
                {"time": epoch(ts), "value": round(float(v), 2)}
                for ts, v in df[ind.column].items()
                if v == v
            ],
        }
        for ind in strategy.indicators
    }
    keep = {"BUY", "SELL", "SHORT"} if show_shorts else {"BUY", "SELL"}
    markers, trades = [], []
    for ts, row in df[df["label"].isin(keep)].iterrows():
        ev = _event(symbol, ts, row, strategy)
        markers.append(
            {
                "time": epoch(ts),
                "signal": ev["signal"],
                "price": ev["price"],
                "reason": ev.get("exit_reason", ""),
            }
        )
    for t in _chart_trades(df, strategy):
        trades.append(
            {
                **t,
                "entry_time": epoch(t["entry_time"]),
                "exit_time": epoch(t["exit_time"]) if t["exit_time"] is not None else None,
            }
        )
    return {
        "candles": candles,
        "volume": volume,
        "lines": lines,
        "markers": markers,
        "trades": trades,
    }


def _chart_trades(df, strategy: Strategy) -> list[dict]:
    """Long trades as the chart should draw them: buy candle -> exit candle, with the
    strategy's stop/target when it gives them. The last one may still be open."""
    sq = strategy.square_off()
    out: list[dict] = []
    cur: dict | None = None
    prev = None
    for ts, row in df.iterrows():
        if cur is not None and (ts.date() != cur["entry_time"].date() or ts.time() > sq):
            # Day ended / squared off without a sell call: closed at the square-off candle.
            end_ts, end_row = prev
            cur.update(exit_time=end_ts, exit_price=round(float(end_row["close"]), 2))
            cur.update(reason="square-off", open=False)
            out.append(cur)
            cur = None
        lab = row["label"]
        if lab == "BUY" and cur is None:
            ev = _event("", ts, row, strategy)
            cur = {
                "entry_time": ts,
                "entry_price": ev["price"],
                "quantity": ev["quantity"],
                "stop": ev.get("stop"),
                "target": ev.get("target"),
                "exit_time": None,
                "exit_price": None,
                "reason": "",
                "open": True,
            }
        elif lab == "SELL" and cur is not None:
            ev = _event("", ts, row, strategy)
            cur.update(exit_time=ts, exit_price=ev["price"], open=False)
            cur["reason"] = ev.get("exit_reason", "sell signal")
            out.append(cur)
            cur = None
        prev = (ts, row)
    if cur is not None:
        out.append(cur)
    return out
