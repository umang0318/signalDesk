"""Strategy APIs: live scan, chart data and backtests. Work for any registered strategy."""

from __future__ import annotations

from datetime import date, timedelta

from flask import Blueprint, request

from .. import alerts as alert_store
from .. import decisions, trace
from .. import watchlist as wl
from ..backtest import run_backtest
from ..live import chart_data, scan
from ..marketdata import is_market_open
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

bp = Blueprint("strategies", __name__, url_prefix="/api")

MAX_BACKTEST_DAYS = 120


@bp.get("/strategies/<slug>/scan")
def strategy_scan(slug: str):
    services = svc()
    try:
        strat = strategy_from(slug, request.args.to_dict())
        src = source_from(request.args.get("source"))
        symbols = symbols_for_watchlist(request.args.get("watchlist"))
        data = scan(
            services.store(src),
            strat,
            symbols,
            flag(request.args.get("show_shorts")),
            rates=services.settings.charges,
        )
    except KNOWN_ERRORS as exc:
        return fail(str(exc))
    shorts = flag(request.args.get("show_shorts"))
    if data["as_of"]:
        day = date.fromisoformat(data["as_of"])
        with services.Session.begin() as s, trace.span("alerts.sync", day=day):
            # Save new/updated alerts; they're never deleted.
            alert_store.sync(
                s,
                strategy=slug,
                source=src,
                day=day,
                computed=data["alerts"],
                include_shorts=shorts,
                now=services.clock(),
            )
            # A ticker that had a buy alert today stays on the page even if it has since
            # moved to the short-sell side.
            alerted = alert_store.symbols_with_long_alerts(s, strategy=slug, source=src, day=day)
            for tile in data["hidden_tiles"]:
                if tile["symbol"] in alerted:
                    tile["side"] = "SELL" if alerted[tile["symbol"]] == "closed" else "BUY"
                    data["tiles"].append(tile)
                    data["hidden_short"].remove(tile["symbol"])
            last_prices = {t["symbol"]: t["close"] for t in data["tiles"] + data["hidden_tiles"]}
            data["alerts"] = alert_store.for_day(
                s,
                strategy=slug,
                source=src,
                day=day,
                include_shorts=shorts,
                last_prices=last_prices,
                rates=services.settings.charges,
            )
    data.pop("hidden_tiles", None)
    with services.Session() as s, trace.span("decisions.attach"):
        decisions.attach_to_tiles(s, slug, data)
    now = services.clock()
    data["market_open"] = is_market_open(now)
    data["source"] = src
    data["checked_at"] = now.isoformat(sep=" ", timespec="seconds")
    return ok(data)


@bp.get("/strategies/<slug>/chart")
def strategy_chart(slug: str):
    services = svc()
    try:
        strat = strategy_from(slug, request.args.to_dict())
        src = source_from(request.args.get("source"))
        symbol = wl.normalise(request.args.get("symbol", ""))
        end = parse_date(request.args.get("end")) or services.clock().date()
        start = parse_date(request.args.get("start")) or end - timedelta(days=2)
        shorts = flag(request.args.get("show_shorts"))
        data = chart_data(services.store(src), strat, symbol, start, end, shorts)
    except KNOWN_ERRORS as exc:
        return fail(str(exc))
    return ok(data)


@bp.post("/backtest")
def backtest():
    services = svc()
    body = request.get_json(silent=True) or {}
    try:
        strat = strategy_from(body.get("strategy", ""), body.get("params") or {})
        src = source_from(body.get("source"))
        symbols = split_symbols(body.get("symbols")) or symbols_for_watchlist(body.get("watchlist"))
        symbols = [wl.normalise(s) for s in symbols]
        start, end = parse_date(body.get("start")), parse_date(body.get("end"))
        if not start or not end or start > end:
            raise ValueError("Pick a valid date range")
        if (end - start).days > MAX_BACKTEST_DAYS:
            raise ValueError(f"Keep backtests to {MAX_BACKTEST_DAYS} days or less")
        rates = services.settings.charges if body.get("include_charges", True) else None
        store = services.store(src)
        result = run_backtest(
            store, strat, symbols, start, end, rates, flag(body.get("include_shorts"))
        )
    except KNOWN_ERRORS as exc:
        return fail(str(exc))
    result["data_stats"] = store.stats.as_dict()
    result["settings"] = strat.settings
    result["source"] = src
    return ok(result)
