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
    """Starts a scan in the background; its result shows up in the activity list."""
    scanner = svc().scanner
    at = scanner.clock().isoformat()
    return ok({"message": scanner.scan_now(), "at": at}), 202


@bp.post("/notifications")
def notifications():
    """The user clicked the notifications button: {"permission": the browser's answer}."""
    permission = str((request.get_json(silent=True) or {}).get("permission", ""))
    try:
        return ok({"message": svc().scanner.notifications_clicked(permission)})
    except KNOWN_ERRORS as exc:
        return fail(str(exc))


@bp.get("/history")
def history():
    return ok(svc().scanner.history())
