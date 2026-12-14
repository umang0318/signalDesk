"""Adapter between SignalDesk and the standalone prediction agent (packages/prediction-agent).

The agent knows nothing about Groww, the database or our forecast models; it takes a
`PredictionInput`. This module builds one from our candle cache (daily sessions + the last
session's 5-minute candles) and attaches every next-open model (forecast/) as a baseline
with its walk-forward record. The page then sends it to the agent process over HTTP
(`prediction_agent.client.AgentClient`). Dependency points one way: app -> agent contract.
"""

from __future__ import annotations

import logging
from datetime import datetime

import pandas as pd
from prediction_agent.contract import (
    BaselineForecast,
    Candle,
    Instrument,
    PredictionInput,
    PredictionOptions,
    Session,
)

from . import trace
from .forecast import all_models
from .forecast.base import OpenModel
from .forecast.features import daily_table
from .forecast.service import closed_sessions, load_window, next_weekday
from .forecast.walkforward import summarize, walk_forward
from .marketdata import CandleStore

log = logging.getLogger(__name__)

DEFAULT_URL = "http://127.0.0.1:5051"


def _sessions(bars: pd.DataFrame, table: pd.DataFrame) -> list[Session]:
    vol = bars.groupby(bars.index.date)["volume"].sum()
    return [
        Session(
            date=d,
            open=float(r["open"]),
            high=float(r["high"]),
            low=float(r["low"]),
            close=float(r["close"]),
            volume=float(vol.get(d, 0.0)),
            vwap=float(r["vwap"]) if r["vwap"] > 0 else None,
        )
        for d, r in table.iterrows()
    ]


def _baselines(table, models: list[OpenModel], window, test_days, tol) -> list[BaselineForecast]:
    last = table.iloc[-1]
    train = table.iloc[-window - 1 : -1].dropna(subset=["gap"])
    out = []
    for m in models:
        s = summarize(walk_forward(table, m, window, test_days, tol), tol)
        out.append(
            BaselineForecast(
                model=m.slug,
                description=m.description[:300],
                predicted=round(float(m.predict(train, last)), 4),
                backtest_days=s["days"],
                hit_rate_pct=s.get("hit_rate"),
                mae_pct=s.get("mae_pct"),
                median_abs_error_pct=s.get("median_ae_pct"),
                p80_abs_error_pct=s.get("p80_ae_pct"),
                bias_pct=s.get("bias_pct"),
                direction_right_pct=s.get("direction_rate"),
            )
        )
    return out


def instrument(
    store: CandleStore,
    symbol: str,
    now: datetime,
    window: int,
    test_days: int,
    tolerance_pct: float,
    models: list[OpenModel] | None,
    intraday_bars: int,
) -> Instrument:
    """One symbol's data as the agent contract wants it. Raises ValueError if too thin."""
    with trace.span("prediction.instrument", _sym=symbol, baselines=bool(models)):
        bars = load_window(store, symbol, window + test_days + 2, now)
        table = daily_table(bars, closed_sessions(bars, now))
        if len(table) < 2:
            raise ValueError("Not enough 5-minute candles (need at least 2 closed sessions)")
        last_day = table.index[-1]
        last = table.iloc[-1]
        day_bars = bars[bars.index.date == last_day].tail(intraday_bars)
        return Instrument(
            symbol=symbol,
            exchange=symbol.split("_", 1)[0],
            sessions=_sessions(bars, table),
            intraday=[
                Candle(
                    ts=ts.to_pydatetime(),
                    open=float(r["open"]),
                    high=float(r["high"]),
                    low=float(r["low"]),
                    close=float(r["close"]),
                    volume=float(r["volume"]),
                )
                for ts, r in day_bars.iterrows()
            ],
            baselines=_baselines(table, models, window, test_days, tolerance_pct) if models else [],
            target_date=last["next_date"]
            if pd.notna(last["next_date"])
            else next_weekday(last_day),
        )


def build_input(
    store: CandleStore,
    symbols: list[str],
    *,
    now: datetime,
    window: int = 30,
    test_days: int = 30,
    tolerance_pct: float = 0.05,
    model_defaults: dict | None = None,
    context_symbols: list[str] | None = None,
    intraday_bars: int = 24,
    web_search: bool = False,
    notes: str | None = None,
) -> tuple[PredictionInput | None, dict[str, str]]:
    """(input for the agent or None if no symbol had data, {symbol: why skipped})."""
    if not symbols:
        raise ValueError("Pick a watchlist or enter symbols")
    if len(symbols) > 25:
        raise ValueError("The agent takes at most 25 tickers at a time")
    models = [cls.from_form({}, model_defaults or {}) for cls in all_models()]
    instruments, errors = [], {}
    for sym in symbols:
        try:
            instruments.append(
                instrument(store, sym, now, window, test_days, tolerance_pct, models, intraday_bars)
            )
        except Exception as exc:  # one bad ticker shouldn't sink the request
            log.warning("Agent input for %s failed: %s", sym, exc)
            errors[sym] = str(exc)
    if not instruments:
        return None, errors
    context = []
    for sym in context_symbols or []:
        if sym in symbols:
            continue
        try:
            context.append(instrument(store, sym, now, window, 0, tolerance_pct, None, 12))
        except Exception as exc:  # context is optional
            log.info("Agent context %s unavailable: %s", sym, exc)
    data = PredictionInput(
        as_of=now,
        instruments=instruments,
        context=context[:5],
        options=PredictionOptions(
            web_search=web_search, notes=notes or None, tolerance_pct=tolerance_pct
        ),
    )
    return data, errors
