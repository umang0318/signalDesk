"""Scan reports as terminal text, CSV and JSON, and the day's shortlist."""

from __future__ import annotations

import csv
from datetime import date, datetime
from pathlib import Path

from ..marketdata import now_ist
from .base import Result, ScanReport
from .saved import write_json
from .sectors import SECTOR_INDEX

COLUMNS = [
    "rank", "symbol", "name", "sector", "size", "price", "gap_pct", "day_change_pct",
    "relative_volume", "relative_volume_is", "volume", "candle_time", "atr_pct", "nifty_change_pct",
    "sector_change_pct", "vs_nifty_pct", "vs_sector_pct", "price_band_pct", "market_cap_cr",
    "free_float", "candidate", "news_status", "news", "news_url", "flags",
]  # fmt: skip

ALL_ROUNDS = "_all"  # suffix of the file with every round of the day


def as_text(report: ScanReport, top: int) -> str:
    shown = report.results[:top]
    out = [
        f"{report.title}, {report.session:%a %d %b %Y}, as of {report.as_of:%H:%M}",
        f"{len(report.results)} found"
        + (f", top {top} shown" if len(shown) < len(report.results) else ""),
        "",
    ]
    up_to = "  Up to" if any(r.as_of for r in shown) else ""
    if shown:
        out.append(
            f"{'#':>2} {'Symbol':<12}{'Size':<6}{'Gap %':>7}{'Day %':>7}{report.rank_label:>18}"
            f"{'ATR %':>7}{'Nifty %':>9}{'Sector %':>10}{'Band':>6}{up_to}  News"
        )
    for i, r in enumerate(shown, 1):
        size = (r.stock.size or "-").removesuffix(" Cap")
        band = "none" if r.stock.band_pct is None else f"{r.stock.band_pct:g}%"
        sector = _pct(r.sector_pct) if r.stock.sector in SECTOR_INDEX else "no index"
        status = "CANDIDATE" if r.candidate else r.news.text
        at = f"{r.as_of:%H:%M}".rjust(7) if r.as_of else ""
        out.append(
            f"{i:>2} {r.stock.symbol:<12}{size:<6}{_pct(r.gap_pct):>7}{_pct(r.day_change_pct):>7}"
            f"{r.rank_value:>18.2f}{_pct(r.stock.atr_pct, False):>7}{_pct(r.nifty_pct):>9}"
            f"{sector:>10}{band:>6}{at}  {status}"
        )
        if r.flags:
            out.append(f"     Flags: {'; '.join(r.flags)}")
        if r.news.items:
            item = r.news.items[0]
            text = item.headline if len(item.headline) <= 110 else item.headline[:107] + "..."
            out.append(f"     {item.published_at:%d %b %H:%M} {text}")
    return "\n".join([*out, "", *(f"- {n}" for n in report.notes)])


def _pct(value: float | None, signed: bool = True) -> str:
    return "n/a" if value is None else f"{value:+.2f}" if signed else f"{value:.2f}"


def _row(rank: int, r: Result, label: str) -> list:
    def less(other: float | None) -> float | None:
        return None if other is None else round(r.day_change_pct - other, 2)

    def rounded(value: float | None) -> float | None:
        return None if value is None else round(value, 2)

    s, item = r.stock, r.news.items[0] if r.news.items else None
    return [
        rank, s.symbol, s.name, s.sector, s.size or "not available", r.price, rounded(r.gap_pct),
        rounded(r.day_change_pct), rounded(r.rank_value), label, r.volume,
        f"{r.as_of:%H:%M}" if r.as_of else "", rounded(s.atr_pct),
        rounded(r.nifty_pct), rounded(r.sector_pct), less(r.nifty_pct), less(r.sector_pct),
        s.band_pct if s.band_pct is not None else "no fixed band", rounded(s.market_cap),
        "not available", "yes" if r.candidate else "no", r.news.text,
        item.headline if item else "", item.url if item else "", "; ".join(r.flags),
    ]  # fmt: skip


def save_report(
    report: ScanReport, folder: Path, keep_rounds: bool = False, now: datetime | None = None
) -> Path:
    """Every result, not only the top ones shown. `keep_rounds` also adds them to a file with
    all of the day's rounds, because <scan>.csv only has the newest.
    <scan>.json is the same newest round with its time and notes, for pages to show."""
    path = folder / report.session.isoformat() / f"{report.scan}.csv"
    rows = [_row(i, r, report.rank_label) for i, r in enumerate(report.results, 1)]
    _write(path, COLUMNS, rows)
    if keep_rounds:
        every = path.with_name(f"{report.scan}{ALL_ROUNDS}.csv")
        new = not every.exists()
        with every.open("a", newline="", encoding="utf-8") as fh:
            out = csv.writer(fh)
            if new:
                out.writerow(["round", *COLUMNS])
            out.writerows([f"{report.as_of:%H:%M}", *row] for row in rows)
    write_json(
        path.with_suffix(".json"),
        {
            "session": report.session.isoformat(),
            "as_of": report.as_of.isoformat(timespec="seconds"),
            "saved_at": (now or now_ist()).isoformat(timespec="seconds"),
            "rank_label": report.rank_label,
            "notes": report.notes,
            "results": [dict(zip(COLUMNS, row, strict=True)) for row in rows],
        },
    )
    return path


def save_shortlist(symbols: list[str], session: date, folder: Path, now: datetime) -> Path:
    """The names chosen for the day, with the scans that found them. Replaces the day's list."""
    day = folder / session.isoformat()
    found: dict[str, list[str]] = {}
    for path in sorted(day.glob("*.csv")):
        if path.stem in ("stocks", "shortlist"):
            continue
        with path.open(encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                scans = found.setdefault(row["symbol"], [])
                if (scan := path.stem.removesuffix(ALL_ROUNDS)) not in scans:
                    scans.append(scan)
    if unknown := [s for s in symbols if s not in found]:
        raise ValueError(f"Not in any scan result for {session:%d %b %Y}: {', '.join(unknown)}")
    path = day / "shortlist.csv"
    _write(
        path,
        ["symbol", "found_by", "chosen_at"],
        [[s, " + ".join(found[s]), now.isoformat(sep=" ")] for s in symbols],
    )
    return path


def _write(path: Path, header: list[str], rows: list[list]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        out = csv.writer(fh)
        out.writerow(header)
        out.writerows(rows)
