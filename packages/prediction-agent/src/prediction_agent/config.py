"""The agent's own configuration (independent of any app that calls it).

Like SignalDesk's config.toml: a committed `config.toml` (no secrets) next to the package's
pyproject, with env vars that override it. Looked up in this order:
  1. `--config PATH` on the command line
  2. env PREDICTION_AGENT_CONFIG
  3. `prediction_agent.toml` in the current folder (a private override, git-ignored)
  4. the package's own `config.toml` (when run from the source tree)
  5. built-in defaults
Env overrides: PREDICTION_AGENT_PORT, PREDICTION_AGENT_MODEL, PREDICTION_AGENT_TRACE.
Relative paths are resolved against the config file's folder (or the current folder when
there is no file). Every key is documented in config.toml.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .logs import LogSettings

CONFIG_ENV = "PREDICTION_AGENT_CONFIG"
DEFAULT_FILE = "prediction_agent.toml"
PACKAGE_ROOT = Path(__file__).resolve().parents[2]  # folder with pyproject.toml (source tree)
PACKAGE_CONFIG = PACKAGE_ROOT / "config.toml"
EFFORTS = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class AgentConfig:
    # [server]
    host: str = "127.0.0.1"
    port: int = 5051
    workers: int = 1  # predictions run one at a time by default (subscription rate limits)
    keep_jobs: int = 100
    # [llm]
    model: str | None = None  # None = Claude Code's default model for your plan
    effort: str | None = "medium"
    max_turns: int = 30
    timeout_seconds: int = 600
    cli_path: str | None = None  # None = the Claude Code CLI bundled with claude-agent-sdk
    web_search_default: bool = False
    # [limits]
    max_change_pct: float = 20.0  # reject a predicted open further than this from the close
    # [storage]
    workdir: Path = field(default_factory=lambda: Path("data/workdir"))
    log_file: Path | None = field(default_factory=lambda: Path("data/predictions.jsonl"))
    transcripts_dir: Path | None = field(default_factory=lambda: Path("data/transcripts"))
    # [debug]
    trace: bool = False
    # [logging]
    logging: LogSettings = field(default_factory=LogSettings)
    source: Path | None = None  # config file used, if any

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"


def load_config(path: str | Path | None = None) -> AgentConfig:
    if path is None:
        env = os.getenv(CONFIG_ENV)
        if env:
            path = Path(env)
        elif (Path.cwd() / DEFAULT_FILE).exists():
            path = Path.cwd() / DEFAULT_FILE
        elif PACKAGE_CONFIG.exists() and (PACKAGE_ROOT / "pyproject.toml").exists():
            path = PACKAGE_CONFIG
    raw: dict = {}
    base = Path.cwd()
    if path is not None:
        path = Path(path).expanduser()
        with path.open("rb") as fh:  # a named file must exist
            raw = tomllib.load(fh)
        base = path.parent
    server, llm = raw.get("server", {}), raw.get("llm", {})
    limits, storage = raw.get("limits", {}), raw.get("storage", {})
    debug = raw.get("debug", {})
    d = AgentConfig()

    def resolve(val: str | None) -> Path | None:
        if not val:
            return None
        p = Path(val).expanduser()
        return p if p.is_absolute() else base / p

    host = str(server.get("host", d.host))
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("prediction agent: server.host must be local (127.0.0.1)")
    port = int(os.getenv("PREDICTION_AGENT_PORT") or server.get("port", d.port))
    effort = llm.get("effort", d.effort) or None
    cfg = AgentConfig(
        host=host,
        port=port,
        workers=int(server.get("workers", d.workers)),
        keep_jobs=int(server.get("keep_jobs", d.keep_jobs)),
        model=os.getenv("PREDICTION_AGENT_MODEL") or llm.get("model") or None,
        effort=effort,
        max_turns=int(llm.get("max_turns", d.max_turns)),
        timeout_seconds=int(llm.get("timeout_seconds", d.timeout_seconds)),
        cli_path=llm.get("cli_path") or None,
        web_search_default=bool(llm.get("web_search_default", d.web_search_default)),
        max_change_pct=float(limits.get("max_change_pct", d.max_change_pct)),
        workdir=resolve(storage.get("workdir", str(d.workdir))) or base / d.workdir,
        log_file=resolve(storage.get("log_file", str(d.log_file))),
        transcripts_dir=resolve(storage.get("transcripts_dir", str(d.transcripts_dir))),
        logging=LogSettings.from_dict(raw.get("logging", {}), base),
        trace=_flag("PREDICTION_AGENT_TRACE", debug.get("trace", False)),
        source=path,
    )
    problems = []
    if not 1 <= cfg.port <= 65535:
        problems.append("server.port must be 1-65535")
    if not 1 <= cfg.workers <= 4:
        problems.append("server.workers must be 1-4")
    if effort not in (None, *EFFORTS):
        problems.append(f"llm.effort must be one of {', '.join(EFFORTS)}")
    if cfg.max_turns < 1 or cfg.timeout_seconds < 10:
        problems.append("llm.max_turns must be >= 1 and llm.timeout_seconds >= 10")
    if not 0 < cfg.max_change_pct <= 100:
        problems.append("limits.max_change_pct must be in (0, 100]")
    if problems:
        raise ValueError("prediction agent config: " + "; ".join(problems))
    return cfg


def _flag(env: str, configured) -> bool:
    """An on/off setting: the env var (1/true/yes/on) wins over the config file."""
    raw = os.getenv(env)
    if raw is None:
        return bool(configured)
    return raw.strip().lower() in ("1", "true", "yes", "on")
