"""Live strategy views: the ticker tiles/alerts scan and per-ticker chart data.

Strategy-agnostic: works with any registered Strategy and any candle source.
"""

from __future__ import annotations

import logging
import time as _time
from datetime import date, timedelta

from .charges import ChargeRates, round_trip
from .marketdata import CandleStore
from .signals import label_signals
from .strategies import Strategy

log = logging.getLogger(__name__)


def _warm_start(strategy: Strategy, start: date) -> date:
    """Calendar date to load from so the strategy's indicators are warmed up."""
    return start - timedelta(days=strategy.lookback_days() * 7 // 5 + 4)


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


def scan(
    store: CandleStore,
    strategy: Strategy,
    symbols: list[str],
    show_shorts: bool = False,
    rates: ChargeRates | None = None,
) -> dict:
    """Latest state of every ticker for a live strategy page. Short-sell calls are only
    included when `show_shorts` is on; they never imply a position."""
    today = store.clock().date()
    started = _time.monotonic()
    start = _warm_start(strategy, today)
    tiles, alerts, events, errors, hidden, hidden_tiles = [], [], [], {}, [], []
    latest_day: date | None = None
    for sym in symbols:
        try:
            bars = store.frame(sym, start, today)
        except Exception as exc:  # noqa: BLE001 - surfaced per ticker
            errors[sym] = str(exc)
            continue
        if bars.empty:
            errors[sym] = "No candles available"
            continue
        df = strategy.compute(bars)
        df["label"] = label_signals(df, strategy)
        last = df.iloc[-1]
        last_ts = df.index[-1]
        day = last_ts.date()
        latest_day = max(latest_day or day, day)
        wanted = df["label"].isin(["BUY", "SELL", "SHORT"] if show_shorts else ["BUY", "SELL"])
        todays = df[(df.index.date == day) & wanted]
        sym_events = [
            {
                "symbol": sym,
                "time": ts.isoformat(sep=" ", timespec="minutes"),
                "signal": row["label"],
                "price": round(float(row["close"]), 2),
                "quantity": strategy.size(float(row["close"])),
            }
            for ts, row in todays.iterrows()
        ]
        events.extend(sym_events)
        alerts.extend(pair_alerts(sym, sym_events, round(float(last["close"]), 2), rates))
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
        # Positions are intraday, so only the latest session's calls count; before the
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
            "last_signal": next((e for e in reversed(events) if e["symbol"] == sym), None),
        }
        if state == "SHORT" and not show_shorts:
            hidden.append(sym)
            hidden_tiles.append(tile)
            continue
        tiles.append(tile)
    alerts.sort(key=lambda a: a["time"], reverse=True)
    for sym, err in errors.items():
        log.warning("Scan %s: %s skipped: %s", strategy.slug, sym, err)
    log.info(
        "Scan %s: %d tickers, %d shown, %d short-side hidden, %d alerts, %d API requests, %.1fs",
        strategy.slug,
        len(symbols),
        len(tiles),
        len(hidden),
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
        "as_of": latest_day.isoformat() if latest_day else None,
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
    df = strategy.compute(store.frame(symbol, warm, end))
    df["label"] = label_signals(df, strategy)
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
    markers = [{"time": epoch(ts), "signal": lab} for ts, lab in df["label"].items() if lab in keep]
    return {"candles": candles, "volume": volume, "lines": lines, "markers": markers}
