"""Trade journal: independent buy/sell entries, positions, P&L, MTF conversion."""

from __future__ import annotations

import logging

from flask import Blueprint, abort, request
from sqlalchemy import select

from .. import journal
from ..db import JournalLeg
from .common import fail, ok, svc

bp = Blueprint("journal", __name__, url_prefix="/api/journal")
log = logging.getLogger(__name__)


@bp.get("")
def state():
    with svc().Session() as s:
        legs = list(s.scalars(select(JournalLeg)))
        out = journal.summarise(legs)
        out["legs"] = [
            journal.leg_json(leg) for leg in sorted(legs, key=journal._sort_key, reverse=True)
        ]
        return ok(out)


@bp.post("")
def add():
    try:
        leg = journal.leg_from(request.get_json(silent=True) or {})
    except ValueError as exc:
        return fail(str(exc))
    with svc().Session.begin() as s:
        s.add(leg)
        s.flush()
        out = journal.leg_json(leg)
    log.info(
        "Journal: added #%d %s %s x%d @ %s (%s)",
        out["id"],
        out["side"],
        out["symbol"],
        out["quantity"],
        out["price"],
        out["product"],
    )
    return ok(out)


@bp.put("/<int:lid>")
def edit(lid: int):
    with svc().Session.begin() as s:
        leg = s.get(JournalLeg, lid) or abort(404)
        try:
            journal.leg_from(request.get_json(silent=True) or {}, leg)
        except ValueError as exc:
            s.rollback()
            return fail(str(exc))
        out = journal.leg_json(leg)
    log.info("Journal: edited #%d", lid)
    return ok(out)


@bp.post("/<int:lid>/product")
def convert(lid: int):
    """Change a leg's product, e.g. an intraday buy converted to MTF."""
    product = str((request.get_json(silent=True) or {}).get("product", "")).upper()
    if product not in journal.PRODUCTS:
        return fail("Unknown product")
    with svc().Session.begin() as s:
        leg = s.get(JournalLeg, lid) or abort(404)
        if product == "MTF" and not journal.is_open_buy(list(s.scalars(select(JournalLeg))), leg):
            return fail("Only a buy that hasn't been fully sold can go to MTF")
        leg.product = product
        out = journal.leg_json(leg)
    log.info("Journal: #%d product set to %s", lid, product)
    return ok(out)


@bp.delete("/<int:lid>")
def delete(lid: int):
    with svc().Session.begin() as s:
        s.delete(s.get(JournalLeg, lid) or abort(404))
    log.info("Journal: deleted #%d", lid)
    return ok(lid)
