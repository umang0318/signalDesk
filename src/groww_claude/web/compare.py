"""Compare API: run several strategies (each with its own params) over the same tickers
and return the union / intersection / differences of the tickers they report."""

from __future__ import annotations

from flask import Blueprint, request

from .. import watchlist as wl
from ..compare import run_compare
from .common import (
    KNOWN_ERRORS,
    fail,
    flag,
    ok,
    parse_date,
    source_from,
    split_symbols,
    strategy_from,
    svc,
    symbols_for_watchlist,
)
from .strategies import MAX_BACKTEST_DAYS

bp = Blueprint("compare", __name__, url_prefix="/api")

MAX_RUNS = 10


@bp.post("/compare")
def compare():
    services = svc()
    body = request.get_json(silent=True) or {}
    try:
        picked = body.get("runs") or []
        if not picked:
            raise ValueError("Pick at least one strategy to compare")
        if len(picked) > MAX_RUNS:
            raise ValueError(f"Compare at most {MAX_RUNS} strategies at a time")
        strategies = [strategy_from(r.get("strategy", ""), r.get("params") or {}) for r in picked]
        src = source_from(body.get("source"))
        symbols = split_symbols(body.get("symbols")) or symbols_for_watchlist(body.get("watchlist"))
        symbols = [wl.normalise(s) for s in symbols]
        mode = body.get("mode") or "session"
        start, end = parse_date(body.get("start")), parse_date(body.get("end"))
        if mode == "range" and start and end and (end - start).days > MAX_BACKTEST_DAYS:
            raise ValueError(f"Keep the date range to {MAX_BACKTEST_DAYS} days or less")
        rates = services.settings.charges if body.get("include_charges", True) else None
        result = run_compare(
            services.store(src),
            strategies,
            symbols,
            mode,
            start,
            end,
            flag(body.get("include_shorts")),
            rates,
        )
    except KNOWN_ERRORS as exc:
        return fail(str(exc))
    result["source"] = src
    return ok(result)
