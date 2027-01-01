"""What the scanner leaves on disk for other programs to show, and how to read it back.

The scanner only writes here and never needs a reader. A reader (the SignalDesk page) only
reads: no scan, no download and no database is behind any of this.
"""

from __future__ import annotations

import csv
import fcntl
import json
import os
import time as _time
from collections.abc import Iterable
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ..config import PROJECT_ROOT
from .base import Scan

SCAN_FOLDER = PROJECT_ROOT / "data" / "scans"
MESSAGES_KEPT = 30
LATE_ROUNDS = 3  # a repeating scan is late once this many rounds are missing


def write_json(path: Path, data: Any) -> None:
    """In one step, so that a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(f".{path.name}.{os.getpid()}")
    draft.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    draft.replace(path)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


class RunnerStatus:
    """Held by `intraday-scan run`: shows that it is running, and keeps its last messages.

    A lock on a file marks a running scanner. The system releases it when the process ends for
    any reason, so a crash never looks like a running scanner.
    """

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def __enter__(self) -> RunnerStatus:
        self.folder.mkdir(parents=True, exist_ok=True)
        self._lock = (self.folder / "runner.lock").open("w")
        for left in range(9, -1, -1):  # a reader may hold it for a moment while it looks
            try:
                fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if left:
                    _time.sleep(0.1)
        self._lock.close()
        raise ValueError("The scanner is already running in another window")

    def __exit__(self, *_: object) -> None:
        self._lock.close()

    def note(self, at: datetime, text: str) -> None:
        path = self.folder / "runner.json"
        old = _read_json(path) or []
        new = {"at": at.isoformat(timespec="seconds"), "text": text}
        write_json(path, [*old, new][-MESSAGES_KEPT:])


def is_running(folder: Path) -> bool:
    try:
        with (folder / "runner.lock").open() as fh:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def days(folder: Path) -> list[date]:
    """Sessions with at least one saved scan, newest first."""
    found = []
    for path in folder.glob("*/*.json"):
        try:
            found.append(date.fromisoformat(path.parent.name))
        except ValueError:
            continue
    return sorted(set(found), reverse=True)


def snapshot(
    folder: Path, scans: Iterable[type[Scan]], now: datetime, top: int, day: date | None = None
) -> dict:
    """One session's saved results: the given one, else the newest. Every result is included, so
    that scans can be compared; `top` is how many to show per scan."""
    saved = days(folder)
    day = day or (saved[0] if saved else None)
    order = sorted(scans, key=lambda s: (s.first_run is None, s.first_run, s.name))
    return {
        "today": now.date().isoformat(),
        "day": day and day.isoformat(),
        "days": [d.isoformat() for d in saved],
        "running": is_running(folder),
        "top": top,
        "messages": (_read_json(folder / "runner.json") or [])[::-1],
        "scans": [_scan(folder, s, now, day) for s in order],
        "shortlist": _shortlist(folder, day),
    }


def _scan(folder: Path, scan: type[Scan], now: datetime, day: date | None) -> dict:
    report = _read_json(folder / day.isoformat() / f"{scan.name}.json") if day else None
    out = {
        "name": scan.name,
        "title": scan.title,
        "help": scan.help,
        "first_run": scan.first_run and f"{scan.first_run:%H:%M}",
        "every_minutes": scan.every and scan.every.total_seconds() / 60,
        "report": report,
        "late": False,
    }
    if report and scan.every and day == now.date() and now.time() <= scan.last_run:
        saved_at = datetime.fromisoformat(report["saved_at"])
        out["late"] = now - saved_at > LATE_ROUNDS * scan.every
    return out


def _shortlist(folder: Path, day: date | None) -> list[dict]:
    if day is None:
        return []
    try:
        with (folder / day.isoformat() / "shortlist.csv").open(encoding="utf-8", newline="") as fh:
            return list(csv.DictReader(fh))
    except FileNotFoundError:
        return []
