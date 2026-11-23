"""Read-only Groww account data for the dashboard."""

from __future__ import annotations

from flask import Blueprint

from .common import KNOWN_ERRORS, fail, ok, svc

bp = Blueprint("account", __name__, url_prefix="/api")


def _read(method: str):
    try:
        return ok(getattr(svc().broker, method)())
    except KNOWN_ERRORS as exc:
        return fail(str(exc), 502)


@bp.get("/profile")
def profile():
    return _read("profile")


@bp.get("/funds")
def funds():
    return _read("margins")


@bp.get("/holdings")
def holdings():
    return _read("holdings")


@bp.get("/positions")
def positions():
    return _read("positions")


@bp.post("/reconnect")
def reconnect():
    svc().broker.reset()
    return ok("ok")
