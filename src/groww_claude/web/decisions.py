"""Taken / Not taken buttons on strategy tiles."""

from __future__ import annotations

import logging

from flask import Blueprint, request

from .. import decisions
from .. import watchlist as wl
from ..strategies import get_strategy
from .common import fail, ok, opt_float, opt_time, parse_date, svc

bp = Blueprint("decisions", __name__, url_prefix="/api/decisions")
log = logging.getLogger(__name__)


@bp.get("")
def list_all():
    with svc().Session() as s:
        return ok(
            decisions.listing(s, request.args.get("strategy"), parse_date(request.args.get("date")))
        )


@bp.post("")
def save():
    """Record Taken / Not taken for a ticker's signal. `taken: null` clears it."""
    body = request.get_json(silent=True) or {}
    services = svc()
    try:
        slug = body.get("strategy", "")
        if get_strategy(slug) is None:
            raise ValueError("Unknown strategy")
        signal = body.get("signal") or None
        with services.Session.begin() as s:
            out = decisions.record(
                s,
                strategy=slug,
                symbol=wl.normalise(body.get("symbol", "")),
                day=parse_date(body.get("trade_date")) or services.clock().date(),
                signal_time=opt_time(body.get("signal_time")) or "",
                signal=signal and str(signal).upper(),
                price=opt_float(body.get("price")),
                taken=body.get("taken"),
                now=services.clock(),
            )
    except (ValueError, TypeError) as exc:
        return fail(str(exc))
    choice = {True: "taken", False: "not taken", None: "cleared"}[body.get("taken")]
    log.info(
        "Decision: %s %s %s %s", slug, body.get("symbol"), body.get("signal_time") or "", choice
    )
    return ok(out)
