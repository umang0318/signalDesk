"""Credential loading. Values are read at runtime and never printed or logged."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]

_KEY_LABELS = {"api-key", "api_key", "apikey", "groww_api_key"}
_SECRET_LABELS = {"api-secret", "api_secret", "apisecret", "secret", "groww_api_secret"}


@dataclass(frozen=True)
class Credentials:
    # repr=False keeps the values out of tracebacks and debug output.
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)


class CredentialsError(RuntimeError):
    pass


def parse_keys_file(text: str) -> dict[str, str]:
    """Parse lines like `API-key: <value>` / `API-secret = <value>`."""
    found: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        sep = ":" if ":" in line else "=" if "=" in line else None
        if sep is None:
            continue
        label, value = (part.strip() for part in line.split(sep, 1))
        label = label.lower()
        value = value.strip().strip('"').strip("'")
        if label in _KEY_LABELS:
            found["api_key"] = value
        elif label in _SECRET_LABELS:
            found["api_secret"] = value
    return found


def load_credentials() -> Credentials:
    """Env vars (GROWW_API_KEY / GROWW_API_SECRET) win; otherwise read the `keys` file."""
    load_dotenv(PROJECT_ROOT / ".env")
    key = os.getenv("GROWW_API_KEY")
    secret = os.getenv("GROWW_API_SECRET")

    if not (key and secret):
        keys_path = Path(os.getenv("GROWW_KEYS_FILE", PROJECT_ROOT / "keys"))
        if not keys_path.is_absolute():
            keys_path = PROJECT_ROOT / keys_path
        if keys_path.exists():
            parsed = parse_keys_file(keys_path.read_text())
            key = key or parsed.get("api_key")
            secret = secret or parsed.get("api_secret")

    if not (key and secret):
        raise CredentialsError(
            "Groww API key/secret not found. Put them in the `keys` file "
            "(API-key: ... / API-secret: ...) or set GROWW_API_KEY / GROWW_API_SECRET."
        )
    return Credentials(api_key=key, api_secret=secret)
