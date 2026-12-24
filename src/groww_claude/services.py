"""Shared app services: broker, database sessions and candle stores (created lazily)."""

from __future__ import annotations

import logging
import threading

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from . import trace
from .broker import ReadOnlyGroww
from .config import load_settings
from .db import Watchlist, describe, init_db, make_engine
from .jobs import JobRunner
from .live import chart_data, scan  # noqa: F401 - re-exported for callers/tests
from .marketdata import SOURCES, CandleStore, now_ist
from .scanner import Scanner, ScannerConfig
from .signals import label_signals  # noqa: F401 - re-exported

log = logging.getLogger(__name__)


class DatabaseUnavailable(RuntimeError):
    pass


class Services:
    """Everything a request needs: the read-only broker, database sessions, settings,
    and candle stores for each registered data source. Stored on the Flask app as
    `app.extensions["services"]`."""

    def __init__(self, broker: ReadOnlyGroww, db_url: str | None = None, on_init=None) -> None:
        self.broker = broker
        self.db_urls = [db_url] if db_url else load_settings().database_urls()
        self.db_label: str | None = None
        self._session: sessionmaker | None = None
        self._lock = threading.Lock()
        self._scanner_lock = threading.Lock()
        self._on_init = on_init
        self.clock = now_ist
        self.jobs = JobRunner()  # background work, e.g. journal uploads
        self._scanner: Scanner | None = None

    @property
    def Session(self) -> sessionmaker:  # noqa: N802 - reads like a class
        with self._lock:
            if self._session is None:
                self._session = self._connect()
                if self._on_init:
                    with self._session.begin() as s:
                        self._on_init(s)
            return self._session

    def _connect(self) -> sessionmaker:
        errors = []
        for url in self.db_urls:
            try:
                with trace.span("db.connect", _db=describe(url), _note="create tables if missing"):
                    session = init_db(make_engine(url))
            except OperationalError as exc:
                errors.append(f"{describe(url)}: " + str(exc.orig).strip().splitlines()[0])
                continue
            self.db_label = describe(url)
            if len(errors):
                log.warning("Postgres unavailable (%s), using %s", "; ".join(errors), self.db_label)
            log.info("Database: %s", self.db_label)
            return session
        log.error("No database reachable: %s", "; ".join(errors))
        raise DatabaseUnavailable(
            "Can't reach the database. Start Postgres (`brew services start postgresql@17`, "
            'then `createdb groww`), or set `backend = "sqlite"` in config.toml to use '
            "a local SQLite file. Details: " + "; ".join(errors)
        )

    @property
    def scanner(self) -> Scanner:
        """The news + volume scanner. Its background loop only runs once started."""
        with self._scanner_lock:
            if self._scanner is None:
                cfg = load_settings()
                self._scanner = Scanner(
                    ScannerConfig.from_dict(cfg.scanner),
                    lambda: self.Session,
                    lambda: self.store(cfg.data_source),
                    source=cfg.data_source,
                    clock=lambda: self.clock(),
                    watchlist=self._watchlist_symbols,
                )
            return self._scanner

    def _watchlist_symbols(self, wid: int) -> tuple[str, list[str]] | None:
        with self.Session() as s:
            w = s.get(Watchlist, wid)
            return (w.name, w.symbols) if w else None

    @property
    def settings(self):
        return load_settings()

    def store(self, source: str) -> CandleStore:
        """A candle cache for one registered data source (see marketdata.SOURCES)."""
        spec = SOURCES.get(source)
        if spec is None:
            raise ValueError(f"Unknown data source {source!r}")
        cfg = load_settings()
        src = spec.factory(self.broker)
        max_days = cfg.max_days_per_request if spec.uses_api else None
        trace.event("services.store", source=source, cache=cfg.cache_mode, max_days=max_days)
        return CandleStore(
            self.Session, src, clock=self.clock, mode=cfg.cache_mode, max_days_per_request=max_days
        )
