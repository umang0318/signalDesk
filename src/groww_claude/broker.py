"""Read-only wrapper around the official Groww SDK.

Only data-reading calls are exposed. Order placement, modification and cancellation
are deliberately not wrapped, so nothing in this app can change the account.
"""

from __future__ import annotations

import contextlib
import io
import logging
import threading
from collections.abc import Callable, Iterable
from typing import Any

from .config import Credentials

log = logging.getLogger(__name__)

TIMEOUT = 10


class BrokerError(RuntimeError):
    """A sanitised error safe to show in the UI (never contains credentials)."""


def _default_client_factory(creds: Credentials) -> Any:
    from growwapi import GrowwAPI

    # The SDK prints a changelog banner on init; keep stdout quiet.
    with contextlib.redirect_stdout(io.StringIO()):
        token = GrowwAPI.get_access_token(api_key=creds.api_key, secret=creds.api_secret)
        return GrowwAPI(token)


class ReadOnlyGroww:
    def __init__(
        self,
        creds_loader: Callable[[], Credentials],
        client_factory: Callable[[Credentials], Any] = _default_client_factory,
    ) -> None:
        self._creds_loader = creds_loader
        self._factory = client_factory
        self._client: Any = None
        self._lock = threading.Lock()

    def _get_client(self, fresh: bool = False) -> Any:
        with self._lock:
            if self._client is None or fresh:
                try:
                    self._client = self._factory(self._creds_loader())
                except Exception as exc:  # noqa: BLE001
                    self._client = None
                    raise BrokerError(_describe(exc, during_auth=True)) from None
            return self._client

    def _call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        for attempt in range(2):
            client = self._get_client(fresh=attempt == 1)
            try:
                return getattr(client, name)(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                # Access tokens expire daily; re-authenticate once on auth failure.
                if attempt == 0 and _is_auth_error(exc):
                    log.info("Groww token rejected, re-authenticating")
                    continue
                raise BrokerError(_describe(exc)) from None
        raise BrokerError("Groww request failed")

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

    def ltp(self, exchange_symbols: Iterable[str], segment: str = "CASH") -> dict:
        symbols = tuple(exchange_symbols)
        if not symbols:
            return {}
        return self._call(
            "get_ltp", exchange_trading_symbols=symbols, segment=segment, timeout=TIMEOUT
        )


def _is_auth_error(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    return "auth" in name or "401" in str(getattr(exc, "code", ""))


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
    return f"{prefix} ({kind}): {msg.rstrip('.')}.{hint}"
