"""Opt-in execution trace: watch every stage of startup, each HTTP request and each
prediction run, with timings (same design as SignalDesk's trace, own copy: no coupling).

Off by default and nearly free when off. Turn it on with `PREDICTION_AGENT_TRACE=1` (or
`[debug] trace = true` in the agent's config.toml). Output goes to the
`prediction_agent.trace` logger, so it lands on the console and in the log file, through
the same secret-masking filter.

    [job 4f2a] ┌ job symbols=NSE_RELIANCE,NSE_INFY waited_s=0.0
    [job 4f2a] │ ┌ predict request=example-001 instruments=2 context=1 web=False
    [job 4f2a] │ │ ┌ prompt.build
    [job 4f2a] │ │ └ prompt.build 1.2 ms chars=5210
    [job 4f2a] │ │ ┌ llm.run model=default effort=medium max_turns=30
    [job 4f2a] │ │ │ · claude.init model=claude-opus-5-5 api_key_source=none
    [job 4f2a] │ │ │ ┌ tool.sessions symbol=NSE_NIFTY count=5
    [job 4f2a] │ │ │ └ tool.sessions 0.1 ms chars=941
    [job 4f2a] │ │ └ llm.run 17310.2 ms turns=5 tools=3 cost_usd=0.0883
    [job 4f2a] │ │ ┌ answer.check calls=2
    [job 4f2a] │ │ └ answer.check 0.3 ms predicted=2 rejected=0
    [job 4f2a] │ └ predict 17330.4 ms
    [job 4f2a] └ job 17335.0 ms status=done

Every line of one request carries the same `[req N]` tag and every line of one run
`[job <id>]`, so concurrent work stays readable.

Usage in code:
    with trace.span("answer.check", calls=n) as sp:
        ...
        sp["rejected"] = len(errors)   # extra facts printed on the closing line
    trace.event("claude.init", model=m)  # a one-line note at the current depth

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

log = logging.getLogger("prediction_agent.trace")

_state = {"enabled": False}
_depth: contextvars.ContextVar[int] = contextvars.ContextVar("trace_depth", default=0)
_tag: contextvars.ContextVar[str] = contextvars.ContextVar("trace_tag", default="main")
_request_ids = itertools.count(1)
MAX_VALUE = 90  # characters per attribute value


def configure(enabled: bool) -> None:
    """Switch tracing on or off for the whole process (called once at startup)."""
    _state["enabled"] = bool(enabled)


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
    `with` block can't wrap the work (the HTTP handler)."""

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
