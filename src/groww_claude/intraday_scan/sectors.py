"""Nifty 50 and sector index changes.

NSE groups the Nifty 500 into industries; those without a matching sector index stay blank
instead of borrowing a loosely related one.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from ..scanner.nse import NseError
from .nse_files import IndexQuote, NseFiles

log = logging.getLogger(__name__)

MAX_AGE = timedelta(minutes=10)
NIFTY = "NIFTY 50"
SECTOR_INDEX = {
    "Automobile and Auto Components": "NIFTY AUTO",
    "Chemicals": "NIFTY CHEMICALS",
    "Construction Materials": "NIFTY CEMENT",
    "Consumer Durables": "NIFTY CONSUMER DURABLES",
    "Fast Moving Consumer Goods": "NIFTY FMCG",
    "Financial Services": "NIFTY FINANCIAL SERVICES",
    "Healthcare": "NIFTY HEALTHCARE INDEX",
    "Information Technology": "NIFTY IT",
    "Media Entertainment & Publication": "NIFTY MEDIA",
    "Metals & Mining": "NIFTY METAL",
    "Oil Gas & Consumable Fuels": "NIFTY OIL & GAS",
    "Realty": "NIFTY REALTY",
}


def opening_gaps(files: NseFiles, session: date, last: date) -> tuple[dict[str, float], str | None]:
    """({index: opening change in %}, why it's incomplete or None)."""
    return _changes(files, session, last, None)


def changes_at(
    files: NseFiles, session: date, last: date, at: datetime
) -> tuple[dict[str, float], str | None]:
    """Change so far in %, if NSE's figures are from within a few minutes of `at`."""
    return _changes(files, session, last, at)


def _changes(
    files: NseFiles, session: date, last: date, at: datetime | None
) -> tuple[dict[str, float], str | None]:
    """An index counts only if NSE's quote is from `session`, its previous close is the
    official one of `last`, and its open isn't still that day's open."""
    try:
        as_of, quotes = files.index_quotes()
        official = files.index_day(last)
    except NseError as exc:
        log.warning("Index changes not available: %s", exc)
        return {}, f"index changes not available ({exc})"
    if as_of.date() != session or (at and abs(as_of - at) > MAX_AGE):
        return {}, f"index changes not available (NSE's figures are from {as_of:%d %b %H:%M})"
    out = {}
    for name in (NIFTY, *SECTOR_INDEX.values()):
        now, before = quotes.get(name), official.get(name)
        if now and before and _rolled_over(now, before):
            value = now.close if at else now.open
            if value > 0:
                out[name] = (value / now.previous_close - 1) * 100
    missing = 1 + len(SECTOR_INDEX) - len(out)
    return out, f"{missing} index changes not updated yet" if missing else None


def _rolled_over(now: IndexQuote, before: IndexQuote) -> bool:
    same_close = abs(now.previous_close / before.close - 1) < 0.0001
    return now.open > 0 and same_close and now.open != before.open
