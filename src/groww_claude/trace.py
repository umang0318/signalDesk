"""Opt-in execution trace: watch every stage of startup and of each request, with timings.

Off by default and nearly free when off. Turn it on with `GROWW_TRACE=1` (or
`[debug] trace = true` in config.toml); add `GROWW_TRACE_SQL=1` (or `trace_sql = true`)
to also see every SQL statement. Output goes to the `groww_claude.trace` logger, so it
lands on the console and in the log file, through the same secret-redaction filter.

    [req 7] ┌ GET /api/strategies/sma-cross/scan endpoint=strategies.strategy_scan
    [req 7] │ ┌ scan strategy=sma-cross symbols=3
    [req 7] │ │ ┌ cache.frame symbol=NSE_TCS 2026-11-17..2026-11-27
    [req 7] │ │ │ ┌ cache.download symbol=NSE_TCS 2026-11-27 09:15..2026-11-27 11:40
    [req 7] │ │ │ │ ┌ groww.api get_historical_candles [historical]
    [req 7] │ │ │ │ └ groww.api 412.3 ms rate_wait_ms=0.0
    ...
    [req 7] └ GET /api/strategies/sma-cross/scan 655.0 ms status=200

Every line of one request carries the same `[req N]` tag, so concurrent requests (the
dev server is threaded) stay readable. Background jobs are tagged `[job <id>]`.

Usage in code:
    with trace.span("cache.frame", symbol=sym) as sp:
        ...
        sp["rows"] = len(df)        # extra facts printed on the closing line
    trace.event("cache.hit", days=3)  # a one-line note at the current depth

Never pass credentials, tokens or raw request bodies as attributes.
"""

from __future__ import annotations

import contextvars
import itertools
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

log = logging.getLogger("groww_claude.trace")

_state = {"enabled": False, "sql": False}
_depth: contextvars.ContextVar[int] = contextvars.ContextVar("trace_depth", default=0)
_tag: contextvars.ContextVar[str] = contextvars.ContextVar("trace_tag", default="main")
_request_ids = itertools.count(1)
_sql_hooked = False
MAX_VALUE = 90  # characters per attribute value


def configure(enabled: bool, sql: bool = False) -> None:
    """Switch tracing on or off for the whole process (called once at startup)."""
    _state["enabled"] = bool(enabled)
    _state["sql"] = bool(enabled and sql)
    if _state["sql"]:
        _hook_sql()


def enabled() -> bool:
    return _state["enabled"]


def _short(value: Any) -> str:
    text = f"{value:.1f}" if isinstance(value, float) else str(value)
    return text if len(text) <= MAX_VALUE else text[: MAX_VALUE - 3] + "..."


def _fmt(attrs: dict[str, Any]) -> str:
    parts = []
    for key, value in attrs.items():
        if value is None:
            continue
        # Positional-style attributes (key starting with "_") print as bare values.
        parts.append(_short(value) if key.startswith("_") else f"{key}={_short(value)}")
    return " ".join(parts)


def _emit(depth: int, mark: str, text: str) -> None:
    log.info("[%s] %s%s %s", _tag.get(), "│ " * depth, mark, text.rstrip())


def event(name: str, **attrs: Any) -> None:
    """A single line at the current depth (no timing)."""
    if _state["enabled"]:
        _emit(_depth.get(), "·", f"{name} {_fmt(attrs)}")


class Span:
    """One timed stage. Use `span()` normally; `start()`/`end()` exist for places where a
    `with` block can't wrap the work (Flask's before/after request hooks)."""

    __slots__ = ("name", "attrs", "note", "_t0", "_token", "_tag_token", "_depth")

    def __init__(self, name: str, **attrs: Any) -> None:
        self.name, self.attrs, self.note = name, attrs, {}
        self._t0 = 0.0
        self._token = self._tag_token = None
        self._depth = 0

    def start(self, tag: str | None = None) -> Span:
        if tag is not None:  # a new root: own tag, depth restarts at 0
            self._tag_token = _tag.set(tag)
        self._depth = 0 if tag is not None else _depth.get()
        self._token = _depth.set(self._depth + 1)
        _emit(self._depth, "┌", f"{self.name} {_fmt(self.attrs)}")
        self._t0 = time.perf_counter()
        return self

    def end(self, error: BaseException | None = None) -> None:
        ms = (time.perf_counter() - self._t0) * 1000
        if error is not None:
            self.note["error"] = type(error).__name__
        _emit(self._depth, "└", f"{self.name} {ms:.1f} ms {_fmt(self.note)}")
        if self._token is not None:
            _depth.reset(self._token)
            self._token = None
        if self._tag_token is not None:
            _tag.reset(self._tag_token)
            self._tag_token = None


@contextmanager
def span(name: str, tag: str | None = None, **attrs: Any) -> Iterator[dict[str, Any]]:
    """Time a block. Yields a dict; whatever you put in it is printed when the block ends.
    `tag` starts a new root (e.g. a background job on its own thread)."""
    if not _state["enabled"]:
        yield {}
        return
    sp = Span(name, **attrs).start(tag)
    try:
        yield sp.note
    except BaseException as exc:
        sp.end(exc)
        raise
    sp.end()


def next_request_tag() -> str:
    return f"req {next(_request_ids)}"


# ------------------------------------------------------------------------- SQL
def _hook_sql() -> None:
    """Print each SQL statement (never its parameters) with its duration."""
    global _sql_hooked
    if _sql_hooked:
        return
    from sqlalchemy import event as sa_event
    from sqlalchemy.engine import Engine

    def before(conn, cursor, statement, params, context, executemany):
        conn.info.setdefault("trace_t0", []).append(time.perf_counter())

    def after(conn, cursor, statement, params, context, executemany):
        if not _state["sql"]:
            return
        t0 = conn.info.get("trace_t0", [time.perf_counter()]).pop()
        sql = " ".join(statement.split())
        rows = cursor.rowcount if cursor.rowcount is not None and cursor.rowcount >= 0 else None
        event("sql", _ms=f"{(time.perf_counter() - t0) * 1000:.1f} ms", rows=rows, _q=sql)

    sa_event.listen(Engine, "before_cursor_execute", before)
    sa_event.listen(Engine, "after_cursor_execute", after)
    _sql_hooked = True
