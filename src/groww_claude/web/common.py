"""Helpers shared by every blueprint: services access, JSON replies, input parsing."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from flask import abort, current_app, jsonify

from ..broker import BrokerError
from ..config import CredentialsError
from ..db import Watchlist
from ..services import DatabaseUnavailable, Services
from ..strategies import Strategy, get_strategy

# Errors whose message is safe and useful to show the user.
KNOWN_ERRORS = (BrokerError, CredentialsError, DatabaseUnavailable, ValueError)


def svc() -> Services:
    return current_app.extensions["services"]


def ok(data: Any = None):
    return jsonify({"data": data, "error": None})


def fail(message: str, status: int = 400):
    return jsonify({"data": None, "error": message}), status


def strategy_from(slug: str, params: dict) -> Strategy:
    cls = get_strategy(slug) or abort(404)
    return cls.from_form(params, svc().settings.strategy_defaults.get(slug))


def source_from(raw: str | None) -> str:
    return raw or svc().settings.data_source


def symbols_for_watchlist(wid: Any) -> list[str]:
    with svc().Session() as s:
        w = s.get(Watchlist, int(wid)) if wid else None
        if w is None:
            raise ValueError("Pick a watchlist")
        return w.symbols


def flag(raw: Any) -> bool:
    return str(raw or "").lower() in ("1", "true", "on", "yes")


def split_symbols(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        raw = raw.replace("\n", ",").split(",")
    return [s for s in (str(x).strip() for x in raw) if s]


def parse_date(raw: Any) -> date | None:
    if not raw:
        return None
    try:
        return datetime.strptime(str(raw), "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"Bad date {raw!r}, use YYYY-MM-DD") from None


def opt_float(raw: Any) -> float | None:
    return None if raw in (None, "") else float(raw)


def opt_time(raw: Any) -> str | None:
    if raw in (None, ""):
        return None
    datetime.strptime(str(raw)[:5], "%H:%M")
    return str(raw)[:5]
