"""Credential loading. Values are read at runtime and never printed or logged."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from .charges import ChargeRates
from .logging_setup import LoggingSettings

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


# --------------------------------------------------------------------- settings
CONFIG_FILE = PROJECT_ROOT / "config.toml"
# From groww.in/trade-api/docs (Rate Limits). "historical" isn't documented by Groww,
# so it uses a conservative guess.
DEFAULT_API_LIMITS = {
    "auth": (5, 30),
    "live_data": (10, 300),
    "non_trading": (20, 500),
    "historical": (3, 100),
}
DB_BACKENDS = ("postgres", "sqlite", "auto")


@dataclass(frozen=True)
class Settings:
    db_backend: str = "auto"
    postgres_url: str = "postgresql+psycopg://localhost/groww"
    sqlite_path: Path = PROJECT_ROOT / "data" / "groww.db"
    port: int = 5050
    data_source: str = "groww"
    rate_limit_per_second: float = 8.0
    # Groww request type -> (per second, per minute)
    api_limits: dict = field(default_factory=lambda: dict(DEFAULT_API_LIMITS))
    max_retries: int = 4
    retry_base_seconds: float = 1.0
    cache_mode: str = "incremental"
    logging: LoggingSettings = field(default_factory=LoggingSettings)
    max_days_per_request: int = 30
    charges: ChargeRates = field(default_factory=ChargeRates)
    # [strategies.<slug>] tables: default values for that strategy's params.
    strategy_defaults: dict[str, dict] = field(default_factory=dict)
    # [next_open] table: defaults for the next-day open forecast page.
    next_open_defaults: dict = field(default_factory=dict)
    # [prediction_agent] table: where the separate agent process listens, what to send it.
    prediction_agent: dict = field(default_factory=dict)
    # [scanner] table: news + volume scanner (parsed by scanner.ScannerConfig).
    scanner: dict = field(default_factory=dict)
    # [intraday_scan] table: terminal scanners (parsed by intraday_scan.config.ScanConfig).
    intraday_scan: dict = field(default_factory=dict)
    # [debug] table: opt-in execution trace (see trace.py). Env GROWW_TRACE / GROWW_TRACE_SQL win.
    trace: bool = False
    trace_sql: bool = False

    @property
    def sqlite_url(self) -> str:
        return f"sqlite:///{self.sqlite_path}"

    def database_urls(self) -> list[str]:
        """Databases to try, in order. DATABASE_URL (env) always wins."""
        if env := os.getenv("DATABASE_URL"):
            return [env]
        if self.db_backend == "postgres":
            return [self.postgres_url]
        if self.db_backend == "sqlite":
            return [self.sqlite_url]
        return [self.postgres_url, self.sqlite_url]


def load_settings(path: Path | None = None) -> Settings:
    path = path or Path(os.getenv("GROWW_CONFIG", CONFIG_FILE))
    raw: dict = {}
    if path.exists():
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    db = raw.get("database", {})
    app = raw.get("app", {})
    groww = raw.get("groww", {})
    rate = float(os.getenv("GROWW_RATE_LIMIT") or groww.get("rate_limit_per_second", 8))
    if rate <= 0:
        raise ValueError("config.toml: groww.rate_limit_per_second must be greater than 0")
    data = raw.get("data", {})
    debug = raw.get("debug", {})
    cache_mode = str(data.get("cache_mode", "incremental")).lower()
    if cache_mode not in ("incremental", "refresh"):
        raise ValueError('config.toml: data.cache_mode must be "incremental" or "refresh"')
    max_days = int(data.get("max_days_per_request", 30))
    if not 1 <= max_days <= 30:
        raise ValueError("config.toml: data.max_days_per_request must be between 1 and 30")
    limits = dict(DEFAULT_API_LIMITS)
    for cat, val in (groww.get("limits") or {}).items():
        try:
            ps, pm = (float(val[0]), float(val[1])) if isinstance(val, list) else (float(val), None)
        except (TypeError, ValueError, IndexError):
            raise ValueError(
                f"config.toml: groww.limits.{cat} must be [per_second, per_minute]"
            ) from None
        if ps <= 0 or (pm is not None and pm <= 0):
            raise ValueError(f"config.toml: groww.limits.{cat} must be positive")
        limits[cat] = (ps, pm)
    backend = str(db.get("backend", "auto")).lower()
    if backend not in DB_BACKENDS:
        raise ValueError(f"config.toml: database.backend must be one of {DB_BACKENDS}")
    sqlite_path = Path(db.get("sqlite_path", "data/groww.db")).expanduser()
    if not sqlite_path.is_absolute():
        sqlite_path = PROJECT_ROOT / sqlite_path
    return Settings(
        db_backend=backend,
        postgres_url=db.get("postgres_url", Settings.postgres_url),
        sqlite_path=sqlite_path,
        port=int(os.getenv("FLASK_PORT") or app.get("port", 5050)),
        data_source=os.getenv("DATA_SOURCE") or app.get("data_source", "groww"),
        rate_limit_per_second=rate,
        api_limits=limits,
        max_retries=int(groww.get("max_retries", 4)),
        retry_base_seconds=float(groww.get("retry_base_seconds", 1.0)),
        cache_mode=cache_mode,
        logging=LoggingSettings.from_dict(raw.get("logging", {}), PROJECT_ROOT),
        max_days_per_request=max_days,
        charges=ChargeRates.from_dict(raw.get("charges", {})),
        strategy_defaults={
            str(slug): dict(vals)
            for slug, vals in (raw.get("strategies") or {}).items()
            if isinstance(vals, dict)
        },
        next_open_defaults=dict(raw.get("next_open") or {}),
        prediction_agent=dict(raw.get("prediction_agent") or {}),
        scanner=dict(raw.get("scanner") or {}),
        intraday_scan=dict(raw.get("intraday_scan") or {}),
        trace=_flag("GROWW_TRACE", debug.get("trace", False)),
        trace_sql=_flag("GROWW_TRACE_SQL", debug.get("trace_sql", False)),
    )


def _flag(env: str, configured) -> bool:
    """An on/off setting: the env var (1/true/yes/on) wins over config.toml."""
    raw = os.getenv(env)
    if raw is None:
        return bool(configured)
    return raw.strip().lower() in ("1", "true", "yes", "on")
