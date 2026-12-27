"""The scanner itself: catch up on news, prepare for the next session, watch volume.

`run_once()` does everything that is due right now and is safe to repeat, so a restart at
any hour simply continues: it fetches all news since the last successful sync, finishes
the last session's volume readings (which also downloads the history the next session is
compared with) and refreshes the universe, market caps and holidays. `start()` runs it in
a loop on a daemon thread while the server is up.
"""

from __future__ import annotations

import logging
import threading
import time as _time
from collections import deque
from collections.abc import Callable
from datetime import date, datetime, time, timedelta

from sqlalchemy.orm import sessionmaker

from .. import trace
from ..broker import BrokerError
from ..config import CredentialsError
from ..db import NewsItem, ScannerVolume
from ..marketdata import BAR, MARKET_CLOSE, MARKET_OPEN, CandleStore, now_ist
from .calendar import TradingCalendar
from .config import Filters, ScannerConfig
from .news import NEWS_SOURCES, is_routine
from .nse import NotPublished, NseClient, NseError
from .rules import FAILING, MAIN, classify, evaluate
from .store import ScannerStore
from .volume import VolumeReading, measure

log = logging.getLogger(__name__)

LOOP_SECONDS = 15
CANDLE_GRACE = timedelta(seconds=15)  # Groww needs a moment after a candle closes
CLOSE_GRACE = timedelta(minutes=2)  # the last candle of the day must be in
DAILY_FILE_FROM = time(17, 0)  # NSE publishes the day's market-cap file after the close
RETRY_REFERENCE = timedelta(minutes=30)
FAILURES_BEFORE_PAUSE = 3
MAX_PAUSE = timedelta(minutes=60)
SKIP_AFTER_FAILURE = timedelta(minutes=15)
SPLIT_SUSPECT_PCT = 25.0
ACTIVITY_KEPT = 50
NOTIFICATION_MESSAGES = {
    "granted": "Notifications are on. Keep this page open to receive them during market hours.",
    "denied": "Notifications are blocked. Allow them for this site in your browser's settings.",
    "default": "Notifications are still off, because the browser's question wasn't answered.",
    "unsupported": "This browser doesn't support notifications.",
}


class Scanner:
    def __init__(
        self,
        cfg: ScannerConfig,
        session_factory: Callable[[], sessionmaker],
        candle_store: Callable[[], CandleStore],
        source: str,
        clock: Callable[[], datetime] = now_ist,
        nse: NseClient | None = None,
        watchlist: Callable[[int], tuple[str, list[str]] | None] = lambda _id: None,
    ) -> None:
        unknown = [n for n in cfg.news_sources if n not in NEWS_SOURCES]
        if unknown:
            raise ValueError(f"config.toml: unknown scanner.news_sources {unknown}")
        self.cfg = cfg
        self.store = ScannerStore(session_factory, source)
        self.clock = clock
        self.nse = nse or NseClient()
        self._candles = candle_store
        self._watchlist = watchlist  # id -> (name, symbols), None if it no longer exists
        self._candle_lock = threading.Lock()  # a lookup and the loop may want the same ticker
        self._news = [NEWS_SOURCES[n](self.nse) for n in cfg.news_sources]
        self._run_lock = threading.Lock()  # one pass at a time
        self._start_lock = threading.Lock()
        self._wake, self._stop = threading.Event(), threading.Event()
        self._thread: threading.Thread | None = None
        self._news_checked: datetime | None = None
        self._reference_checked: datetime | None = None
        self._tried: dict[str, datetime] = {}  # ticker -> candle boundary last looked at
        self._skip_until: dict[str, datetime] = {}  # tickers whose candles just failed
        self._failures = 0
        self._paused_until: datetime | None = None
        self.errors: dict[str, str] = {}  # area -> last problem, cleared on success
        self.activity = "Not started"
        self._events: deque[dict] = deque(maxlen=ACTIVITY_KEPT)  # shown on the page
        self._scan_requested = False
        self._news_added = self._stocks_checked = 0  # in the current pass

    # ------------------------------------------------------------------ background loop
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.cfg.enabled:
            self._start_thread()

    def _start_thread(self) -> None:
        with self._start_lock:
            if self.running:
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="scanner", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def note(self, message: str, level: int = logging.INFO) -> str:
        """Record something for the user: in the app's log and in the page's activity list."""
        log.log(level, "Scanner: %s", message)
        self._events.appendleft(
            {
                "at": self.clock().isoformat(),
                "message": message,
                "problem": level >= logging.WARNING,
            }
        )
        return message

    def notifications_clicked(self, permission: str) -> str:
        """The browser owns notifications, so the page reports what its answer was."""
        message = NOTIFICATION_MESSAGES.get(permission)
        if message is None:
            raise ValueError("Unknown notification permission")
        return self.note(message, logging.INFO if permission == "granted" else logging.WARNING)

    def scan_now(self) -> str:
        """Look for news and new candles at once, forgetting any pause after errors. Returns
        the acknowledgement; the result is noted when that scan finishes."""
        busy = self._run_lock.locked()
        self._scan_requested = True
        self._news_checked = self._reference_checked = self._paused_until = None
        self._failures = 0
        self._skip_until = {}
        self._wake.set()
        self._start_thread()
        what = (self.scope() or {}).get("name", "the Nifty 500")
        if busy:
            return self.note(f"Scan now: a scan of {what} is already running, so it will refresh")
        return self.note(f"Scan now: scanning {what} for news and volume")

    def _note_scan_result(self) -> None:
        problems = list(self.errors.values())
        shortlisted = sum(
            r["list"] == MAIN for r in self.rows(self.calendar().session(self.clock()))
        )
        done = (
            f"{_count(self._news_added, 'new announcement')}, "
            f"{_count(self._stocks_checked, 'stock')} with new candles checked, "
            f"{shortlisted} on the shortlist"
        )
        if problems:
            self.note(f"Scan finished with problems: {done}. {' '.join(problems)}", logging.WARNING)
        else:
            self.note(f"Scan finished: {done}")

    def _loop(self) -> None:
        log.info("Scanner started")
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.run_once()
                self.errors.pop("scanner", None)
            except Exception as exc:  # keep the loop alive; the page shows the problem
                log.exception("Scanner pass failed")
                self.errors["scanner"] = f"Scan stopped early ({type(exc).__name__}), retrying"
                self.note(self.errors["scanner"], logging.WARNING)
                self.activity = "Waiting to retry"
            self._wake.wait(LOOP_SECONDS)

    def run_once(self) -> None:
        with self._run_lock, trace.span("scanner.pass"):
            requested, self._scan_requested = self._scan_requested, False
            self._news_added = self._stocks_checked = 0
            self._sync_reference()
            self._sync_news()
            self._check_volumes()
            self.activity = "Up to date" if self._paused_until is None else "Paused after errors"
            if requested:
                self._note_scan_result()

    # ---------------------------------------------------------------- which stocks to scan
    def scope(self) -> dict | None:
        """The watchlist the scan is limited to, or None for the whole Nifty 500."""
        wid = self.store.get("watchlist")
        found = self._watchlist(wid) if wid is not None else None
        if found is None:
            return None
        name, symbols = found
        nse = [s.removeprefix("NSE_") for s in symbols if s.startswith("NSE_")]
        return {
            "id": wid,
            "name": name,
            "symbols": nse,
            "skipped": [s for s in symbols if not s.startswith("NSE_")],  # no NSE news or caps
        }

    def set_scope(self, watchlist_id: int | None) -> None:
        if watchlist_id is not None and self._watchlist(watchlist_id) is None:
            raise ValueError("That watchlist no longer exists")
        self.store.put("watchlist", watchlist_id)
        log.info("Scanner limited to %s", (self.scope() or {}).get("name", "nothing: Nifty 500"))
        self._wake.set()

    def _universe(self) -> dict[str, str]:
        """{ticker: name} to scan: just the chosen watchlist, else the Nifty 500."""
        names = self.store.get("universe", {})
        scope = self.scope()
        return names if scope is None else {s: names.get(s, s) for s in scope["symbols"]}

    # ------------------------------------------------------- universe, caps and holidays
    def calendar(self) -> TradingCalendar:
        return TradingCalendar(date.fromisoformat(d) for d in self.store.get("holidays", []))

    def _sync_reference(self) -> None:
        now = self.clock()
        if self._reference_checked and now - self._reference_checked < RETRY_REFERENCE:
            return
        self._reference_checked = now
        today = now.date().isoformat()
        problems = []
        if self.store.get("reference_day") != today:
            self.activity = "Loading the stock list and holidays"
            try:
                self.store.put("holidays", [d.isoformat() for d in self.nse.holidays()])
                self.store.put("universe", self.nse.nifty500())
                self.store.put("reference_day", today)
            except NseError as exc:
                problems.append(f"Stock list: {exc}")
        cal = self.calendar()
        session = cal.session(now)
        wanted = {cal.previous(session), session}
        wanted |= {p.day for p in self.store.picks()}  # closes for the saved shortlists
        if now.time() < DAILY_FILE_FROM:
            wanted.discard(now.date())
        loaded = self.store.get("daily_loaded", [])
        for day in sorted(wanted):
            if day.isoformat() in loaded:
                continue
            self.activity = "Loading market caps"
            try:
                rows = self.nse.daily(day)  # every NSE stock: watchlists go beyond the 500
                self.store.save_daily(day, rows)
                loaded = sorted({*loaded, day.isoformat()})[-120:]
                self.store.put("daily_loaded", loaded)
                log.info("Scanner: market caps for %s (%d stocks)", day, len(rows))
            except NotPublished:
                if now.date() > day:
                    problems.append(f"Market caps for {day:%d %b} aren't available from NSE")
            except NseError as exc:
                problems.append(f"Market caps for {day:%d %b}: {exc}")
        self._report("reference", problems)

    # ----------------------------------------------------------------------------- news
    def _news_due(self) -> bool:
        every = timedelta(minutes=self.cfg.news_minutes)
        return self._news_checked is None or self.clock() - self._news_checked >= every

    def _sync_news(self) -> None:
        """Fetch everything since each source's last successful sync, however long ago."""
        if not self._news_due():
            return
        now = self._news_checked = self.clock()
        self.activity = "Reading announcements"
        window_start = self.calendar().news_window(self.calendar().session(now))[0].date()
        problems = []
        for source in self._news:
            key = f"news_synced:{source.name}"
            last = self.store.get(key)
            start = datetime.fromisoformat(last).date() if last else window_start
            start = max(start, now.date() - timedelta(days=self.cfg.catchup_days))
            try:
                added = self.store.add_news(source.name, source.fetch(start, now.date()))
            except NseError as exc:
                problems.append(f"News ({source.name}): {exc}")
                continue
            self.store.put(key, now.isoformat())
            self._news_added += added
            if added:
                log.info("Scanner: %d new items from %s since %s", added, source.name, start)
        self._report("news", problems)
        self._save_picks()

    def _fresh_news(self, after: datetime, until: datetime) -> dict[str, list[NewsItem]]:
        found = self.store.news(after, until, self.cfg.news_sources)
        kept = {
            sym: [n for n in items if not is_routine(n.category, n.headline, self.cfg)]
            for sym, items in found.items()
        }
        return {sym: items for sym, items in kept.items() if items}

    # --------------------------------------------------------------------------- volume
    @staticmethod
    def _boundary(now: datetime, session: date) -> datetime:
        """End of the newest candle that should be available; the close once it's over."""
        close = datetime.combine(session, MARKET_CLOSE)
        if now >= close + CLOSE_GRACE:
            return close
        t = min(now - CANDLE_GRACE, close - BAR)
        return t.replace(minute=t.minute - t.minute % 5, second=0, microsecond=0)

    def _next_due(self, now: datetime, session: date, order: dict[str, float]) -> str | None:
        """The most urgent ticker whose reading is older than its interval, if any."""
        edge = self._boundary(now, session)
        final = edge.time() == MARKET_CLOSE
        for sym, minutes in order.items():
            if now < self._skip_until.get(sym, now):
                continue
            tried = self._tried.get(sym)
            if tried is None or (
                tried < edge if final else edge - tried >= timedelta(minutes=minutes)
            ):
                return sym
        return None

    def _order(self, session: date) -> dict[str, float]:
        """{ticker: minutes between checks}: stocks with news, then large caps, then the rest."""
        universe, everything = self._universe(), self.scope() is not None
        news = self._fresh_news(*self.calendar().news_window(session))
        caps = self._reference_rows(session)
        minimum = self.filters.min_market_cap_cr
        tiers: tuple[dict, dict, dict] = ({}, {}, {})
        for sym in universe:
            if sym in news or everything:  # a watchlist is small: check all of it often
                tiers[0][sym] = self.cfg.volume_minutes_news
            elif sym in caps and caps[sym].market_cap > minimum:
                tiers[1][sym] = self.cfg.volume_minutes_large
            else:
                tiers[2][sym] = self.cfg.volume_minutes_rest
        return tiers[0] | tiers[1] | tiers[2]

    def _check_volumes(self) -> None:
        now = self.clock()
        if self._paused_until and now < self._paused_until:
            return
        session = self.calendar().session(now)
        if self._boundary(now, session) <= datetime.combine(session, MARKET_OPEN):
            return  # the session's first candle hasn't closed yet
        self._load_progress(session)
        order = self._order(session)
        while not self._stop.is_set():
            now = self.clock()
            if self.calendar().session(now) != session:
                return  # a new session started mid-pass; the next pass picks it up
            if self._news_due():
                self._sync_news()
                order = self._order(session)
            elif self._wake.is_set():  # the user changed something: look at the new list
                self._wake.clear()
                order = self._order(session)
            sym = self._next_due(now, session, order)
            if sym is None:
                return
            left = sum(1 for s in order if s not in self._tried)
            self.activity = "Checking volume" + (f" ({left} stocks to go)" if left else "")
            edge = self._boundary(now, session)
            started = _time.monotonic()
            try:
                requests = self._check(sym, session, edge)
            except (BrokerError, CredentialsError) as exc:
                if self._note_failure(sym, str(exc)):
                    return
                continue
            self._tried[sym] = edge
            self._stocks_checked += 1
            self._failures, self._paused_until = 0, None
            self.errors.pop("candles", None)
            # Leave the rest of the Groww candle budget to the strategy pages.
            spare = requests * 60 / self.cfg.requests_per_minute - (_time.monotonic() - started)
            if spare > 0:
                self._stop.wait(spare)

    def _load_progress(self, session: date) -> None:
        """Start from the readings already saved, so a restart doesn't repeat them."""
        if self._tried and max(self._tried.values()).date() != session:
            self._tried.clear()
        for sym, row in self.store.volumes(session).items():
            done = datetime.combine(session, MARKET_CLOSE) if row.final else row.as_of
            self._tried.setdefault(sym, min(done, datetime.combine(session, MARKET_CLOSE)))
            if not row.final and self._tried[sym].time() == MARKET_CLOSE:
                self._tried[sym] -= BAR  # full-day candles, but not yet read after the close

    def _check(self, sym: str, session: date, edge: datetime) -> int:
        """Read one ticker's candles and save its volume reading. Returns API requests made."""
        r, requests = self._read(sym, session)
        if r is not None:
            values = {k: v for k, v in vars(r).items() if k != "history"}
            self.store.save_volume(
                ScannerVolume(
                    day=session,
                    source=self.store.source,
                    symbol=sym,
                    final=edge.time() == MARKET_CLOSE,
                    **values,
                )
            )
            if r.ratio is not None and r.ratio >= self.filters.volume_multiple:
                self._save_picks()
        return requests

    def _read(self, sym: str, session: date) -> tuple[VolumeReading | None, int]:
        """(volume reading, API requests made)"""
        start = self.calendar().previous(session, self.cfg.lookback_sessions)
        with self._candle_lock, trace.span("scanner.volume", _sym=sym):
            candles = self._candles()
            bars = candles.frame(f"NSE_{sym}", start, session)
        reading = measure(bars, session, self.cfg.lookback_sessions, self.cfg.min_sessions)
        return reading, candles.stats.requests

    def _note_failure(self, sym: str, message: str) -> bool:
        """True = stop checking for a while. One bad ticker is skipped; several in a row
        mean Groww itself is unavailable (e.g. the key isn't approved today). Waits grow
        to an hour because each try may use up one of the day's limited logins."""
        self._failures += 1
        self._skip_until[sym] = self.clock() + SKIP_AFTER_FAILURE
        log.warning("Scanner: no candles for %s: %s", sym, message)
        if self._failures < FAILURES_BEFORE_PAUSE:
            return False
        minutes = 5 * 2 ** min(self._failures - FAILURES_BEFORE_PAUSE, 4)
        wait = min(timedelta(minutes=minutes), MAX_PAUSE)
        self._paused_until = self.clock() + wait
        self._skip_until.pop(sym, None)
        self.errors["candles"] = (
            f"Groww candles aren't available, trying again at {self._paused_until:%H:%M}. {message}"
        )
        return True

    # -------------------------------------------------------------------------- filters
    @property
    def filters(self) -> Filters:
        return self.cfg.filters.with_changes(self.store.get("filters", {}))

    def set_filters(self, raw: dict) -> Filters:
        new = self.filters.with_changes(raw)
        self.store.put("filters", new.as_dict())
        log.info("Scanner filters set to %s", new.as_dict())
        self._save_picks()
        return new

    # -------------------------------------------------------------------------- results
    def _reference_rows(self, session: date) -> dict:
        """Closes and market caps from the day before the session (or the newest before)."""
        day = self.store.latest_daily(self.calendar().previous(session))
        return self.store.daily(day) if day else {}

    def rows(
        self,
        session: date,
        universe: dict[str, str] | None = None,
        volumes: dict[str, VolumeReading] | None = None,
    ) -> list[dict]:
        """One row per stock that has fresh news or a volume reading."""
        cal, f = self.calendar(), self.filters
        universe = self._universe() if universe is None else universe
        previous = cal.previous(session)
        reference, official = self._reference_rows(session), self.store.daily(session)
        exact = self.store.latest_daily(previous) == previous
        news = self._fresh_news(*cal.news_window(session))
        volumes = self.store.volumes(session) if volumes is None else volumes
        out = []
        for sym, name in universe.items():
            items, v, ref = news.get(sym, []), volumes.get(sym), reference.get(sym)
            if not items and v is None:
                continue
            close = official.get(sym)
            price = close.close if close else v.price if v else None
            # The official close; the last candle misses the closing auction.
            base = ref.close if ref and exact else v.previous_close if v else None
            change = (price / base - 1) * 100 if price and base else None
            cap = ref.market_cap if ref else None
            rules = evaluate(bool(items), v.ratio if v else None, cap, change, f)
            out.append(
                {
                    "symbol": sym,
                    "name": name,
                    "list": classify(rules),
                    "rules": rules,
                    "price": price,
                    "change_pct": None if change is None else round(change, 2),
                    "split_suspect": change is not None and abs(change) > SPLIT_SUSPECT_PCT,
                    "market_cap": None if cap is None else round(cap),
                    "volume": v.volume if v else None,
                    "average_volume": v.average if v else None,
                    "ratio": None if v is None or v.ratio is None else round(v.ratio, 2),
                    "as_of": v.as_of.isoformat() if v else None,
                    "news": [_news_json(n) for n in items],
                }
            )
        return sorted(out, key=lambda r: -(r["ratio"] or 0))

    def _save_picks(self) -> None:
        session = self.calendar().session(self.clock())
        picks = [
            {
                "symbol": r["symbol"],
                "picked_at": datetime.fromisoformat(r["as_of"]),
                "price": r["price"],
                "change_pct": r["change_pct"],
                "ratio": r["ratio"],
                "market_cap": r["market_cap"],
                "headline": r["news"][0]["headline"],
                "url": r["news"][0]["url"],
            }
            for r in self.rows(session)
            if r["list"] == MAIN
        ]
        if picks and (added := self.store.add_picks(session, picks)):
            self.note(f"Shortlisted {', '.join(added)}")

    def snapshot(self) -> dict:
        """Everything the page shows."""
        now, cal = self.clock(), self.calendar()
        session = cal.session(now)
        rows = self.rows(session)
        close = datetime.combine(session, MARKET_CLOSE)
        by_symbol = {r["symbol"]: r for r in rows}
        universe = self._universe()
        # After the close: news that will count for the next session.
        upcoming = []
        if now > close:
            for sym, items in self._fresh_news(close, now).items():
                if sym in universe:
                    row = by_symbol.get(sym, {})
                    upcoming.append(
                        {
                            "symbol": sym,
                            "name": universe[sym],
                            **{k: row.get(k) for k in ("price", "change_pct", "ratio")},
                            "market_cap": self._cap(sym, session, row),
                            "news": [_news_json(n) for n in items],
                        }
                    )
            upcoming.sort(key=lambda r: r["news"][0]["published_at"], reverse=True)
        synced = [self.store.get(f"news_synced:{s.name}") for s in self._news]
        volumes = {k: v for k, v in self.store.volumes(session).items() if k in universe}
        return {
            "now": now.isoformat(),
            "session": session.isoformat(),
            "next_session": cal.next(session).isoformat(),
            "market_open": cal.is_open(now),
            "filters": self.filters.as_dict(),
            "watchlist": self.scope(),
            "main": [r for r in rows if r["list"] == MAIN],
            # Every stock at unusual volume, with or without news, whatever else it misses.
            "unusual": [r for r in rows if r["rules"]["volume"]],
            "failing": [r for r in rows if r["list"] == FAILING],
            "upcoming": upcoming,
            "status": {
                "running": self.running,
                "activity": self.activity,
                "errors": list(self.errors.values()),
                "events": list(self._events),
                "news_synced": min(synced) if synced and all(synced) else None,
                "stocks": len(universe),
                "volume_checked": len(volumes),
                "volume_final": sum(v.final for v in volumes.values()),
            },
        }

    def _cap(self, sym: str, session: date, row: dict) -> float | None:
        if row.get("market_cap") is not None:
            return row["market_cap"]
        ref = self._reference_rows(session).get(sym)
        return round(ref.market_cap) if ref else None

    def lookup(self, ticker: str) -> dict:
        """One NSE stock's volume against its usual level, read on demand. Works for any NSE
        ticker, whatever is being scanned, and saves nothing but the candles it downloads."""
        session = self.calendar().session(self.clock())
        reading, _ = self._read(ticker, session)
        names = self.store.get("universe", {})
        universe = {ticker: names.get(ticker, ticker)}
        found = self.rows(session, universe, {ticker: reading} if reading else {})
        return {
            "symbol": ticker,
            "name": universe[ticker],
            "session": session.isoformat(),
            "row": found[0] if reading else None,
            "multiple": self.filters.volume_multiple,
            "sessions": reading.sessions if reading else 0,
            "min_sessions": self.cfg.min_sessions,
            "history": [
                {"day": d.isoformat(), "volume": v}
                for d, v in sorted(reading.history.items(), reverse=True)
            ]
            if reading
            else [],
        }

    def history(self) -> dict:
        """Saved shortlists with the day's official close and the latest one since."""
        latest_day = self.store.latest_daily(self.clock().date())
        latest = self.store.daily(latest_day) if latest_day else {}
        closes: dict[date, dict] = {}
        out = []
        for p in self.store.picks():
            if p.day not in closes:
                closes[p.day] = self.store.daily(p.day)
            day_close, last = closes[p.day].get(p.symbol), latest.get(p.symbol)
            later = last if last and latest_day > p.day else None
            out.append(
                {
                    "day": p.day.isoformat(),
                    "symbol": p.symbol,
                    "picked_at": p.picked_at.isoformat(),
                    "price": p.price,
                    "change_pct": p.change_pct,
                    "ratio": p.ratio,
                    "market_cap": p.market_cap,
                    "headline": p.headline,
                    "url": p.url,
                    "day_close": day_close.close if day_close else None,
                    "to_close_pct": _pct(day_close, p.price),
                    "latest_close": later.close if later else None,
                    "to_latest_pct": _pct(later, p.price),
                }
            )
        return {"latest_day": latest_day.isoformat() if latest_day else None, "picks": out}

    def _report(self, area: str, problems: list[str]) -> None:
        if problems:
            self.errors[area] = "; ".join(problems)
            log.warning("Scanner: %s", self.errors[area])
        else:
            self.errors.pop(area, None)


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _pct(row, price: float) -> float | None:
    return round((row.close / price - 1) * 100, 2) if row and price else None


def _news_json(n: NewsItem) -> dict:
    return {
        "id": n.id,
        "published_at": n.published_at.isoformat(),
        "category": n.category,
        "headline": n.headline,
        "url": n.url,
        "source": n.source,
    }
