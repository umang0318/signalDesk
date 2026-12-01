"""Run next-open forecasts over a list of tickers: load candles, build the session
table, backtest every model walk-forward, and forecast the next open with the chosen one."""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd

from .. import trace
from ..marketdata import MARKET_CLOSE, CandleStore, trading_days
from . import all_models
from .base import OpenModel
from .features import FEATURES, daily_table
from .walkforward import LADDER, summarize, walk_forward

log = logging.getLogger(__name__)

# Rough rule of thumb for how often ±0.05% is hit; used only to word the verdict.
HONEST_NOTE = (
    "Overnight gaps are driven mostly by news and global markets after 15:30, which "
    "5-minute candles can't see. Treat any band narrower than the typical gap as luck."
)


def closed_sessions(bars: pd.DataFrame, now: datetime) -> set[date]:
    """Sessions that have finished by `now` (today counts only after 15:30)."""
    days = set(bars.index.date) if not bars.empty else set()
    return {d for d in days if d < now.date() or now.time() >= MARKET_CLOSE}


def load_window(store: CandleStore, symbol: str, sessions: int, now: datetime) -> pd.DataFrame:
    """About `sessions` trading days of 5-minute bars up to `now` (holidays come back
    empty, so a few spare days are added)."""
    end = now.date()
    start = end - timedelta(days=int(sessions * 1.45) + 7)
    return store.frame(symbol, start, end)


def next_weekday(d: date) -> date:
    return trading_days(d + timedelta(days=1), d + timedelta(days=7))[0]


def _verdict(summary: dict, baseline: dict | None, tol: float) -> str:
    if not summary.get("days"):
        return "Not enough history to backtest."
    hr = summary["hit_rate"]
    parts = [f"Within ±{tol:g}% on {summary['hits']} of {summary['days']} days ({hr:g}%)."]
    if baseline and baseline.get("days") and summary.get("mae_pct") is not None:
        diff = baseline["mae_pct"] - summary["mae_pct"]
        if diff > 0.005:
            parts.append(
                f"Average error {diff:.2f} percentage points lower than using the previous close."
            )
        else:
            parts.append("No better than simply using the previous close.")
    if summary["median_ae_pct"] > 2 * tol:
        parts.append(f"Typical miss is {summary['median_ae_pct']:.2f}%, far wider than ±{tol:g}%.")
    return " ".join(parts)


def forecast_symbol(
    store: CandleStore,
    symbol: str,
    models: list[OpenModel],
    chosen: str,
    window: int,
    test_days: int,
    tolerance_pct: float,
    now: datetime,
) -> tuple[dict, dict[str, list[dict]]]:
    """(result for the page, walk-forward rows of every model)."""
    bars = load_window(store, symbol, window + test_days + 2, now)
    table = daily_table(bars, closed_sessions(bars, now))
    out: dict = {"symbol": symbol, "sessions": len(table)}
    if len(table) < 2:
        out["error"] = "Not enough 5-minute candles (need at least 2 closed sessions)"
        return out, {}

    scored = {}
    for m in models:
        rows = walk_forward(table, m, window, test_days, tolerance_pct)
        scored[m.slug] = {"rows": rows, "summary": summarize(rows, tolerance_pct)}

    model = next(m for m in models if m.slug == chosen)
    last = table.iloc[-1]
    train = table.iloc[-window - 1 : -1].dropna(subset=["gap"])
    pred = model.predict(train, last)
    target = last["next_date"] if pd.notna(last["next_date"]) else next_weekday(table.index[-1])
    actual = float(last["next_open"]) if pd.notna(last["next_open"]) else None
    s = scored[chosen]["summary"]
    errs = np.abs([r["error_pct"] for r in scored[chosen]["rows"]])
    band = (
        {
            "p50_pct": round(float(np.quantile(errs, 0.5)), 3),
            "p80_pct": round(float(np.quantile(errs, 0.8)), 3),
        }
        if len(errs) >= 5
        else None
    )
    out.update(
        {
            "as_of": table.index[-1].isoformat(),
            "last_close": round(float(last["close"]), 2),
            "target_date": target.isoformat(),
            "predicted": round(pred, 2),
            "predicted_gap_pct": round((pred / float(last["close"]) - 1) * 100, 3),
            "tolerance_low": round(pred * (1 - tolerance_pct / 100), 2),
            "tolerance_high": round(pred * (1 + tolerance_pct / 100), 2),
            "band": band,
            "actual": actual,
            "actual_error_pct": round((pred / actual - 1) * 100, 4) if actual else None,
            "train_days": len(train),
            "features": {k: round(float(last[k]) * 100, 3) for k in FEATURES},
            "summary": s,
            "models": {k: v["summary"] for k, v in scored.items()},
            "rows": scored[chosen]["rows"],
            "verdict": _verdict(s, scored.get("prev_close", {}).get("summary"), tolerance_pct),
        }
    )
    return out, {k: v["rows"] for k, v in scored.items()}


def run_forecast(
    store: CandleStore,
    symbols: list[str],
    model: OpenModel,
    window: int = 30,
    test_days: int = 30,
    tolerance_pct: float = 0.05,
    now: datetime | None = None,
    model_defaults: dict | None = None,
) -> dict:
    """Forecast the next open for each ticker with `model`, and backtest every
    registered model on the same sessions (pooled over all tickers)."""
    if not symbols:
        raise ValueError("Pick a watchlist or enter symbols")
    if not 5 <= window <= 120:
        raise ValueError("Training window must be between 5 and 120 sessions")
    if not 1 <= test_days <= 120:
        raise ValueError("Backtest days must be between 1 and 120")
    if not 0 < tolerance_pct <= 5:
        raise ValueError("Tolerance must be between 0 and 5%")
    now = now or datetime.combine(date.today(), time(15, 45))
    models = [
        model if cls.slug == model.slug else cls.from_form({}, model_defaults)
        for cls in all_models()
    ]
    per_symbol, errors = [], {}
    pooled: dict[str, list[dict]] = {m.slug: [] for m in models}
    for sym in symbols:
        try:
            with trace.span("forecast.symbol", _sym=sym, models=len(models)):
                res, rows = forecast_symbol(
                    store, sym, models, model.slug, window, test_days, tolerance_pct, now
                )
        except Exception as exc:  # one bad ticker shouldn't sink the page
            log.warning("Next-open forecast failed for %s: %s", sym, exc)
            errors[sym] = str(exc)
            continue
        if "error" in res:
            errors[sym] = res["error"]
            continue
        per_symbol.append(res)
        for slug, r in rows.items():
            pooled[slug].extend(r)
    comparison = [
        {
            "slug": m.slug,
            "name": m.name,
            "description": m.description,
            **summarize(pooled[m.slug], tolerance_pct),
        }
        for m in models
    ]
    overall = summarize(pooled[model.slug], tolerance_pct)
    log.info(
        "Next-open forecast (%s, window %d, %d test days, ±%g%%): %d tickers, hit rate %s%%",
        model.slug,
        window,
        test_days,
        tolerance_pct,
        len(per_symbol),
        overall.get("hit_rate"),
    )
    return {
        "model": {"slug": model.slug, "name": model.name, "settings": model.settings},
        "window": window,
        "test_days": test_days,
        "tolerance_pct": tolerance_pct,
        "ladder": [str(b) for b in sorted({*LADDER, tolerance_pct})],
        "overall": overall,
        "verdict": _verdict(
            overall, summarize(pooled.get("prev_close", []), tolerance_pct), tolerance_pct
        ),
        "comparison": comparison,
        "symbols": per_symbol,
        "errors": errors,
        "note": HONEST_NOTE,
        "data_stats": store.stats.as_dict(),
    }
