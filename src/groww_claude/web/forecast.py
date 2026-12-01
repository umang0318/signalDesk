"""Next-day opening price forecast API (analysis only, no orders, nothing saved)."""

from __future__ import annotations

from flask import Blueprint, request

from .. import watchlist as wl
from ..forecast import get_model
from ..forecast.page import PAGE_PARAMS, model_param
from ..forecast.service import run_forecast
from .common import KNOWN_ERRORS, fail, ok, source_from, split_symbols, svc, symbols_for_watchlist

bp = Blueprint("forecast", __name__, url_prefix="/api")


@bp.post("/next-open")
def next_open():
    services = svc()
    body = request.get_json(silent=True) or {}
    defaults = services.settings.next_open_defaults
    params = body.get("params") or {}

    def pick(p):
        raw = params.get(p.name)
        return p.coerce(defaults.get(p.name) if raw in (None, "") else raw)

    try:
        page = {p.name: pick(p) for p in PAGE_PARAMS}
        slug = pick(model_param())
        model = get_model(slug).from_form(params, defaults)
        src = source_from(body.get("source"))
        symbols = split_symbols(body.get("symbols")) or symbols_for_watchlist(body.get("watchlist"))
        symbols = [wl.normalise(s) for s in symbols]
        result = run_forecast(
            services.store(src),
            symbols,
            model,
            page["window_days"],
            page["test_days"],
            page["tolerance_pct"],
            now=services.clock(),
            model_defaults=defaults,
        )
    except KNOWN_ERRORS as exc:
        return fail(str(exc))
    result["source"] = src
    return ok(result)
