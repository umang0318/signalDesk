"""News + volume scanner API. Alerts only: nothing here can place an order."""

from __future__ import annotations

from flask import Blueprint, request

from .. import watchlist as wl
from .common import KNOWN_ERRORS, fail, ok, svc

bp = Blueprint("scanner", __name__, url_prefix="/api/scanner")


@bp.get("")
def snapshot():
    return ok(svc().scanner.snapshot())


@bp.put("/filters")
def filters():
    try:
        svc().scanner.set_filters(request.get_json(silent=True) or {})
    except KNOWN_ERRORS as exc:
        return fail(str(exc))
    return ok(svc().scanner.snapshot())


@bp.put("/watchlist")
def watchlist():
    """Scan only one watchlist ({"watchlist": id}), or the Nifty 500 again ({"watchlist": null})."""
    raw = (request.get_json(silent=True) or {}).get("watchlist")
    try:
        svc().scanner.set_scope(None if raw in (None, "") else int(raw))
    except (TypeError, *KNOWN_ERRORS) as exc:
        return fail(str(exc))
    return ok(svc().scanner.snapshot())


@bp.get("/lookup")
def lookup():
    try:
        symbol = wl.normalise(request.args.get("symbol", ""))
        if not symbol.startswith("NSE_"):
            raise ValueError("Only NSE stocks can be looked up")
        return ok(svc().scanner.lookup(symbol.removeprefix("NSE_")))
    except KNOWN_ERRORS as exc:
        return fail(str(exc))


@bp.post("/scan")
def scan():
    svc().scanner.scan_now()
    return ok(), 202


@bp.get("/history")
def history():
    return ok(svc().scanner.history())
