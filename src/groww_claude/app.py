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

from flask import (
    Flask,
    before_render_template,
    g,
    jsonify,
    render_template,
    request,
    template_rendered,
)
from werkzeug.exceptions import HTTPException

from . import journal, trace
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
        with trace.span("db.first-connect", _what="seed watchlists, migrate old journal"):
            wl.seed_defaults(s, legacy)
            journal.migrate_old_trades(s)

    with trace.span("services.init", _note="broker login and DB connect stay lazy"):
        # Nothing touches Groww or the database here: the broker logs in on its first
        # API call and the database connects on the first `svc.Session` use.
        svc = Services(broker or ReadOnlyGroww(load_credentials), db_url, on_init=on_first_connect)
    app.extensions["services"] = svc
    with trace.span("blueprints.register") as sp:
        for bp in BLUEPRINTS:
            app.register_blueprint(bp)
        sp["blueprints"] = len(BLUEPRINTS)
    if trace.enabled():
        _trace_routes(app)
    _install_request_trace(app)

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


def _trace_routes(app: Flask) -> None:
    """Print the URL map once at startup: which endpoint (blueprint.function) serves what."""
    for rule in sorted(app.url_map.iter_rules(), key=lambda r: r.rule):
        methods = ",".join(sorted(m for m in rule.methods if m not in ("HEAD", "OPTIONS")))
        trace.event("route", _m=f"{methods:<6}", _rule=f"{rule.rule:<45}", _to=rule.endpoint)


def _install_request_trace(app: Flask) -> None:
    """One root span per request, plus a span around every template render. Registered
    only when tracing is on, so normal runs add no hooks at all."""
    if not trace.enabled():
        return

    @app.before_request
    def _trace_open():
        if request.path.startswith("/static/"):
            return
        g.trace_span = trace.Span(
            f"{request.method} {request.path}",
            endpoint=request.endpoint,
            args=request.query_string.decode()[:200] or None,
        ).start(tag=trace.next_request_tag())
        g.trace_renders = []

    @app.after_request
    def _trace_status(resp):
        if span := g.get("trace_span"):
            span.note["status"] = resp.status_code
            span.note["bytes"] = resp.calculate_content_length()
        return resp

    @app.teardown_request
    def _trace_close(exc):
        if span := g.pop("trace_span", None):
            span.end(exc)

    def _render_start(sender, template, context, **extra):
        if g.get("trace_span"):
            g.trace_renders.append(trace.Span("render", _t=template.name).start())

    def _render_end(sender, template, context, **extra):
        if g.get("trace_renders"):
            g.trace_renders.pop().end()

    before_render_template.connect(_render_start, app, weak=False)
    template_rendered.connect(_render_end, app, weak=False)


def main() -> None:
    # 1. Settings (config.toml + env vars), 2. credentials (only to teach the log
    # redactor; never logged), 3. logging, 4. trace switch. Logging doesn't exist before
    # step 3, so the trace replays steps 1-3 as events.
    t0 = time.perf_counter()
    settings = load_settings()
    secrets: list[str] = []
    with contextlib.suppress(CredentialsError):
        creds = load_credentials()
        secrets = [creds.api_key, creds.api_secret]
    configure_logging(settings.logging, secrets)
    trace.configure(settings.trace, settings.trace_sql)
    with trace.span("startup", tag="startup"):
        trace.event(
            "config+credentials+logging",
            _ms=f"{(time.perf_counter() - t0) * 1000:.1f} ms",
            data_source=settings.data_source,
            cache=settings.cache_mode,
            credentials="found" if secrets else "missing",
            log_level=settings.logging.level,
            sql_trace=settings.trace_sql,
        )
        log.info(
            "Starting %s on http://127.0.0.1:%d (data source %s, cache %s, log file %s)",
            APP_NAME,
            settings.port,
            settings.data_source,
            settings.cache_mode,
            settings.logging.file or "off",
        )
        with trace.span("create_app"):
            app = create_app()
    if trace.enabled():
        log.info("Trace mode on: every request below is traced stage by stage")
    app.extensions["services"].scanner.start()  # no-op if [scanner] enabled = false
    # Bind to localhost only: this page shows private account data. From here Werkzeug's
    # threaded dev server owns the process: one thread per incoming request.
    app.run(host="127.0.0.1", port=settings.port, debug=False)
