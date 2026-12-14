"""Logging for the agent, owned by the agent (configured from its own [logging] table).

  - Console and/or a rotating log file (default logs/prediction-agent.log).
  - Same line layout as SignalDesk. Every line from a prediction carries its job id:
    `[job 1a2b3c]` (a contextvar, so it
    follows the run into the SDK's async tasks and tool handlers).
  - Secrets are masked in every line: Anthropic API keys, OAuth tokens, Bearer/JWT tokens,
    and any value of an env var named *KEY*/*TOKEN*/*SECRET* seen at startup.
  - Per-run transcripts (one JSON file per job: input digest, model turns, tool calls with
    arguments and results, raw answer, checks, timings) under storage.transcripts_dir,
    when logging.transcripts is on. They hold market data and the model's text only.

What is logged at each level:
  INFO   startup/config, each job (symbols, options), LLM start/end (model, auth source,
         turns, duration, cost), every tool call (args, duration, size), each
         rejected/missing prediction, HTTP requests (method, path, status, ms)
  DEBUG  the model's text between tool calls, tool results (truncated), Claude Code's
         stderr, the full prompt
"""

from __future__ import annotations

import contextvars
import json
import logging
import logging.config
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

job_id: contextvars.ContextVar[str] = contextvars.ContextVar("job_id", default="-")

# Same layout as SignalDesk's log lines; %(ctx)s adds "[job <id>] " inside a prediction run
# (trace lines carry their own tag, so they skip it).
DEFAULT_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(ctx)s%(message)s"

_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),  # Anthropic API keys / OAuth tokens
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{12,}"),
    re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}"),  # JWT
]
_SECRET_ENV = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD)", re.I)


class Redactor(logging.Filter):
    """Masks secrets in the final message, and tags the record with the job id."""

    def __init__(self) -> None:
        super().__init__()
        self.literals: set[str] = set()

    def add_env_secrets(self, environ=None) -> None:
        for name, value in (os.environ if environ is None else environ).items():
            if _SECRET_ENV.search(name) and value and len(value) >= 8:
                self.literals.add(value)

    def mask(self, text: str) -> str:
        for lit in self.literals:
            text = text.replace(lit, "***")
        for pat in _PATTERNS:
            text = pat.sub("***", text)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        record.job = job = job_id.get()
        trace_line = record.name == "prediction_agent.trace"
        record.ctx = f"[job {job}] " if job != "-" and not trace_line else ""
        msg = record.getMessage()
        masked = self.mask(msg)
        if masked != msg:
            record.msg, record.args = masked, None
        return True


redactor = Redactor()


@dataclass(frozen=True)
class LogSettings:
    level: str = "INFO"
    console: bool = True
    file: Path | None = None
    max_bytes: int = 5 * 1024 * 1024
    backup_count: int = 5
    format: str = DEFAULT_FORMAT
    transcripts: bool = True
    levels: dict[str, str] = field(default_factory=dict)  # per-logger overrides

    @classmethod
    def from_dict(cls, raw: dict, base: Path) -> LogSettings:
        level = str(raw.get("level", "INFO")).upper()
        if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise ValueError("prediction agent config: logging.level must be DEBUG/INFO/...")
        file = raw.get("file", "logs/prediction-agent.log")
        path = None
        if file:
            path = Path(file).expanduser()
            path = path if path.is_absolute() else base / path
        return cls(
            level=level,
            console=bool(raw.get("console", True)),
            file=path,
            max_bytes=int(raw.get("max_bytes", cls.max_bytes)),
            backup_count=int(raw.get("backup_count", cls.backup_count)),
            format=str(raw.get("format", DEFAULT_FORMAT)),
            transcripts=bool(raw.get("transcripts", True)),
            levels={
                "prediction_agent.access": "INFO",
                **{str(k): str(v).upper() for k, v in (raw.get("levels") or {}).items()},
            },
        )


def configure(settings: LogSettings, verbose: bool = False) -> None:
    redactor.add_env_secrets()
    handlers: dict[str, dict] = {}
    if settings.console:
        handlers["console"] = {
            "class": "logging.StreamHandler",
            "formatter": "default",
            "filters": ["redact"],
        }
    if settings.file:
        settings.file.parent.mkdir(parents=True, exist_ok=True)
        handlers["file"] = {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(settings.file),
            "maxBytes": settings.max_bytes,
            "backupCount": settings.backup_count,
            "encoding": "utf-8",
            "formatter": "default",
            "filters": ["redact"],
        }
    level = "DEBUG" if verbose else settings.level
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "filters": {"redact": {"()": lambda: redactor}},
            "formatters": {"default": {"format": settings.format}},
            "handlers": handlers,
            "root": {"level": "WARNING", "handlers": list(handlers)},
            "loggers": {
                "prediction_agent": {"level": level},
                "claude_agent_sdk": {"level": "WARNING"},
                **{name: {"level": lvl} for name, lvl in settings.levels.items()},
            },
        }
    )


def short(value: Any, limit: int = 300) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    text = " ".join(text.split())
    return text if len(text) <= limit else f"{text[:limit]}… ({len(text)} chars)"


class Transcript:
    """Collects one run's events and writes them as one JSON file (masked)."""

    def __init__(self, directory: Path | None, job: str, request_id: str) -> None:
        self.directory = directory
        self.data: dict[str, Any] = {
            "job": job,
            "request_id": request_id,
            "started_at": datetime.now(UTC).isoformat(),
            "events": [],
        }

    def add(self, kind: str, **fields: Any) -> None:
        self.data["events"].append({"t": datetime.now(UTC).isoformat(), "kind": kind, **fields})

    def set(self, **fields: Any) -> None:
        self.data.update(fields)

    def save(self) -> Path | None:
        if not self.directory:
            return None
        self.data["finished_at"] = datetime.now(UTC).isoformat()
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = self.directory / f"{stamp}-{self.data['job']}.json"
            path.write_text(redactor.mask(json.dumps(self.data, indent=1, default=_jsonable)))
            return path
        except OSError as exc:
            logging.getLogger(__name__).warning("Couldn't write transcript: %s", exc)
            return None


def _jsonable(obj: Any) -> Any:
    dump = getattr(obj, "model_dump", None)  # pydantic models
    return dump(mode="json") if dump else str(obj)


# The transcript of the run in progress (per job, via contextvar), or None.
current: contextvars.ContextVar[Transcript | None] = contextvars.ContextVar(
    "transcript", default=None
)


def record(kind: str, **fields: Any) -> None:
    if (t := current.get()) is not None:
        t.add(kind, **fields)
