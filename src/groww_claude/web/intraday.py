"""Shows what the `intraday-scan` command saved. Read-only: it never starts a scan."""

from __future__ import annotations

from flask import Blueprint, request

from ..intraday_scan import saved
from ..intraday_scan.base import load_scans
from ..intraday_scan.config import ScanConfig
from ..marketdata import now_ist
from .common import KNOWN_ERRORS, fail, ok, parse_date, svc

bp = Blueprint("intraday", __name__, url_prefix="/api/intraday-scans")


@bp.get("")
def snapshot():
    try:
        day = parse_date(request.args.get("day"))
        top = ScanConfig.from_dict(svc().settings.intraday_scan).top
    except KNOWN_ERRORS as exc:
        return fail(str(exc))
    return ok(saved.snapshot(saved.SCAN_FOLDER, load_scans().values(), now_ist(), top, day))
