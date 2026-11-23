"""Live strategy views: the ticker tiles/alerts scan and per-ticker chart data.

Strategy-agnostic: works with any registered Strategy and any candle source.
"""

from __future__ import annotations

import logging
import time as _time
from datetime import date, timedelta

from .marketdata import CandleStore
from .signals import label_signals
from .strategies import Strategy

log = logging.getLogger(__name__)


def _warm_start(strategy: Strategy, start: date) -> date:
    """Calendar date to load from so the strategy's indicators are warmed up."""
    return start - timedelta(days=strategy.lookback_days() * 7 // 5 + 4)


def scan(
    store: CandleStore, strategy: Strategy, symbols: list[str], show_shorts: bool = False
) -> dict:
    """Latest state of every ticker for a live strategy page. Short-sell calls are only
    included when `show_shorts` is on; they never imply a position."""
    today = store.clock().date()
    started = _time.monotonic()
    start = _warm_start(strategy, today)
    tiles, alerts, errors, hidden = [], [], {}, []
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
        for ts, row in todays.iterrows():
            alerts.append(
                {
                    "symbol": sym,
                    "time": ts.isoformat(sep=" ", timespec="minutes"),
                    "signal": row["label"],
                    "price": round(float(row["close"]), 2),
                    "quantity": strategy.size(float(row["close"])),
                }
            )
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
        if state == "SHORT" and not show_shorts:
            hidden.append(sym)
            continue
        tiles.append(
            {
                "symbol": sym,
                "side": state,
                "close": round(float(last["close"]), 2),
                "bar_time": last_ts.isoformat(sep=" ", timespec="minutes"),
                "quantity": strategy.size(float(last["close"])),
                "indicators": extra,
                "last_signal": next((a for a in reversed(alerts) if a["symbol"] == sym), None),
            }
        )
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
    return {"candles": candles, "lines": lines, "markers": markers}
