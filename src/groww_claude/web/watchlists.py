"""Watchlist CRUD and import from the account."""

from __future__ import annotations

import logging

from flask import Blueprint, abort, request
from sqlalchemy import select

from .. import watchlist as wl
from ..broker import BrokerError
from ..config import CredentialsError
from ..db import Watchlist
from .common import fail, ok, split_symbols, svc

bp = Blueprint("watchlists", __name__, url_prefix="/api/watchlists")
log = logging.getLogger(__name__)


def _json(w: Watchlist) -> dict:
    return {"id": w.id, "name": w.name, "symbols": w.symbols}


def _get(s, wid: int) -> Watchlist:
    w = s.get(Watchlist, wid)
    if w is None:
        abort(404)
    return w


@bp.get("")
def list_all():
    with svc().Session() as s:
        return ok([_json(w) for w in wl.list_watchlists(s)])


@bp.post("")
def create():
    body = request.get_json(silent=True) or {}
    try:
        with svc().Session.begin() as s:
            out = _json(wl.create(s, body.get("name", ""), split_symbols(body.get("symbols"))))
    except ValueError as exc:
        return fail(str(exc))
    log.info("Watchlist created: %s (%d symbols)", out["name"], len(out["symbols"]))
    return ok(out)


@bp.post("/import-account")
def import_from_account():
    """Build (or refresh) a watchlist from the account's holdings and/or positions.
    Groww's API has no watchlist endpoint, so this is the closest live source."""
    body = request.get_json(silent=True) or {}
    what = body.get("what", "holdings")
    broker = svc().broker
    symbols: list[str] = []
    try:
        if what in ("holdings", "both"):
            symbols += [
                h.get("trading_symbol", "") for h in broker.holdings().get("holdings") or []
            ]
        if what in ("positions", "both"):
            for p in broker.positions().get("positions") or []:
                symbols.append(f"{p.get('exchange') or 'NSE'}_{p.get('trading_symbol', '')}")
    except (BrokerError, CredentialsError) as exc:
        return fail(str(exc), 502)
    valid = []
    for raw in symbols:
        try:
            valid.append(wl.normalise(raw))
        except ValueError:
            continue
    valid = list(dict.fromkeys(valid))
    if not valid:
        return fail(f"No {what} found in your Groww account")
    name = "Groww " + ("holdings + positions" if what == "both" else what)
    with svc().Session.begin() as s:
        existing = s.scalar(select(Watchlist).where(Watchlist.name == name))
        if existing:
            s.delete(existing)
            s.flush()
        out = _json(wl.create(s, name, valid))
    log.info("Watchlist imported from account: %s (%d symbols)", name, len(valid))
    return ok(out)


@bp.delete("/<int:wid>")
def delete(wid: int):
    with svc().Session.begin() as s:
        s.delete(_get(s, wid))
    log.info("Watchlist #%d deleted", wid)
    return ok(wid)


@bp.post("/<int:wid>/symbols")
def add_symbol(wid: int):
    body = request.get_json(silent=True) or {}
    try:
        with svc().Session.begin() as s:
            w = _get(s, wid)
            for raw in split_symbols(body.get("symbol")):
                wl.add_symbol(w, raw)
            out = _json(w)
    except ValueError as exc:
        return fail(str(exc))
    return ok(out)


@bp.delete("/<int:wid>/symbols/<symbol>")
def remove_symbol(wid: int, symbol: str):
    try:
        with svc().Session.begin() as s:
            w = _get(s, wid)
            wl.remove_symbol(w, symbol)
            out = _json(w)
    except ValueError as exc:
        return fail(str(exc))
    return ok(out)
