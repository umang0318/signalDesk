"""Read-only wrapper around the official Groww SDK.

Only data-reading calls are exposed. Order placement, modification and cancellation
are deliberately not wrapped, so nothing in this app can change the account.
"""

from __future__ import annotations

import contextlib
import io
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from typing import Any

from . import trace
from .config import Credentials
from .logging_setup import redactor

log = logging.getLogger(__name__)

TIMEOUT = 10


class BrokerError(RuntimeError):
    """A sanitised error safe to show in the UI (never contains credentials)."""


class LoginError(BrokerError):
    """Groww refused the login, usually because the key isn't approved for the day."""


def _default_client_factory(creds: Credentials) -> Any:
    from growwapi import GrowwAPI

    # The SDK prints a changelog banner on init; keep stdout quiet.
    with contextlib.redirect_stdout(io.StringIO()):
        token = GrowwAPI.get_access_token(api_key=creds.api_key, secret=creds.api_secret)
        return GrowwAPI(token)


class RateLimiter:
    """Thread-safe limiter over one or more rolling windows.

    `RateLimiter(8)` allows 8 calls per second; `RateLimiter(20, per_minute=500)` also
    caps calls per minute. Callers over the limit wait for a free slot. `pause()` blocks
    everyone for a while (used after Groww says a limit was breached)."""

    MARGIN = 0.05  # seconds; keeps network jitter from squeezing in an extra call

    def __init__(
        self,
        per_second: float,
        per_minute: float | None = None,
        clock=time.monotonic,
        sleep=time.sleep,
    ) -> None:
        if per_second <= 0 or (per_minute is not None and per_minute <= 0):
            raise ValueError("rate limits must be positive")
        self.per_second, self.per_minute = per_second, per_minute
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()
        self._paused_until = 0.0
        # (max calls, window seconds, timestamps). Fractional limits like 0.5/s
        # become 1 call per 2 seconds.
        self._windows: list[tuple[int, float, deque[float]]] = []
        for rate, span in ((per_second, 1.0), (per_minute, 60.0)):
            if rate is not None:
                n = max(1, int(rate))
                self._windows.append((n, n / rate * span + self.MARGIN, deque()))

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = self._clock()
                wait = self._paused_until - now
                for n, window, calls in self._windows:
                    while calls and now - calls[0] >= window:
                        calls.popleft()
                    if len(calls) >= n:
                        wait = max(wait, window - (now - calls[0]))
                if wait <= 0:
                    for _, _, calls in self._windows:
                        calls.append(now)
                    return
            self._sleep(max(wait, 0.001))

    def pause(self, seconds: float) -> None:
        with self._lock:
            self._paused_until = max(self._paused_until, self._clock() + seconds)


# Groww applies limits per request *type*; every API in a type shares the budget.
# https://groww.in/trade-api/docs/curl (Rate Limits). Historical candles aren't listed
# there, so they get their own conservative bucket.
CATEGORY_OF = {
    "get_user_profile": "non_trading",
    "get_available_margin_details": "non_trading",
    "get_holdings_for_user": "non_trading",
    "get_positions_for_user": "non_trading",
    "get_historical_candles": "historical",
    "get_ltp": "live_data",
}


class ReadOnlyGroww:
    def __init__(
        self,
        creds_loader: Callable[[], Credentials],
        client_factory: Callable[[Credentials], Any] = _default_client_factory,
        rate_limit_per_second: float | None = None,
        category_limits: dict[str, tuple[float, float | None]] | None = None,
        max_retries: int | None = None,
        retry_base_seconds: float | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._creds_loader = creds_loader
        self._factory = client_factory
        self._client: Any = None
        self._lock = threading.Lock()
        self._sleep = sleep
        if None in (rate_limit_per_second, category_limits, max_retries, retry_base_seconds):
            from .config import load_settings

            cfg = load_settings()
            rate_limit_per_second = rate_limit_per_second or cfg.rate_limit_per_second
            category_limits = category_limits if category_limits is not None else cfg.api_limits
            max_retries = cfg.max_retries if max_retries is None else max_retries
            retry_base_seconds = retry_base_seconds or cfg.retry_base_seconds
        # One overall cap for every request, plus one limiter per Groww request type.
        self.limiter = RateLimiter(rate_limit_per_second)
        self.category_limiters = {
            cat: RateLimiter(ps, pm) for cat, (ps, pm) in (category_limits or {}).items()
        }
        self.max_retries = max_retries
        self.retry_base_seconds = retry_base_seconds

    def _acquire(self, category: str) -> None:
        if lim := self.category_limiters.get(category):
            lim.acquire()
        self.limiter.acquire()

    def _get_client(self, fresh: bool = False) -> Any:
        with self._lock:
            if self._client is None or fresh:
                try:
                    self._acquire("auth")  # token requests have their own (small) budget
                    creds = self._creds_loader()
                    # Make sure these can never appear in any log line.
                    redactor.add_secret(creds.api_key)
                    redactor.add_secret(creds.api_secret)
                    with trace.span("groww.login", _note="new access token (GrowwAPI)"):
                        self._client = self._factory(creds)
                    log.info("Logged in to Groww (new access token)")
                except Exception as exc:  # noqa: BLE001
                    self._client = None
                    log.error("Groww login failed: %s", _describe(exc, during_auth=True))
                    raise LoginError(_describe(exc, during_auth=True)) from None
            return self._client

    def _call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        category = CATEGORY_OF.get(name, "non_trading")
        reauthed = False
        rate_retries = 0
        while True:
            client = self._get_client()
            waited = time.monotonic()
            self._acquire(category)
            started = time.monotonic()
            try:
                with trace.span("groww.api", _name=name, _cat=f"[{category}]") as sp:
                    sp["rate_wait_ms"] = (started - waited) * 1000
                    result = getattr(client, name)(*args, **kwargs)
                log.debug(
                    "Groww %s [%s] ok in %.0f ms %s",
                    name,
                    category,
                    (time.monotonic() - started) * 1000,
                    _describe_args(kwargs),
                )
                return result
            except Exception as exc:  # noqa: BLE001
                if _is_rate_limit_error(exc) and rate_retries < self.max_retries:
                    # Back off (1s, 2s, 4s, ...) and hold every caller of this type meanwhile.
                    delay = self.retry_base_seconds * (2**rate_retries)
                    rate_retries += 1
                    log.warning("Groww rate limit hit on %s, retrying in %.1fs", name, delay)
                    if lim := self.category_limiters.get(category):
                        lim.pause(delay)
                    else:
                        self._sleep(delay)
                    continue
                # Access tokens expire daily; get a new one once on a 401.
                if not reauthed and _is_auth_error(exc):
                    log.info("Groww token rejected, re-authenticating")
                    reauthed = True
                    self._get_client(fresh=True)
                    continue
                log.warning("Groww %s [%s] failed: %s", name, category, _describe(exc))
                raise BrokerError(_describe(exc)) from None

    def reset(self) -> None:
        with self._lock:
            self._client = None

    # ---- read-only endpoints ----
    def profile(self) -> dict:
        return self._call("get_user_profile", timeout=TIMEOUT)

    def margins(self) -> dict:
        return self._call("get_available_margin_details", timeout=TIMEOUT)

    def holdings(self) -> dict:
        return self._call("get_holdings_for_user", timeout=TIMEOUT)

    def positions(self) -> dict:
        return self._call("get_positions_for_user", timeout=TIMEOUT)

    def historical_candles(
        self, exchange: str, symbol: str, start: str, end: str, interval: str = "5minute"
    ) -> dict:
        """Historical OHLCV candles. `start`/`end` are 'YYYY-MM-DD HH:MM:SS' in IST."""
        return self._call(
            "get_historical_candles",
            exchange=exchange,
            segment="CASH",
            groww_symbol=f"{exchange}-{symbol}",
            start_time=start,
            end_time=end,
            candle_interval=interval,
            timeout=30,
        )

    def ltp(self, exchange_symbols: Iterable[str], segment: str = "CASH") -> dict:
        symbols = tuple(exchange_symbols)
        if not symbols:
            return {}
        return self._call(
            "get_ltp", exchange_trading_symbols=symbols, segment=segment, timeout=TIMEOUT
        )


def _describe_args(kwargs: dict) -> str:
    """Short, safe summary of call arguments for debug logs (no tokens are passed here)."""
    keep = ("groww_symbol", "start_time", "end_time", "candle_interval", "segment")
    parts = [f"{k}={kwargs[k]}" for k in keep if k in kwargs]
    if "exchange_trading_symbols" in kwargs:
        parts.append(f"symbols={len(kwargs['exchange_trading_symbols'])}")
    return " ".join(parts)


def _is_auth_error(exc: Exception) -> bool:
    """Expired/invalid token (401). 403 'forbidden' is a permissions problem and a new
    token wouldn't help, so it is deliberately not matched."""
    return (
        type(exc).__name__ == "GrowwAPIAuthenticationException"
        or str(getattr(exc, "code", "")) == "401"
    )


def _is_rate_limit_error(exc: Exception) -> bool:
    msg = (getattr(exc, "msg", None) or str(exc)).lower()
    return (
        type(exc).__name__ == "GrowwAPIRateLimitException"
        or str(getattr(exc, "code", "")) == "429"
        or "rate limit" in msg
    )


def _describe(exc: Exception, during_auth: bool = False) -> str:
    kind = type(exc).__name__
    msg = getattr(exc, "msg", None) or str(exc) or kind
    # Never echo anything that could be a long token back to the UI.
    if len(msg) > 300:
        msg = msg[:300] + "..."
    prefix = "Could not authenticate with Groww" if during_auth else "Groww API error"
    hint = ""
    if during_auth:
        hint = (
            " Check that the API key is active and approved for today in "
            "Groww > Settings > Trading APIs (approval keys need a daily approval)."
        )
    if _is_rate_limit_error(exc):
        hint = (
            " Groww is still rate-limiting after several retries. Wait a minute, or lower "
            "the limits under [groww] in config.toml."
        )
    if "forbidden" in msg.lower():
        hint = (
            " Your Groww API key doesn't have access to this data. Enable market/historical "
            "data access for the key on Groww, or switch the data source to Sample for now."
        )
    return f"{prefix} ({kind}): {msg.rstrip('.')}.{hint}"
