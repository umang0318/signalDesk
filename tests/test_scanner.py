import io
import zipfile
from datetime import date, datetime, timedelta

import pandas as pd
import pytest
from test_app import make_broker

from groww_claude import watchlist as wl
from groww_claude.app import create_app
from groww_claude.broker import BrokerError
from groww_claude.marketdata import Bar, CandleStore, trading_days
from groww_claude.scanner import Filters, Scanner, ScannerConfig
from groww_claude.scanner.calendar import TradingCalendar
from groww_claude.scanner.news import NseAnnouncements, is_routine
from groww_claude.scanner.nse import NseClient, NseError
from groww_claude.scanner.rules import FAILING, MAIN, QUIET, VOLUME_ONLY, classify, evaluate
from groww_claude.scanner.volume import measure

WED, TUE = date(2026, 12, 23), date(2026, 12, 22)
CHRISTMAS = date(2026, 12, 25)
CFG = ScannerConfig(requests_per_minute=1e9)


def filing(seq, symbol, stamp, desc="Press Release", text="Won a large order"):
    return {
        "seq_id": str(seq),
        "symbol": symbol,
        "an_dt": stamp,
        "exchdisstime": stamp,
        "desc": desc,
        "attchmntText": text,
        "attchmntFile": f"https://example.test/{seq}.pdf",
    }


class FakeNse:
    """BIG and SMALL differ in market cap; closes match FakeCandles."""

    def __init__(self):
        self.items, self.asked, self.down = [], [], False

    def nifty500(self):
        return {"BIG": "Big Ltd", "SMALL": "Small Ltd", "CALM": "Calm Ltd"}

    def holidays(self):
        return [CHRISTMAS]

    def daily(self, day):
        px = 102.0 if day == WED else 100.0
        return {"BIG": (px, 90_000.0), "SMALL": (px, 5_000.0), "CALM": (100.0, 80_000.0)} | {
            "OUTSIDE": (px, 40_000.0)
        }

    def announcements(self, start, end):
        if self.down:
            raise NseError("NSE answered HTTP 503")
        self.asked.append((start, end))
        days = [datetime.strptime(i["an_dt"], "%d-%b-%Y %H:%M:%S").date() for i in self.items]
        return [i for i, d in zip(self.items, days, strict=True) if start <= d <= end]


class FakeCandles:
    """Flat 1,000-share bars at 100; on the last session BIG and SMALL trade 3x at 102."""

    name, max_days_per_request = "fake", 30

    def __init__(self, busy=WED):
        self.busy, self.calls, self.down = busy, [], False

    def fetch(self, symbol, start, end):
        self.calls.append(symbol)
        if self.down:
            raise BrokerError("Access forbidden")
        out = []
        for day in trading_days(start.date(), end.date()):
            hot = day == self.busy and symbol != "NSE_CALM"
            ts = datetime(day.year, day.month, day.day, 9, 15)
            for _ in range(75):
                if start <= ts <= end and day != CHRISTMAS:
                    px = 102.0 if hot else 100.0
                    out.append(Bar(ts, px, px, px, px, 3000.0 if hot else 1000.0))
                ts += timedelta(minutes=5)
        return out


class Bench:
    def __init__(self, tmp_path, cfg=CFG):
        self.app = create_app(make_broker(), f"sqlite:///{tmp_path / 's.db'}", tmp_path / "none")
        self.svc = self.app.extensions["services"]
        self.now, self.cfg = datetime(2026, 12, 23, 11, 2), cfg
        self.nse, self.candles = FakeNse(), FakeCandles()
        self.restart()

    def restart(self):
        """A new process: same database, nothing in memory."""
        self.scanner = Scanner(
            self.cfg,
            lambda: self.svc.Session,
            lambda: CandleStore(self.svc.Session, self.candles, clock=lambda: self.now),
            source="fake",
            clock=lambda: self.now,
            nse=self.nse,
            watchlist=self.svc._watchlist_symbols,
        )
        self.svc._scanner = self.scanner

    def add_watchlist(self, name, symbols):
        with self.svc.Session.begin() as s:
            return wl.create(s, name, symbols).id

    def names(self, key):
        return [r["symbol"] for r in self.scanner.snapshot()[key]]


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path)


# ------------------------------------------------------------------------ pure rules
def test_calendar_skips_weekends_and_holidays():
    cal = TradingCalendar([CHRISTMAS])
    assert cal.previous(date(2026, 12, 28)) == date(2026, 12, 24)
    assert cal.next(date(2026, 12, 24)) == date(2026, 12, 28)
    assert cal.session(datetime(2026, 12, 23, 9, 14)) == TUE
    assert cal.session(datetime(2026, 12, 23, 9, 15)) == WED
    assert cal.news_window(date(2026, 12, 28))[0] == datetime(2026, 12, 24, 15, 30)


def test_volume_compares_with_same_time_of_day():
    days = [date(2026, 12, d) for d in (14, 15, 16)]
    rows = []
    for d in days:  # quiet mornings, very busy last bar
        rows += [(f"{d} 09:15", 100), (f"{d} 09:20", 100), (f"{d} 15:25", 9000)]
        rows += [(f"{d} 09:00", 7777), (f"{d} 15:35", 7777)]  # outside market hours
    rows += [("2026-12-17 09:15", 300), ("2026-12-17 09:20", 300)]
    bars = pd.DataFrame(
        {"close": 10.0, "volume": [v for _, v in rows]}, index=pd.to_datetime([t for t, _ in rows])
    ).sort_index()
    r = measure(bars, date(2026, 12, 17), lookback=20, min_sessions=3)
    assert (r.average, r.ratio, r.sessions) == (200, 3, 3)
    assert r.as_of == datetime(2026, 12, 17, 9, 25)
    assert measure(bars, date(2026, 12, 17), min_sessions=4).ratio is None
    assert measure(bars, date(2026, 12, 18)) is None


def test_rules_and_lists():
    f = Filters()
    kind = lambda *a: classify(evaluate(*a, f))  # noqa: E731
    assert kind(True, 2.0, 30_001, 0.1) == MAIN
    assert kind(False, 2.0, 30_001, 0.1) == VOLUME_ONLY
    assert kind(True, 1.99, 30_001, 0.1) == FAILING
    assert kind(True, 2.0, 30_000, 0.1) == FAILING  # must be above, not equal
    assert kind(True, 2.0, 30_001, 0.0) == FAILING
    assert kind(True, None, None, None) == FAILING
    assert kind(False, 1.0, 90_000, 1.0) == QUIET
    assert classify(evaluate(True, 3, 40_000, -5, Filters(only_up=False))) == MAIN


@pytest.mark.parametrize(
    "category, text, routine",
    [
        ("Trading Window-XBRL", "", True),
        ("General Updates", "Copy of newspaper publication of results", True),
        ("General Updates", "Strategic manufacturing arrangement", False),
        ("Acquisition", "Acquires a company", False),
        ("Outcome of Board Meeting", "Results approved", False),
    ],
)
def test_routine_filings(category, text, routine):
    assert is_routine(category, text, CFG) is routine


def test_filters_reject_bad_numbers():
    for bad in ("abc", "-1", "nan", "inf"):
        with pytest.raises(ValueError):
            Filters().with_changes({"min_market_cap_cr": bad})
    assert Filters().with_changes({"only_up": "false"}).only_up is False


def test_config_is_validated():
    assert ScannerConfig.from_dict({"news_minutes": 10}).news_minutes == 10
    with pytest.raises(ValueError):
        ScannerConfig.from_dict({"requests_per_minute": 0})


# ------------------------------------------------------------------------- NSE files
class FakeHttp:
    def __init__(self, status=200, content=b""):
        self.headers, self.status, self.content = {}, status, content

    def get(self, url, params=None, timeout=None):
        r = type("R", (), {})()
        r.status_code, r.content, r.text = self.status, self.content, self.content.decode("latin1")
        return r


def test_market_cap_file_is_read_in_crore():
    text = (
        "Trade Date,Symbol,Series,Close Price/Paid up value(Rs.),Market Cap(Rs.)    \n"
        "23 DEC 2026,BIG,EQ,   101.50,  500000000000.00 \n"
        "23 DEC 2026,BOND,GS,  1.0,  1.0\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mcap23122026.csv", text)
    assert NseClient(FakeHttp(content=buf.getvalue())).daily(WED) == {"BIG": (101.5, 50_000.0)}


def test_nse_failures_are_reported_not_misread():
    with pytest.raises(NseError):
        NseClient(FakeHttp(status=403)).holidays()
    with pytest.raises(NseError):
        NseClient(FakeHttp(content=b"<html>")).announcements(TUE, WED)
    with pytest.raises(NseError):  # the format changed: never treat it as "no news"
        source = NseAnnouncements(NseClient(FakeHttp(content=b'[{"other": 1}]')))
        source.fetch(WED, WED)


# --------------------------------------------------------------------------- scanning
def test_shortlist_volume_only_and_failing(bench):
    bench.nse.items = [
        filing(1, "SMALL", "22-Dec-2026 20:00:00"),
        filing(2, "CALM", "23-Dec-2026 09:30:00"),
        filing(3, "BIG", "22-Dec-2026 15:29:00"),  # before the previous close: not fresh
        filing(4, "BIG", "23-Dec-2026 10:00:00", desc="Trading Window"),
    ]
    bench.scanner.run_once()
    assert bench.names("main") == []
    # Unusual volume is listed with or without news, and even if a filter fails.
    assert sorted(bench.names("unusual")) == ["BIG", "SMALL"]
    failing = {r["symbol"]: r["rules"] for r in bench.scanner.snapshot()["failing"]}
    assert failing["SMALL"] == {"news": True, "volume": True, "market_cap": False, "up": True}
    assert failing["CALM"]["volume"] is False

    bench.nse.items.append(filing(5, "BIG", "23-Dec-2026 11:04:00"))
    bench.now += timedelta(minutes=5)
    bench.scanner.run_once()
    row = bench.scanner.snapshot()["main"][0]
    assert (row["symbol"], row["ratio"], row["change_pct"]) == ("BIG", 3.0, 2.0)
    assert row["volume"] == 3 * row["average_volume"]
    assert sorted(bench.names("unusual")) == ["BIG", "SMALL"]
    assert [p["symbol"] for p in bench.scanner.history()["picks"]] == ["BIG"]


def test_filters_apply_at_once_and_survive_a_restart(bench):
    bench.nse.items = [filing(1, "SMALL", "22-Dec-2026 20:00:00")]
    bench.scanner.run_once()
    client = bench.app.test_client()
    r = client.put("/api/scanner/filters", json={"min_market_cap_cr": 1000})
    assert [x["symbol"] for x in r.get_json()["data"]["main"]] == ["SMALL"]
    assert client.put("/api/scanner/filters", json={"volume_multiple": "x"}).status_code == 400
    bench.restart()
    assert bench.scanner.filters.min_market_cap_cr == 1000


def test_checks_follow_their_intervals(bench):
    bench.nse.items = [filing(1, "BIG", "23-Dec-2026 09:30:00")]
    bench.scanner.run_once()
    bench.candles.calls.clear()
    bench.scanner.run_once()
    assert bench.candles.calls == []  # nothing new has closed
    bench.now += timedelta(minutes=5)
    bench.scanner.run_once()
    assert bench.candles.calls == ["NSE_BIG"]  # news every 5 minutes, large caps every 15
    bench.now += timedelta(minutes=10)
    bench.scanner.run_once()
    assert sorted(bench.candles.calls) == ["NSE_BIG", "NSE_BIG", "NSE_CALM"]


def test_restart_catches_up_on_news_and_prepares_next_session(bench):
    bench.scanner.run_once()  # Wednesday 11:02, then the app is switched off
    bench.nse.items = [
        filing(1, "BIG", "23-Dec-2026 13:00:00"),
        filing(2, "CALM", "23-Dec-2026 21:00:00"),
        filing(3, "SMALL", "24-Dec-2026 07:00:00"),
    ]
    bench.nse.asked.clear()
    bench.candles.calls.clear()
    bench.now = datetime(2026, 12, 24, 8, 30)
    bench.restart()
    bench.scanner.run_once()
    assert bench.nse.asked == [(WED, date(2026, 12, 24))]
    snap = bench.scanner.snapshot()
    assert snap["session"] == WED.isoformat() and not snap["market_open"]
    assert [r["symbol"] for r in snap["main"]] == ["BIG"]  # Wednesday's list is completed
    assert [r["symbol"] for r in snap["upcoming"]] == ["SMALL", "CALM"]
    assert snap["status"]["volume_final"] == 3
    # The history Thursday is compared with is stored: only Thursday's bars are fetched.
    bench.now = datetime(2026, 12, 24, 9, 21)
    bench.candles.calls.clear()
    bench.restart()
    bench.scanner.run_once()
    assert sorted(bench.candles.calls) == ["NSE_BIG", "NSE_CALM", "NSE_SMALL"]
    assert bench.scanner.snapshot()["session"] == "2026-12-24"


def test_after_close_reading_is_done_once(bench):
    bench.now = datetime(2026, 12, 23, 18, 0)
    bench.scanner.run_once()
    assert bench.scanner.snapshot()["status"]["volume_final"] == 3
    bench.candles.calls.clear()
    bench.restart()
    bench.scanner.run_once()
    assert bench.candles.calls == []


def test_failed_news_sync_is_retried_from_where_it_stopped(bench):
    bench.scanner.run_once()
    bench.nse.down = True
    bench.now = datetime(2026, 12, 24, 10, 0)
    bench.scanner.run_once()
    assert "HTTP 503" in " ".join(bench.scanner.snapshot()["status"]["errors"])
    bench.nse.down = False
    bench.now += timedelta(minutes=5)
    bench.nse.asked.clear()
    bench.scanner.run_once()
    assert bench.nse.asked[0][0] == WED
    assert bench.scanner.snapshot()["status"]["errors"] == []


def test_groww_outage_pauses_instead_of_hammering(bench):
    bench.candles.down = True
    bench.scanner.run_once()
    assert len(bench.candles.calls) == 3
    bench.scanner.run_once()
    assert len(bench.candles.calls) == 3  # paused
    bench.now += timedelta(minutes=5)
    bench.scanner.run_once()
    assert len(bench.candles.calls) == 4  # one probe, then a longer pause
    bench.candles.down = False
    bench.now += timedelta(minutes=16)
    bench.scanner.run_once()
    snap = bench.scanner.snapshot()
    assert snap["status"]["volume_checked"] == 3 and snap["status"]["errors"] == []


def test_history_tracks_later_closes(bench):
    bench.nse.items = [filing(1, "BIG", "23-Dec-2026 09:30:00")]
    bench.scanner.run_once()
    bench.scanner.store.save_daily(WED, {"BIG": (104.04, 1.0)})
    bench.scanner.store.save_daily(date(2026, 12, 24), {"BIG": (107.1, 1.0)})
    bench.now = datetime(2026, 12, 24, 18, 0)
    p = bench.scanner.history()["picks"][0]
    assert (p["price"], p["to_close_pct"], p["to_latest_pct"]) == (102.0, 2.0, 5.0)


def test_scan_now_is_acknowledged_and_logged(bench, caplog, monkeypatch):
    caplog.set_level("INFO")
    monkeypatch.setattr(bench.scanner, "_start_thread", lambda: None)
    client = bench.app.test_client()
    bench.nse.items = [filing(1, "BIG", "23-Dec-2026 09:30:00")]
    r = client.post("/api/scanner/scan")
    assert r.status_code == 202 and "scanning the Nifty 500" in r.get_json()["data"]["message"]
    bench.scanner.run_once()
    done = (
        "Scan finished: 1 new announcement, 3 stocks with new candles checked, 1 on the shortlist"
    )
    messages = [e["message"] for e in bench.scanner.snapshot()["status"]["events"]]
    assert messages[0] == done and done in caplog.text and "Shortlisted BIG" in messages
    bench.scanner.run_once()  # automatic scans don't add a result line
    assert len(bench.scanner.snapshot()["status"]["events"]) == len(messages)

    bench.candles.down = True
    bench.now += timedelta(minutes=30)
    client.post("/api/scanner/scan")
    bench.scanner.run_once()
    event = bench.scanner.snapshot()["status"]["events"][0]
    assert event["problem"] and "Access forbidden" in event["message"]


def test_notification_clicks_are_acknowledged_and_logged(bench, caplog):
    caplog.set_level("INFO")
    post = lambda p: bench.app.test_client().post(  # noqa: E731
        "/api/scanner/notifications", json={"permission": p}
    )
    assert "Notifications are on" in post("granted").get_json()["data"]["message"]
    assert "blocked" in post("denied").get_json()["data"]["message"]
    assert post("<b>").status_code == 400
    assert "Notifications are on" in caplog.text and "blocked" in caplog.text
    events = bench.scanner.snapshot()["status"]["events"]
    assert [e["problem"] for e in events] == [True, False]


def test_scan_only_a_watchlist(bench):
    wid = bench.add_watchlist("Mine", ["NSE_OUTSIDE", "NSE_CALM", "BSE_ODD"])
    bench.nse.items = [
        filing(1, "OUTSIDE", "23-Dec-2026 09:30:00"),  # not in the Nifty 500
        filing(2, "BIG", "23-Dec-2026 09:30:00"),
    ]
    client = bench.app.test_client()
    assert client.put("/api/scanner/watchlist", json={"watchlist": 999}).status_code == 400
    assert client.put("/api/scanner/watchlist", json={"watchlist": wid}).status_code == 200
    bench.scanner.run_once()
    assert set(bench.candles.calls) == {"NSE_OUTSIDE", "NSE_CALM"}
    snap = bench.scanner.snapshot()
    assert [r["symbol"] for r in snap["main"]] == ["OUTSIDE"]
    assert snap["watchlist"]["skipped"] == ["BSE_ODD"]
    assert (snap["status"]["stocks"], snap["status"]["volume_checked"]) == (2, 2)

    bench.restart()  # the choice is remembered
    assert bench.scanner.scope()["name"] == "Mine"
    client.put("/api/scanner/watchlist", json={"watchlist": None})
    bench.scanner.run_once()
    assert bench.names("main") == ["BIG"]


def test_deleted_watchlist_falls_back_to_the_nifty_500(bench):
    wid = bench.add_watchlist("Gone", ["NSE_CALM"])
    bench.scanner.set_scope(wid)
    bench.app.test_client().delete(f"/api/watchlists/{wid}")
    bench.scanner.run_once()
    assert bench.scanner.scope() is None
    assert bench.scanner.snapshot()["status"]["volume_checked"] == 3


def test_lookup_is_independent_of_the_scan(bench):
    get = lambda s: bench.app.test_client().get("/api/scanner/lookup", query_string={"symbol": s})  # noqa: E731
    d = get("outside").get_json()["data"]
    assert (d["row"]["ratio"], d["row"]["as_of"][11:16]) == (3.0, "11:00")
    assert len(d["history"]) == 20 and d["history"][0] == {"day": "2026-12-22", "volume": 21000.0}
    assert bench.scanner.snapshot()["status"]["volume_checked"] == 0  # nothing saved
    assert get("BSE_TCS").status_code == 400
    assert get("").status_code == 400
    bench.candles.down = True
    assert "Access forbidden" in get("BIG").get_json()["error"]
    bench.candles.down = False
    bench.now = datetime(2026, 12, 23, 9, 16)
    assert get("CALM").get_json()["data"]["row"] is None


def test_page_and_api(bench):
    client = bench.app.test_client()
    assert b"News + volume scanner" in client.get("/scanner").data
    assert client.get("/api/scanner").get_json()["data"]["main"] == []
    assert client.get("/api/scanner/history").get_json()["data"]["picks"] == []
    assert not bench.scanner.running  # creating the app never starts the loop by itself
