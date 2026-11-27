"""Bulk upload of journal entries from a CSV file, with row-level sanity.

Every row is checked on its own. A row is written only if it is complete and valid, and
each written row is its own database transaction, so a row is either fully stored or not
stored at all: an upload that is cancelled, hits an error, or is cut off (e.g. the server
stops) never leaves a half-written row. Invalid rows are skipped and reported with the
reason, and can be downloaded as a CSV to fix and upload again.

Columns (header names are matched loosely, case and spaces/underscores don't matter):
  required: date, symbol, side, quantity, price
  optional: time, product, strategy, notes
To accept another broker's export, add its header names to `COLUMNS` or its values to
`SIDE_ALIASES` / `PRODUCT_ALIASES`.
"""

from __future__ import annotations

import csv
import io
import logging
import math
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from . import journal
from .db import JournalLeg
from .jobs import Job
from .watchlist import normalise

log = logging.getLogger(__name__)

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 50_000
MAX_DB_ERRORS_IN_A_ROW = 5  # then stop: the database is probably down

# field -> accepted header names (compared after `_key`)
COLUMNS: dict[str, tuple[str, ...]] = {
    "trade_date": ("date", "tradedate", "orderdate", "executiondate"),
    "trade_time": ("time", "tradetime", "ordertime", "executiontime"),
    "symbol": ("symbol", "ticker", "stock", "scrip", "tradingsymbol", "instrument"),
    "side": ("side", "type", "buysell", "transactiontype", "tradetype", "action"),
    "quantity": ("quantity", "qty", "shares"),
    "price": ("price", "tradeprice", "avgprice", "averageprice", "rate", "executionprice"),
    "product": ("product", "producttype", "segment"),
    "strategy": ("strategy",),
    "notes": ("notes", "note", "remarks", "comment", "comments"),
}
REQUIRED = ("trade_date", "symbol", "side", "quantity", "price")
SIDE_ALIASES = {"BUY": "BUY", "B": "BUY", "SELL": "SELL", "S": "SELL"}
PRODUCT_ALIASES = {
    "": "INTRADAY",
    "INTRADAY": "INTRADAY",
    "MIS": "INTRADAY",
    "MTF": "MTF",
    "DELIVERY": "DELIVERY",
    "CNC": "DELIVERY",
}
DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y", "%d %b %Y", "%Y/%m/%d")
TIME_FORMATS = ("%H:%M", "%H:%M:%S")
TEMPLATE = (
    "date,time,symbol,side,quantity,price,product,strategy,notes\n"
    "2026-11-20,09:40,RELIANCE,BUY,10,1500.50,INTRADAY,discretionary,Breakout\n"
    "2026-11-20,14:55,RELIANCE,SELL,10,1512.00,INTRADAY,discretionary,\n"
)


class ImportFileError(ValueError):
    """The file as a whole can't be read (bad encoding, missing columns, too big)."""


class RowError(ValueError):
    """One row is incomplete or invalid; it is skipped, the rest carry on."""


def _key(name: str) -> str:
    return re.sub(r"[^a-z]", "", (name or "").lower())


@dataclass
class ParsedFile:
    header: list[str]
    fields: dict[str, int]  # field -> column index
    rows: list[tuple[int, list[str]]]  # (line number in the file, cells)


def parse_file(data: bytes) -> ParsedFile:
    if len(data) > MAX_BYTES:
        raise ImportFileError(f"File is larger than {MAX_BYTES // (1024 * 1024)} MB")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ImportFileError("File isn't UTF-8 text. Save it as CSV (UTF-8) and retry.") from None
    if not text.strip():
        raise ImportFileError("File is empty")
    first_line = text.lstrip().splitlines()[0]
    try:
        dialect = csv.Sniffer().sniff(first_line, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text, newline=""), dialect)
    header: list[str] | None = None
    rows: list[tuple[int, list[str]]] = []
    try:
        for cells in reader:
            if header is None:
                if any(c.strip() for c in cells):
                    header = [c.strip() for c in cells]
                continue
            rows.append((reader.line_num, cells))
            if len(rows) > MAX_ROWS:
                raise ImportFileError(f"File has more than {MAX_ROWS:,} rows; split it")
    except csv.Error as exc:
        raise ImportFileError(f"Can't read the CSV near line {reader.line_num}: {exc}") from None
    if header is None:
        raise ImportFileError("File has no header row")
    fields: dict[str, int] = {}
    for idx, name in enumerate(header):
        k = _key(name)
        for f, aliases in COLUMNS.items():
            if k in aliases:
                if f in fields:
                    raise ImportFileError(
                        f"Two columns map to {f!r}: {header[fields[f]]!r}, {name!r}"
                    )
                fields[f] = idx
    missing = [f for f in REQUIRED if f not in fields]
    if missing:
        raise ImportFileError(
            "Missing required column(s): "
            + ", ".join(COLUMNS[f][0] for f in missing)
            + f". Found: {', '.join(header)}"
        )
    return ParsedFile(header, fields, rows)


def _date(raw: str, today: date) -> date:
    for fmt in DATE_FORMATS:
        try:
            day = datetime.strptime(raw, fmt).date()
            break
        except ValueError:
            continue
    else:
        raise RowError(f"date {raw!r} isn't a date (use YYYY-MM-DD or DD-MM-YYYY)")
    if day > today:
        raise RowError(f"date {raw} is in the future")
    return day


def _time(raw: str) -> str | None:
    if not raw:
        return None
    for fmt in TIME_FORMATS:
        try:
            return datetime.strptime(raw, fmt).strftime("%H:%M")
        except ValueError:
            continue
    raise RowError(f"time {raw!r} isn't HH:MM")


def _number(raw: str, what: str) -> float:
    try:
        value = float(raw.replace(",", "").replace("₹", "").strip())
    except ValueError:
        raise RowError(f"{what} {raw!r} isn't a number") from None
    if not math.isfinite(value) or value <= 0:
        raise RowError(f"{what} must be a positive number, got {raw!r}")
    return value


def validate_row(cells: list[str], parsed: ParsedFile, today: date) -> dict:
    """Check one row; returns the clean values or raises RowError with the reason."""
    n = len(parsed.header)
    if len(cells) < n:
        raise RowError(f"incomplete row: {len(cells)} of {n} columns")
    if len(cells) > n and any(c.strip() for c in cells[n:]):
        raise RowError(f"row has {len(cells)} columns but the header has {n} (stray comma?)")
    get = {f: cells[i].strip() for f, i in parsed.fields.items()}
    empty = [COLUMNS[f][0] for f in REQUIRED if not get[f]]
    if empty:
        raise RowError("missing " + ", ".join(empty))

    side = SIDE_ALIASES.get(get["side"].upper())
    if side is None:
        raise RowError(f"side {get['side']!r} must be BUY or SELL")
    qty = _number(get["quantity"], "quantity")
    if qty != int(qty):
        raise RowError(f"quantity {get['quantity']!r} must be a whole number")
    product = PRODUCT_ALIASES.get(get.get("product", "").upper())
    if product is None:
        raise RowError(f"product {get['product']!r} must be one of {', '.join(journal.PRODUCTS)}")
    try:
        symbol = normalise(get["symbol"])
    except ValueError as exc:
        raise RowError(f"symbol {get['symbol']!r}: {exc}") from None
    strategy = get.get("strategy") or None
    if strategy and len(strategy) > 60:
        raise RowError("strategy is longer than 60 characters")
    notes = get.get("notes") or None
    if notes and len(notes) > 2000:
        raise RowError("notes are longer than 2000 characters")
    return {
        "trade_date": _date(get["trade_date"], today).isoformat(),
        "trade_time": _time(get.get("trade_time", "")),
        "symbol": symbol,
        "side": side,
        "quantity": int(qty),
        "price": round(_number(get["price"], "price"), 4),
        "product": product,
        "strategy": strategy,
        "notes": notes,
    }


def _identity(v: dict | JournalLeg) -> tuple:
    g = v.get if isinstance(v, dict) else lambda k: getattr(v, k)
    day = g("trade_date")
    return (
        day.isoformat() if isinstance(day, date) else day,
        g("trade_time") or None,
        g("symbol"),
        g("side"),
        int(g("quantity")),
        round(float(g("price")), 4),
        g("product"),
    )


def run_import(
    Session: sessionmaker,  # noqa: N803 - the app's session factory
    data: bytes,
    job: Job,
    skip_duplicates: bool = True,
    today: date | None = None,
    write: Callable[[Session, JournalLeg], None] | None = None,
) -> dict:
    """The job body: validate and write row by row, reporting progress on `job`.
    `write` is a hook for tests; it defaults to adding the leg to the session."""
    today = today or date.today()
    write = write or (lambda s, leg: s.add(leg))
    try:
        parsed = parse_file(data)
    except ImportFileError as exc:
        job.message = str(exc)
        raise
    job.total = len(parsed.rows)
    job.result = {"header": parsed.header}

    existing: Counter = Counter()
    if skip_duplicates:
        with Session() as s:
            existing.update(_identity(leg) for leg in s.scalars(select(JournalLeg)))

    def reject(line: int, cells: list[str], reason: str) -> None:
        job.add_issue(line=line, reason=reason, cells=cells)
        job.progress(rejected=1)

    db_errors = 0
    for i, (line, cells) in enumerate(parsed.rows, start=1):
        if job.cancelled:
            job.message = f"Cancelled after {i - 1} of {job.total} rows; rows before that are saved"
            break
        if not any(c.strip() for c in cells):
            job.progress(i, blank=1)
            continue
        try:
            values = validate_row(cells, parsed, today)
        except RowError as exc:
            reject(line, cells, str(exc))
            job.progress(i)
            continue
        ident = _identity(values)
        if skip_duplicates and existing[ident] > 0:
            existing[ident] -= 1  # each stored copy absorbs one identical row
            job.progress(i, duplicates=1)
            continue
        try:
            leg = journal.leg_from(values)  # same rules as the entry form
            with Session.begin() as s:  # one row = one transaction: all or nothing
                write(s, leg)
            db_errors = 0
            job.progress(i, imported=1)
        except ValueError as exc:
            reject(line, cells, str(exc))
            job.progress(i)
        except SQLAlchemyError as exc:
            log.warning("Journal upload: line %d not saved: %s", line, exc)
            reject(line, cells, "database error, row not saved")
            job.progress(i)
            db_errors += 1
            if db_errors >= MAX_DB_ERRORS_IN_A_ROW:
                job.message = (
                    f"Stopped at line {line}: the database keeps failing. "
                    "Rows before that are saved; nothing half-written."
                )
                raise RuntimeError(job.message) from exc
    c = job.counts
    if not job.message:
        job.message = f"{c.get('imported', 0)} imported, {c.get('rejected', 0)} rejected" + (
            f", {c['duplicates']} already in the journal" if c.get("duplicates") else ""
        )
    log.info("Journal upload %s: %s", job.id, job.message)
    return job.result


def rejected_csv(job: Job) -> str:
    """The rejected rows with a `reason` column, ready to fix and upload again."""
    out = io.StringIO()
    w = csv.writer(out)
    header = (job.result or {}).get("header") or []
    w.writerow(["line", "reason", *header])
    for issue in job.issues:
        w.writerow([issue["line"], issue["reason"], *issue["cells"]])
    return out.getvalue()
