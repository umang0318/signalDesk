"""Logging for the whole app, configured from the [logging] section of config.toml.

Every module just does `log = logging.getLogger(__name__)`; this module decides where
records go (console and/or a rotating file), at what level, and in what format.
A redaction filter on every handler masks the Groww API key/secret and anything that
looks like an access token, so secrets can't reach the console or the log files.
"""

from __future__ import annotations

import logging
import logging.config
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

# JWTs (Groww access tokens and API keys are JWT-like), Bearer headers, and long
# unbroken key-like strings.
_TOKEN_PATTERNS = [
    re.compile(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+(?:\.[A-Za-z0-9_\-]+)?"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+"),
    re.compile(r"\b[A-Za-z0-9_\-]{40,}\b"),
]
REDACTED = "***"


@dataclass(frozen=True)
class LoggingSettings:
    level: str = "INFO"
    console: bool = True
    file: Path | None = None  # None = no log file
    max_bytes: int = 5_000_000
    backup_count: int = 5
    format: str = DEFAULT_FORMAT
    # Per-logger overrides, e.g. {"groww_claude.broker": "DEBUG", "werkzeug": "WARNING"}
    levels: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], project_root: Path) -> LoggingSettings:
        level = str(raw.get("level", "INFO")).upper()
        if level not in LEVELS:
            raise ValueError(f"config.toml: logging.level must be one of {LEVELS}")
        levels = {str(k): str(v).upper() for k, v in (raw.get("levels") or {}).items()}
        bad = {k: v for k, v in levels.items() if v not in LEVELS}
        if bad:
            raise ValueError(f"config.toml: unknown level(s) in logging.levels: {bad}")
        file = raw.get("file", "logs/groww-claude.log")
        path = None
        if file:
            path = Path(file).expanduser()
            if not path.is_absolute():
                path = project_root / path
        return cls(
            level=level,
            console=bool(raw.get("console", True)),
            file=path,
            max_bytes=int(raw.get("max_bytes", 5_000_000)),
            backup_count=int(raw.get("backup_count", 5)),
            format=str(raw.get("format", DEFAULT_FORMAT)),
            levels=levels,
        )


class RedactSecrets(logging.Filter):
    """Masks known secret values and token-shaped strings in the final message."""

    def __init__(self, secrets: list[str] | None = None) -> None:
        super().__init__()
        self.secrets = [s for s in (secrets or []) if s and len(s) >= 6]

    def add_secret(self, value: str) -> None:
        if value and len(value) >= 6 and value not in self.secrets:
            self.secrets.append(value)

    def redact(self, text: str) -> str:
        for s in self.secrets:
            text = text.replace(s, REDACTED)
        for pat in _TOKEN_PATTERNS:
            text = pat.sub(lambda m: (m.group(1) if m.lastindex else "") + REDACTED, text)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        clean = self.redact(msg)
        if clean != msg:
            record.msg, record.args = clean, None
        if record.exc_info and not record.exc_text:
            record.exc_text = self.redact(logging.Formatter().formatException(record.exc_info))
        elif record.exc_text:
            record.exc_text = self.redact(record.exc_text)
        return True


# One shared filter so secrets learnt at runtime apply to every handler.
redactor = RedactSecrets()


def configure_logging(cfg: LoggingSettings, secrets: list[str] | None = None) -> None:
    for s in secrets or []:
        redactor.add_secret(s)
    handlers: dict[str, dict] = {}
    if cfg.console:
        handlers["console"] = {
            "class": "logging.StreamHandler",
            "formatter": "default",
            "filters": ["redact"],
        }
    if cfg.file:
        cfg.file.parent.mkdir(parents=True, exist_ok=True)
        handlers["file"] = {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(cfg.file),
            "maxBytes": cfg.max_bytes,
            "backupCount": cfg.backup_count,
            "encoding": "utf-8",
            "formatter": "default",
            "filters": ["redact"],
        }
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "filters": {"redact": {"()": lambda: redactor}},
            "formatters": {"default": {"format": cfg.format}},
            "handlers": handlers or {"null": {"class": "logging.NullHandler"}},
            "root": {"level": cfg.level, "handlers": list(handlers) or ["null"]},
            "loggers": {
                # Quiet, chatty third-party loggers unless asked for.
                "urllib3": {"level": "WARNING"},
                "werkzeug": {"level": "WARNING"},
                **{name: {"level": lvl} for name, lvl in cfg.levels.items()},
            },
        }
    )
