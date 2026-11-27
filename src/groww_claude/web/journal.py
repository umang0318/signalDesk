"""Trade journal: independent buy/sell entries, positions, P&L, MTF conversion."""

from __future__ import annotations

import logging

from flask import Blueprint, Response, abort, request
from sqlalchemy import select

from .. import journal
from .. import journal_import as ji
from ..db import JournalLeg
from .common import fail, flag, ok, svc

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


# ----------------------------------------------------------------- CSV upload (async)
@bp.post("/imports")
def upload():
    """Start a background upload; poll GET /imports/<id> for progress."""
    f = request.files.get("file")
    if f is None or not f.filename:
        return fail("Choose a CSV file to upload")
    data = f.read(ji.MAX_BYTES + 1)
    try:
        ji.parse_file(data)  # header/encoding problems are reported at once, not as a job
    except ji.ImportFileError as exc:
        return fail(str(exc))
    skip = flag(request.form.get("skip_duplicates", "1"))
    service = svc()
    session = service.Session
    job = service.jobs.submit(
        "journal-import",
        lambda job: ji.run_import(session, data, job, skip_duplicates=skip),
        label=f.filename,
    )
    log.info("Journal: upload %s started for %s (%d bytes)", job.id, f.filename, len(data))
    return ok(job.to_json(issues=False)), 202


@bp.get("/imports")
def uploads():
    return ok([j.to_json(issues=False) for j in svc().jobs.recent("journal-import")])


def _job(job_id: str):
    job = svc().jobs.get(job_id)
    if job is None or job.kind != "journal-import":
        abort(404)
    return job


@bp.get("/imports/<job_id>")
def upload_status(job_id: str):
    return ok(_job(job_id).to_json())


@bp.post("/imports/<job_id>/cancel")
def upload_cancel(job_id: str):
    job = _job(job_id)
    job.cancel()
    return ok(job.to_json(issues=False))


@bp.get("/imports/<job_id>/rejected.csv")
def upload_rejected(job_id: str):
    return Response(
        ji.rejected_csv(_job(job_id)),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=rejected-{job_id}.csv"},
    )


@bp.get("/imports/template.csv")
def upload_template():
    return Response(
        ji.TEMPLATE,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=journal-template.csv"},
    )
