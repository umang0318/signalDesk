"""Flask app factory: a local, read-only Groww workbench.

Layers (see README "Architecture"):
  strategies/   strategy plug-ins (registry + base class)
  marketdata    candle sources (registry) + database cache
  live, signals scan/chart views and signal labelling, strategy-agnostic
  backtest, charges, journal, decisions, watchlist   domain logic
  web/          one Flask blueprint per feature
"""

from __future__ import annotations

import contextlib
import logging
import time
from pathlib import Path

from flask import Flask, g, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from . import journal
from . import watchlist as wl
from .broker import ReadOnlyGroww
from .config import PROJECT_ROOT, CredentialsError, load_credentials, load_settings
from .logging_setup import configure_logging
from .marketdata import SOURCES
from .services import DatabaseUnavailable, Services
from .strategies import all_strategies
from .web import BLUEPRINTS

# Product name shown in the sidebar and browser tab (package name stays groww_claude).
APP_NAME = "SignalDesk"
APP_TAGLINE = "Intraday signals · Backtests · Journal"

log = logging.getLogger(__name__)
access_log = logging.getLogger("groww_claude.access")


def create_app(
    broker: ReadOnlyGroww | None = None,
    db_url: str | None = None,
    legacy_watchlist: Path | None = None,
) -> Flask:
    app = Flask(__name__)
    legacy = legacy_watchlist or PROJECT_ROOT / "data" / "watchlist.json"

    def on_first_connect(s) -> None:
        wl.seed_defaults(s, legacy)
        journal.migrate_old_trades(s)

    svc = Services(broker or ReadOnlyGroww(load_credentials), db_url, on_init=on_first_connect)
    app.extensions["services"] = svc
    for bp in BLUEPRINTS:
        app.register_blueprint(bp)

    @app.before_request
    def _start_timer():
        g.started = time.monotonic()

    @app.after_request
    def _log_request(resp):
        if request.path.startswith("/api/"):
            ms = (time.monotonic() - g.get("started", time.monotonic())) * 1000
            level = logging.WARNING if resp.status_code >= 400 else logging.INFO
            access_log.log(
                level,
                "%s %s -> %d in %.0f ms",
                request.method,
                request.full_path.rstrip("?"),
                resp.status_code,
                ms,
            )
        return resp

    @app.errorhandler(Exception)
    def _unhandled(exc):
        if isinstance(exc, HTTPException):
            return exc
        log.exception("Unhandled error on %s %s", request.method, request.path)
        if request.path.startswith("/api/"):
            return jsonify({"data": None, "error": "Internal error (details in the log file)"}), 500
        return render_template("error.html", message="Something went wrong. See the log file."), 500

    @app.errorhandler(DatabaseUnavailable)
    def db_down(exc):
        if request.path.startswith("/api/"):
            return jsonify({"data": None, "error": str(exc)}), 503
        return render_template("error.html", message=str(exc)), 503

    def param_default(strategy, param):
        """A param's form value: config.toml [strategies.<slug>] override, else default."""
        return svc.settings.strategy_defaults.get(strategy.slug, {}).get(param.name, param.default)

    @app.context_processor
    def layout_context():
        # Connect early so the sidebar can show which database is in use.
        with contextlib.suppress(DatabaseUnavailable):
            svc.Session  # noqa: B018
        return {
            "app_name": APP_NAME,
            "app_tagline": APP_TAGLINE,
            "nav_strategies": all_strategies(),
            "default_source": svc.settings.data_source,
            "sources": SOURCES,
            "db_label": svc.db_label,
            "param_default": param_default,
        }

    return app


def main() -> None:
    settings = load_settings()
    secrets: list[str] = []
    with contextlib.suppress(CredentialsError):
        creds = load_credentials()
        secrets = [creds.api_key, creds.api_secret]
    configure_logging(settings.logging, secrets)
    log.info(
        "Starting %s on http://127.0.0.1:%d (data source %s, cache %s, log file %s)",
        APP_NAME,
        settings.port,
        settings.data_source,
        settings.cache_mode,
        settings.logging.file or "off",
    )
    # Bind to localhost only: this page shows private account data.
    create_app().run(host="127.0.0.1", port=settings.port, debug=False)
