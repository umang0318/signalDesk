"""Named watchlists stored in the database (Groww's API has no watchlist endpoint)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Watchlist, WatchlistItem

_SYMBOL_RE = re.compile(r"^(NSE|BSE)_[A-Z0-9&\-]{1,30}$")


def normalise(raw: str) -> str:
    sym = (raw or "").strip().upper().replace(" ", "")
    if "_" not in sym:
        sym = f"NSE_{sym}"
    if not _SYMBOL_RE.match(sym):
        raise ValueError("Use a symbol like RELIANCE, NSE_INFY or BSE_TCS")
    return sym


def list_watchlists(s: Session) -> list[Watchlist]:
    return list(s.scalars(select(Watchlist).order_by(Watchlist.name)))


def create(s: Session, name: str, symbols: list[str] | None = None) -> Watchlist:
    name = (name or "").strip()
    if not name or len(name) > 80:
        raise ValueError("Give the watchlist a name (up to 80 characters)")
    if s.scalar(select(Watchlist).where(Watchlist.name == name)):
        raise ValueError(f"A watchlist called {name!r} already exists")
    wl = Watchlist(name=name)
    for sym in dict.fromkeys(normalise(x) for x in symbols or []):
        wl.items.append(WatchlistItem(symbol=sym))
    s.add(wl)
    s.flush()
    return wl


def add_symbol(wl: Watchlist, raw: str) -> str:
    sym = normalise(raw)
    if sym not in wl.symbols:
        wl.items.append(WatchlistItem(symbol=sym))
    return sym


def remove_symbol(wl: Watchlist, raw: str) -> None:
    sym = normalise(raw)
    wl.items[:] = [i for i in wl.items if i.symbol != sym]


def seed_defaults(s: Session, legacy_json: Path) -> None:
    """On first run, create a 'Default' watchlist (importing the old JSON list if present)."""
    if s.scalar(select(Watchlist.id).limit(1)) is not None:
        return
    symbols: list[str] = []
    if legacy_json.exists():
        try:
            symbols = json.loads(legacy_json.read_text()).get("symbols", [])
        except (json.JSONDecodeError, AttributeError):
            symbols = []
    valid = []
    for sym in symbols:
        try:
            valid.append(normalise(sym))
        except ValueError:
            continue
    create(s, "Default", valid or ["NSE_RELIANCE", "NSE_INFY", "NSE_HDFCBANK", "NSE_TCS"])
