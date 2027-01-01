import csv
import io
import json
import re
import subprocess
import sys
import zipfile
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import func, select

from groww_claude.broker import BrokerError, LoginError
from groww_claude.config import CredentialsError
from groww_claude.db import Candle, FetchLog, PreopenSnapshot, init_db, make_engine
from groww_claude.intraday_scan import actions, cli, saved
from groww_claude.intraday_scan.base import (
    Scan,
    ScanContext,
    StaleData,
    circuit_flag,
    load_scans,
    rank,
)
from groww_claude.intraday_scan.config import ScanConfig
from groww_claude.intraday_scan.daily import DailyStore
from groww_claude.intraday_scan.filters import FAIL, MISSING, PASS, judge
from groww_claude.intraday_scan.gap import GapScan
from groww_claude.intraday_scan.indicators import atr, average_volume, true_range
from groww_claude.intraday_scan.nse_files import (
    DayBar,
    IndexQuote,
    Member,
    NseFiles,
    PreopenQuote,
)
from groww_claude.intraday_scan.output import as_text, save_report, save_shortlist
from groww_claude.intraday_scan.preopen import PreopenStore
from groww_claude.intraday_scan.prepare import prepare, upcoming_session
from groww_claude.intraday_scan.radar import VolumeRadar
from groww_claude.intraday_scan.runner import Runner
from groww_claude.scanner.calendar import TradingCalendar
from groww_claude.scanner.config import ScannerConfig
from groww_claude.scanner.nse import NotPublished, NseError

THU, MON = date(2026, 12, 24), date(2026, 12, 28)
CAL = TradingCalendar([date(2026, 12, 25)])
CFG = ScanConfig(history_sessions=25)


def bars(rows, last=THU):
    """Daily bars from (high, low, close[, volume]) rows, ending on `last`."""
    index = pd.DatetimeIndex([last - timedelta(days=n) for n in range(len(rows) - 1, -1, -1)])
    data = [(r[2], r[0], r[1], r[2], r[3] if len(r) > 3 else 100.0) for r in rows]
    return pd.DataFrame(data, columns=["open", "high", "low", "close", "volume"], index=index)


# ------------------------------------------------------------------------- indicators
def test_true_range_uses_the_previous_close():
    b = bars([(10, 9, 9), (12, 11, 11), (11, 10.5, 11), (9, 8, 8)])
    assert true_range(b).tolist() == [3, 0.5, 3]  # gap up, inside day, gap down


def test_atr_averages_then_smooths():
    b = bars([(10, 9, 10), (11, 9, 10), (12, 8, 10), (18, 10, 10)])  # ranges 2, 4, 8
    assert atr(b, 2) == pytest.approx((3 * 1 + 8) / 2)
    assert atr(b, 3) == pytest.approx(14 / 3)
    assert atr(b, 4) is None


def test_atr_can_ignore_an_overnight_jump():
    b = bars([(101, 99, 100), (61, 59, 60)])
    assert atr(b, 1) == 41
    assert atr(b, 1, no_gap_on={THU}) == 2


def test_average_volume_needs_full_history():
    b = bars([(1, 1, 1, v) for v in (900, 10, 20, 30)])
    assert average_volume(b, 3) == 20
    assert average_volume(b, 5) is None


# ------------------------------------------------------------------ corporate actions
@pytest.mark.parametrize(
    ("subject", "factor"),
    [
        ("Bonus 1:1", 1 / 2),
        ("Bonus 3:1", 1 / 4),
        ("Bonus 1:2", 2 / 3),
        ("Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share", 1 / 5),
        ("Face Value Split (Sub-Division) - From Rs 5 /- Per Share To Re 1/- Per Share", 1 / 5),
        ("Rights 2:25 @ Premium Rs 17/-", None),
        ("Scheme Of Arrangement - Bonus Ncrps 4:1", None),
        ("Demerger", None),
    ],
)
def test_price_factor(subject, factor):
    assert actions.price_factor(subject) == (factor if factor is None else pytest.approx(factor))


def test_split_and_bonus_on_one_day_rescale_only_earlier_bars():
    raw = [
        {"symbol": "X", "exDate": "24-Dec-2026", "subject": s}
        for s in ("Bonus 3:1", "Face Value Split - From Rs 10/- To Rs 2/-", "Dividend - Rs 5")
    ]
    acts = actions.parse(raw * 2)["X"]  # listed once per series
    assert len(acts) == 2
    b = bars([(2000, 2000, 2000, 10), (100, 100, 100, 200)])
    out = actions.adjust(b, acts, MON)
    assert out["close"].tolist() == [100, 100] and out["volume"].tolist() == [200, 200]
    before = actions.adjust(b, acts, THU - timedelta(days=1))  # not in force yet
    assert before["close"].tolist() == [2000, 100]


def test_unreadable_actions_are_an_error():
    with pytest.raises(NseError):
        actions.parse([{"symbol": "X", "subject": "Bonus 1:1", "exDate": "soon"}])


# ---------------------------------------------------------------------------- filters
def test_judge():
    good = dict(trade_to_trade=False, price=100, avg_volume=2e6, atr_pct=2.0, market_cap=30_000)
    assert judge(**good, cfg=CFG).status == PASS  # ATR and market cap limits are inclusive
    assert judge(**good | {"avg_volume": 1e6}, cfg=CFG).status == FAIL  # "above" 10 lakh
    for change in ({"trade_to_trade": True}, {"price": 9}, {"atr_pct": 1.9}, {"market_cap": 1}):
        assert judge(**good | change, cfg=CFG).status == FAIL
    assert judge(**good | {"market_cap": None}, cfg=CFG).status == PASS  # flagged elsewhere
    assert judge(**good | {"atr_pct": None}, cfg=CFG).status == MISSING
    assert judge(**good | {"atr_pct": None, "price": 9}, cfg=CFG).status == FAIL


def test_config_rejects_mistakes():
    assert ScanConfig.from_dict({"mcap_min_cr": 5}).mcap_min_cr == 5.0
    for bad in ({"mcap_min": 5}, {"price_min": 0}, {"price_min": 30_000}, {"history_sessions": 20}):
        with pytest.raises(ValueError, match="intraday_scan"):
            ScanConfig.from_dict(bad)


# ---------------------------------------------------------------------------- storage
@pytest.fixture
def session(tmp_path):
    return init_db(make_engine(f"sqlite:///{tmp_path / 'scan.db'}"))


def test_daily_store_writes_only_what_is_missing(session):
    store, asked = DailyStore(session), []

    def fetch(day):
        asked.append(day)
        return {"A": DayBar("EQ", 1, 2, 0.5, 1.5, 100), "B": DayBar("EQ", 1, 1, 1, 1, 1)}

    days = [date(2026, 12, 23), THU]
    assert store.sync(["A", "NEW"], days, fetch) == 2
    assert store.sync(["A", "NEW"], days, fetch) == 0 and len(asked) == 2
    assert store.sync(["A", "B"], days, fetch) == 2  # a new member; A isn't written again
    with session() as s:
        assert s.scalar(select(func.count()).select_from(Candle)) == 4
        assert s.scalar(select(func.count()).select_from(FetchLog)) == 6
        kinds = {(src, every) for src, every in s.execute(select(Candle.source, Candle.interval))}
        assert kinds == {("nse", "1day")}
    frames = store.frames(["A"], days[0], days[0])
    assert list(frames) == ["A"] and frames["A"]["close"].tolist() == [1.5]


def test_preopen_snapshot_is_unique_per_day(session):
    store = PreopenStore(session)
    at = datetime(2026, 12, 28, 9, 12, 30)
    for price in (101.0, 102.0):
        store.save(
            [
                PreopenSnapshot(
                    day=MON, symbol="A", price=price, previous_close=100, quantity=5, captured_at=at
                )
            ]
        )
    assert store.day(MON)["A"].price == 102.0 and store.day(THU) == {}


# ------------------------------------------------------------------- preparing a session
class FakeFiles:
    """OK passes; the others each miss one thing. Every file date asked for is recorded."""

    downloads = 0

    def __init__(self):
        self.asked, self.actions, self.late = set(), [], None

    def universe(self):
        names = ("OK", "QUIET", "T2T", "NOCAP", "HALTED", "WATCHED", "BONUS")
        return {n: Member(n, "Power", f"ISIN{n}") for n in names}

    def _seen(self, day):
        self.asked.add(day)
        if day == self.late:
            raise NotPublished("NSE hasn't published that file")

    def prices(self, day):
        self._seen(day)
        out = {n: DayBar("EQ", 100, 102, 99, 100, 2e6) for n in self.universe()}
        out["QUIET"] = DayBar("EQ", 100, 102, 99, 100, 1000)
        if day == THU:
            del out["HALTED"]
        if day < date(2026, 12, 23):
            out["BONUS"] = DayBar("EQ", 200, 204, 198, 200, 1e6)
        return out

    def bands(self, day):
        self._seen(day)
        return {n: ("BE" if n == "T2T" else "EQ", 20.0) for n in self.universe()}

    def surveillance(self, day):
        self._seen(day)
        flagged = {"WATCHED": ("ASM long-term stage 2",)}
        return {n: () for n in self.universe()} | flagged

    def daily(self, day):
        self._seen(day)
        return {n: (100.0, 50_000.0) for n in self.universe() if n != "NOCAP"}

    def corporate_actions(self, start, end):
        return self.actions

    def sizes(self, session):
        return date(2026, 6, 30), {"OK": "Large Cap", "ISINQUIET": "Mid Cap"}


def test_prepare_uses_earlier_data_only_and_flags_gaps(session):
    files = FakeFiles()
    files.actions = [
        {"symbol": "BONUS", "exDate": "23-Dec-2026", "subject": "Bonus 1:1"},
        {"symbol": "OK", "exDate": "29-Dec-2026", "subject": "Bonus 1:1"},  # after the session
    ]
    p = prepare(MON, CAL, files, DailyStore(session), CFG)
    by = {s.symbol: s for s in p.stocks}
    assert max(files.asked) == THU == p.data_day  # skips Christmas and the weekend
    assert {n: s.verdict.status for n, s in by.items()} == {
        "OK": PASS,
        "QUIET": FAIL,
        "T2T": FAIL,
        "NOCAP": PASS,
        "HALTED": MISSING,
        "WATCHED": PASS,
        "BONUS": PASS,
    }
    assert by["OK"].flags == () and by["OK"].size == "Large Cap"
    assert by["OK"].atr_pct == pytest.approx(3) and by["OK"].avg_volume == 2e6
    assert by["QUIET"].size == "Mid Cap"  # matched by ISIN
    assert by["NOCAP"].flags == ("market cap missing",)
    assert by["HALTED"].flags == ("no trades on 24 Dec",)
    assert by["WATCHED"].flags == ("ASM long-term stage 2",)
    assert by["BONUS"].avg_volume == 2e6 and by["BONUS"].atr_pct == pytest.approx(3)
    text = cli.report(p)
    assert "7 stocks: 4 pass, 2 fail, 1 can't be judged" in text


def test_prepare_stops_when_a_file_is_not_out(session):
    files = FakeFiles()
    files.late = THU
    with pytest.raises(NseError, match="24 Dec 2026"):
        prepare(MON, CAL, files, DailyStore(session), CFG)
    with pytest.raises(ValueError, match="isn't a trading day"):
        prepare(date(2026, 12, 25), CAL, files, DailyStore(session), CFG)


def test_upcoming_session():
    assert upcoming_session(datetime(2026, 12, 24, 9, 0), CAL) == THU
    assert upcoming_session(datetime(2026, 12, 24, 15, 30), CAL) == MON
    assert upcoming_session(datetime(2026, 12, 27, 12, 0), CAL) == MON


# -------------------------------------------------------------------------- NSE files
class FakeHttp:
    def __init__(self, bodies):
        self.bodies, self.headers, self.calls = bodies, {}, 0

    def get(self, url, params=None, timeout=None):
        self.calls += 1
        body = next((b for part, b in self.bodies.items() if part in url), None)
        r = type("R", (), {})()
        r.status_code, r.content = (404, b"") if body is None else (200, body)
        r.text = r.content.decode("utf-8", "replace")
        return r


def price_file(day="24-Dec-2026"):
    head = (
        "SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, "
        "CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY"
    )
    rows = [f"S{i}, EQ, {day}, 9, 10, 12, 9, 11, 11, 11, 500" for i in range(500)]
    return "\n".join([head, *rows, f"S0, N1, {day}, 1, 1, 1, 1, 1, 1, 1, 1"]).encode()


def test_dated_files_are_downloaded_once(tmp_path):
    http = FakeHttp({"sec_bhavdata_full_24122026": price_file()})
    files = NseFiles(tmp_path, http)
    for _ in range(2):
        got = files.prices(THU)
        assert len(got) == 500 and got["S0"] == DayBar("EQ", 10, 12, 9, 11, 500)
    assert http.calls == 1 and files.downloads == 1
    with pytest.raises(NotPublished):
        files.prices(date(2026, 12, 23))


def test_wrong_files_are_refused(tmp_path):
    html = NseFiles(tmp_path, FakeHttp({"sec_bhavdata": b"<html>blocked</html>"}))
    with pytest.raises(NseError, match="expected kind"):
        html.prices(THU)
    assert list(tmp_path.iterdir()) == []  # an error page is never kept
    stale = NseFiles(tmp_path, FakeHttp({"sec_bhavdata": price_file("23-Dec-2026")}))
    with pytest.raises(NseError, match="another day"):
        stale.prices(THU)


def test_surveillance_codes(tmp_path):
    head = "Symbol,Series,GSM,Long_Term_Additional_X,Short_Term_Additional_X"
    rows = [f"S{i},EQ,100,100,100" for i in range(500)] + ["W,EQ,0,2,100"]
    body = "\n".join([head, *rows]).encode()
    out = NseFiles(tmp_path, FakeHttp({"REG1_IND241226": body})).surveillance(THU)
    assert out["S1"] == () and out["W"] == ("GSM stage 0", "ASM long-term stage 2")


def amfi_file():
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    texts = ["ISIN", "NSE Symbol", "Categorization as per SEBI", "Large Cap"]
    row = '<row><c r="A{0}" t="s"><v>0</v></c><c r="B{0}" t="s"><v>1</v></c>'
    row = row.format(1) + '<c r="C1" t="s"><v>2</v></c></row>'
    row += "".join(
        f'<row><c r="A{i}" t="str"><v>IN{i}</v></c><c r="B{i}" t="str"><v>S{i}</v></c>'
        f'<c r="C{i}" t="s"><v>3</v></c></row>'
        for i in range(2, 502)
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "xl/sharedStrings.xml",
            f"<sst {ns}>" + "".join(f"<si><t>{t}</t></si>" for t in texts) + "</sst>",
        )
        z.writestr(
            "xl/worksheets/sheet1.xml",
            f"<worksheet {ns}><sheetData>{row}</sheetData></worksheet>",
        )
    return buf.getvalue()


def test_amfi_list_applies_a_month_after_its_half_year(tmp_path):
    files = NseFiles(tmp_path, FakeHttp({"30Jun2026": amfi_file()}))
    period, sizes = files.sizes(MON)
    assert period == date(2026, 6, 30) and sizes["S2"] == sizes["IN2"] == "Large Cap"
    assert files.sizes(date(2026, 7, 31)) is None  # not in force yet, older list not found


# -------------------------------------------------------------------------------- CLI
def test_scanner_keys_come_from_the_environment_only(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("GROWW_API_KEY", raising=False)
    monkeypatch.delenv("GROWW_API_SECRET", raising=False)
    (tmp_path / "keys").write_text("API-key: k\nAPI-secret: s\n")
    with pytest.raises(CredentialsError):
        cli.env_credentials()
    monkeypatch.setenv("GROWW_API_KEY", "k")
    monkeypatch.setenv("GROWW_API_SECRET", "s")
    assert cli.env_credentials().api_key == "k"


# --------------------------------------------------------------------------- gap scan
AT = datetime(2026, 12, 28, 9, 13)


def preopen_item(symbol, price, change, qty=1000, series="EQ"):
    meta = {"symbol": symbol, "series": series, "iep": price, "change": change}
    return {"metadata": meta | {"finalQuantity": qty, "previousClose": 999}}


def test_preopen_base_price_allows_for_a_bonus(tmp_path):
    items = [
        preopen_item("SBCL", 388.6, 0.1),  # 2:1 bonus day: NSE still says previousClose 1165.4
        preopen_item("NOTRADE", 0, 0, 0),
        preopen_item("SME", 10, 1, series="SM"),
    ]
    body = json.dumps({"timestamp": "28-Dec-2026 09:08:06", "data": items}).encode()
    as_of, quotes = NseFiles(tmp_path, FakeHttp({"pre-open": body})).preopen()
    assert as_of == datetime(2026, 12, 28, 9, 8, 6)
    assert quotes == {"SBCL": PreopenQuote(388.6, 388.5, 1000)}
    broken = NseFiles(tmp_path, FakeHttp({"pre-open": b'{"data": []}'}))
    with pytest.raises(NseError, match="unexpected format"):
        broken.preopen()


class GapFiles(FakeFiles):
    """OK gaps up 5%, WATCHED down 3%, NOCAP 1.9%, QUIET 9% (but fails the filters)."""

    def __init__(self):
        super().__init__()
        self.as_of, self.news_down, self.index_open = datetime(2026, 12, 28, 9, 9), False, 101.0
        self.index_time = AT
        self.quotes = {
            "OK": PreopenQuote(105, 100, 1000),
            "WATCHED": PreopenQuote(97, 100, 9000),
            "NOCAP": PreopenQuote(101.9, 100, 9000),
            "QUIET": PreopenQuote(109, 100, 9000),
            **{n: PreopenQuote(100, 100, 10) for n in ("T2T", "HALTED", "BONUS")},
        }
        self.filings = [
            filing("OK", "26-Dec-2026 18:00:00"),
            filing("OK", "24-Dec-2026 15:00:00", text="Before the close"),
            filing("WATCHED", "27-Dec-2026 10:00:00", desc="Trading Window"),
        ]

    def preopen(self):
        return self.as_of, self.quotes

    def announcements(self, start, end):
        if self.news_down:
            raise NseError("NSE answered HTTP 503")
        return self.filings if start == THU else []

    def index_quotes(self):
        return self.index_time, {"NIFTY 50": IndexQuote(self.index_open, 102, 100)}

    def index_day(self, day):
        return {"NIFTY 50": IndexQuote(99, 100, 98)}


def filing(symbol, stamp, desc="Press Release", text="Won a large order"):
    return {
        "seq_id": f"{symbol}{stamp}",
        "symbol": symbol,
        "an_dt": stamp,
        "desc": desc,
        "attchmntText": text,
    }


def gap_context(session, files, now=AT, **changes):
    cfg = replace(CFG, **changes)
    return ScanContext(MON, CAL, files, session, cfg, ScannerConfig(), lambda: now)


def test_gap_scan(session):
    report = GapScan().run(gap_context(session, GapFiles()))
    watched, ok = report.results  # ranked by pre-open quantity against average volume
    assert (ok.stock.symbol, watched.stock.symbol) == ("OK", "WATCHED")
    assert ok.gap_pct == pytest.approx(5) and watched.gap_pct == pytest.approx(-3)
    assert ok.rank_value == pytest.approx(1000 / 2e6 * 100)
    assert ok.nifty_pct == pytest.approx(1) and ok.sector_pct is None
    assert ok.candidate and [n.headline for n in ok.news.items] == ["Won a large order"]
    assert not watched.candidate and watched.news.text == "routine filings only"
    assert "ASM long-term stage 2" in watched.flags
    assert any("preopen_min isn't set" in n for n in report.notes)
    assert len(PreopenStore(session).day(MON)) == 7  # every stock is logged, not only gaps


def test_gap_scan_applies_the_minimum_quantity(session):
    report = GapScan().run(gap_context(session, GapFiles(), preopen_min=1000))
    assert [r.stock.symbol for r in report.results] == ["WATCHED"]  # must be above it


def test_gap_scan_says_when_news_or_indices_are_missing(session):
    files = GapFiles()
    files.news_down, files.index_open = True, 99  # still the previous session's open
    report = GapScan().run(gap_context(session, files))
    assert {r.news.text for r in report.results} == {"news not checked"}
    assert not any(r.candidate for r in report.results)
    assert report.results[0].nifty_pct is None
    assert any("News not checked" in n for n in report.notes)


def test_gap_scan_refuses_early_or_stale_data(session):
    files = GapFiles()
    with pytest.raises(ValueError, match="9:12"):
        GapScan().run(gap_context(session, files, now=AT.replace(minute=11)))
    files.as_of = datetime(2026, 12, 28, 9, 7)
    with pytest.raises(NseError, match="before orders were matched"):
        GapScan().run(gap_context(session, files))
    files.as_of = datetime(2026, 12, 24, 9, 9)
    with pytest.raises(NseError, match="not 28 Dec 2026"):
        GapScan().run(gap_context(session, files))
    assert PreopenStore(session).day(MON) == {}
    files.as_of = datetime(2026, 12, 28, 9, 9)
    files.quotes = {"OK": files.quotes["OK"]}
    with pytest.raises(NseError, match="covers only 1 of 7"):
        GapScan().run(gap_context(session, files))


def test_gap_scan_uses_the_saved_snapshot_later(session):
    files = GapFiles()
    GapScan().run(gap_context(session, files))
    files.as_of, files.quotes = datetime(2026, 12, 29, 9, 9), {}
    later = GapScan().run(gap_context(session, files, now=datetime(2026, 12, 29, 20, 0)))
    assert [r.stock.symbol for r in later.results] == ["WATCHED", "OK"]


def test_gap_ranking_switches_to_relative_volume(session):
    files, store = GapFiles(), PreopenStore(session)
    files.actions = [{"symbol": "OK", "exDate": "28-Dec-2026", "subject": "Bonus 1:1"}]
    files.quotes["OK"] = PreopenQuote(52.5, 50, 1000)
    days = [CAL.previous(MON, n) for n in range(1, 21)]
    store.save(
        PreopenSnapshot(day=d, symbol=s, price=1, previous_close=1, quantity=q, captured_at=AT)
        for d in days
        for s, q in (("OK", 50), ("WATCHED", 3000))  # OK's 50 old shares = 100 now
    )
    report = GapScan().run(gap_context(session, files))
    assert report.rank_label == "x usual pre-open"
    assert {r.stock.symbol: r.rank_value for r in report.results} == {"OK": 10, "WATCHED": 3}


def test_circuit_flag():
    assert circuit_flag(110, 100, 10, 1) == "at upper circuit limit"
    assert circuit_flag(109.2, 100, 10, 1) == "near upper circuit limit"
    assert circuit_flag(90.5, 100, 10, 1) == "near lower circuit limit"
    assert circuit_flag(105, 100, 10, 1) is None and circuit_flag(110, 100, None, 1) is None


def test_sector_move_needs_enough_results(session):
    results = GapScan().run(gap_context(session, GapFiles())).results
    assert not any("sector move" in f for r in rank(results, 3) for f in r.flags)
    assert all("sector move (2 stocks)" in r.flags for r in rank(results, 2))


def test_report_csv_and_shortlist(session, tmp_path):
    report = GapScan().run(gap_context(session, GapFiles()))
    assert "1 shown" in as_text(report, 1) and "CANDIDATE" in as_text(report, 10)
    rows = list(csv.DictReader(save_report(report, tmp_path).open()))
    assert [r["symbol"] for r in rows] == ["WATCHED", "OK"]  # the CSV has every result
    assert rows[1]["candidate"] == "yes" and rows[1]["vs_nifty_pct"] == "4.0"
    path = save_shortlist(["OK"], MON, tmp_path, AT)
    assert [r["found_by"] for r in csv.DictReader(path.open())] == ["gap"]
    with pytest.raises(ValueError, match="NOPE"):
        save_shortlist(["OK", "NOPE"], MON, tmp_path, AT)
    assert "OK" in path.read_text()  # a refused list leaves the saved one alone


def test_scans_register_themselves_and_cannot_order():
    assert load_scans()["gap"] is GapScan
    folder = Path(cli.__file__).parent
    code = "\n".join(p.read_text() for p in folder.glob("*.py"))
    assert not re.search(r"(place|modify|cancel)_(smart_)?order", code)


# ----------------------------------------------------------------------- volume radar
class FakeCandles:
    """5-minute candles: `usual` shares per candle on 20 past days, `now` today. Price moves
    to `price` in today's first candle. Today's candles exist up to 15:30, so any test that
    runs earlier would notice a look into the future."""

    def __init__(self, today, until=datetime(2026, 12, 28, 15, 30), past=20):
        self.today, self.until, self.past, self.asked, self.error = today, until, past, [], None

    def frame(self, symbol, start, end):
        exchange, symbol = symbol.split("_")  # the name candles are stored under
        assert exchange == "NSE"
        self.asked.append(symbol)
        if self.error:
            raise self.error
        now, price = self.today.get(symbol, (100.0, 100.0))
        rows = []
        for n in range(self.past, -1, -1):
            day = CAL.previous(MON, n) if n else MON
            for i in range(75):
                ts = datetime.combine(day, datetime.min.time()) + timedelta(minutes=555 + 5 * i)
                if ts + timedelta(minutes=5) > self.until:
                    break
                late = 50 if ts.time() >= datetime(1, 1, 1, 10, 0).time() else 1
                volume = 100.0 if n else now * (late if now != 100.0 else 1)
                rows.append((ts, 100.0, price if not n else 100.0, volume))
        df = pd.DataFrame(rows, columns=["ts", "open", "close", "volume"]).set_index("ts")
        return df.assign(high=df["close"], low=df["open"])


def radar_context(session, candles, now=datetime(2026, 12, 28, 9, 30, 15), prices=None, **changes):
    files = GapFiles()
    files.index_time = now
    ctx = gap_context(session, files, now=now, **changes)
    ctx.candles, ctx.prices = candles, prices
    return ctx


BUSY = {"OK": (300.0, 103.0), "WATCHED": (200.0, 97.0), "NOCAP": (900.0, 101.9)}


def test_radar_relative_volume_and_move(session):
    report = VolumeRadar().run(radar_context(session, FakeCandles(BUSY)))
    ok, watched = report.results  # NOCAP is busiest, but moved less than 2%
    assert (ok.stock.symbol, ok.rank_value) == ("OK", pytest.approx(3))
    assert (watched.stock.symbol, watched.rank_value) == ("WATCHED", pytest.approx(2))
    assert ok.volume == 900  # three candles by 9:30, although later ones are stored
    assert ok.as_of == datetime(2026, 12, 28, 9, 30)
    assert ok.day_change_pct == pytest.approx(3) and ok.gap_pct == pytest.approx(0)
    assert ok.nifty_pct == pytest.approx(2)
    assert ok.candidate and not watched.candidate
    assert "ASM long-term stage 2" in watched.flags


def test_radar_ignores_candles_after_1515(session):
    evening = datetime(2026, 12, 28, 20, 0)
    report = VolumeRadar().run(radar_context(session, FakeCandles(BUSY), now=evening))
    assert {r.as_of for r in report.results} == {datetime(2026, 12, 28, 15, 15)}
    assert report.as_of == datetime(2026, 12, 28, 15, 15)
    assert report.results[0].nifty_pct is None  # NSE's index values are from another time


def test_radar_split_does_not_look_like_a_volume_spike(session):
    ctx = radar_context(session, FakeCandles({"OK": (300.0, 51.5)}), volradar_multiple=1.4)
    ctx.files.actions = [{"symbol": "OK", "exDate": "28-Dec-2026", "subject": "Bonus 1:1"}]
    (ok,) = VolumeRadar().run(ctx).results
    assert ok.rank_value == pytest.approx(1.5) and ok.day_change_pct == pytest.approx(3)


def test_radar_uses_live_prices_to_save_requests(session):
    candles = FakeCandles(BUSY)
    live = {"OK": 103.0, "WATCHED": 98.4, "NOCAP": 100.5}
    report = VolumeRadar().run(radar_context(session, candles, prices=lambda s: live))
    # 1.6% is close enough to look at; BONUS has no live price, so it's read to be safe
    assert candles.asked == ["BONUS", "OK", "WATCHED"]
    assert len(report.results) == 2


@pytest.mark.parametrize("answer", [BrokerError("forbidden"), {"OK": 100.0}])
def test_radar_reads_everything_without_usable_live_prices(session, answer):
    def prices(symbols):
        if isinstance(answer, Exception):
            raise answer
        return answer

    candles = FakeCandles(BUSY)
    report = VolumeRadar().run(radar_context(session, candles, prices=prices))
    assert len(candles.asked) == len({"OK", "WATCHED", "NOCAP"} | set(candles.asked)) >= 3
    assert any("Live prices not used" in n for n in report.notes)


def test_radar_fails_loudly(session):
    with pytest.raises(ValueError, match="9:20"):
        VolumeRadar().run(radar_context(session, FakeCandles(BUSY), now=AT))
    old = FakeCandles(BUSY, until=datetime(2026, 12, 28, 9, 30))
    with pytest.raises(StaleData, match="last candle ended 09:30"):
        VolumeRadar().run(radar_context(session, old, now=datetime(2026, 12, 28, 10, 1)))
    with pytest.raises(StaleData, match="only 12 of 20 past sessions"):
        VolumeRadar().run(radar_context(session, FakeCandles(BUSY, past=12)))
    refused = FakeCandles(BUSY)
    refused.error = LoginError("not approved")
    with pytest.raises(LoginError):
        VolumeRadar().run(radar_context(session, refused))
    assert len(refused.asked) == 1  # no second login attempt


def test_radar_preparation_logs_in_and_loads_history(session):
    def refused(symbols):
        raise LoginError("not approved")

    candles, early = FakeCandles(BUSY), datetime(2026, 12, 28, 8, 45)
    with pytest.raises(LoginError):
        VolumeRadar().warm_up(radar_context(session, candles, now=early, prices=refused))
    assert candles.asked == []
    VolumeRadar().warm_up(radar_context(session, candles, now=early))
    assert "OK" in candles.asked


def test_radar_csv_keeps_every_round(session, tmp_path):
    report = VolumeRadar().run(radar_context(session, FakeCandles(BUSY)))
    assert "Up to" in as_text(report, 10) and "09:30" in as_text(report, 10)
    save_report(report, tmp_path, keep_rounds=True)
    save_report(replace(report, results=report.results[1:]), tmp_path, keep_rounds=True)
    folder = tmp_path / MON.isoformat()
    assert len(list(csv.DictReader((folder / "radar.csv").open()))) == 1
    rows = list(csv.DictReader((folder / "radar_all.csv").open()))
    assert [(r["round"], r["symbol"]) for r in rows] == [
        ("09:30", "OK"),
        ("09:30", "WATCHED"),
        ("09:30", "WATCHED"),
    ]
    path = save_shortlist(["OK", "WATCHED"], MON, tmp_path, AT)  # OK is only in the older round
    assert [r["found_by"] for r in csv.DictReader(path.open())] == ["radar", "radar"]


# ---------------------------------------------------------------------- running by itself
class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)


def run_days(start, scans, days=1):
    clock, said, published = Clock(start), [], []
    context = lambda day, cal: ScanContext(day, cal, None, None, CFG, None, clock)  # noqa: E731
    publish = lambda scan, report: published.append((scan.name, report))  # noqa: E731
    runner = Runner(scans, lambda day: CAL, context, publish, clock, said.append, clock.sleep)
    runner.run(days)
    return clock, said, published


def fake_scan(log, clock_of, **attrs):
    def run(self, ctx):
        log.append((self.name, ctx.clock()))
        return clock_of(ctx, len(log)) if clock_of else None

    return type("Fake", (Scan,), {"run": run, **attrs})


def test_runner_waits_for_each_scan_and_skips_holidays():
    seen = []
    once = fake_scan(seen, None, name="once", first_run=GapScan.first_run)
    often = fake_scan(
        seen,
        None,
        name="often",
        first_run=VolumeRadar.first_run,
        every=VolumeRadar.every,
        last_run=VolumeRadar.last_run,
    )
    by_hand = fake_scan(seen, None, name="by hand")
    run_days(datetime(2026, 12, 25, 7, 0), [often, once, by_hand])  # a holiday, then a weekend
    assert {t.date() for _, t in seen} == {MON}
    assert seen[0] == ("once", datetime(2026, 12, 28, 9, 12, 15))
    rounds = [t for name, t in seen if name == "often"]
    assert (rounds[0].time(), rounds[-1].time()) == (often.first_run, often.last_run)
    assert len(rounds) == 72 and len(seen) == 73


def test_runner_retries_and_keeps_the_other_scans_going():
    seen = []

    def fail_twice(ctx, n):
        if sum(name == "bad" for name, _ in seen) <= 2:
            raise LoginError("not approved")

    bad = fake_scan(
        seen,
        lambda ctx, n: fail_twice(ctx, n) if seen[-1][0] == "bad" else None,
        name="bad",
        first_run=datetime(1, 1, 1, 9, 20).time(),
        every=timedelta(minutes=5),
        last_run=datetime(1, 1, 1, 9, 30).time(),
    )
    good = fake_scan(seen, None, name="good", first_run=datetime(1, 1, 1, 9, 22).time())
    _, said, _ = run_days(datetime(2026, 12, 28, 8, 0), [bad, good])
    assert [(n, f"{t:%H:%M}") for n, t in seen] == [
        ("bad", "09:20"),
        ("bad", "09:21"),
        ("good", "09:22"),
        ("bad", "09:23"),
        ("bad", "09:25"),  # back on the usual times
        ("bad", "09:30"),
    ]
    assert sum("bad FAILED: not approved" in s for s in said) == 2


def test_runner_started_late_or_after_a_slow_round():
    seen = []

    def slow(ctx, n):
        ctx.clock.now += timedelta(minutes=12) if n == 1 else timedelta()

    scan = fake_scan(
        seen,
        slow,
        name="slow",
        first_run=datetime(1, 1, 1, 9, 20).time(),
        every=timedelta(minutes=5),
        last_run=datetime(1, 1, 1, 9, 50).time(),
    )
    run_days(datetime(2026, 12, 28, 9, 26), [scan])
    assert [f"{t:%H:%M}" for _, t in seen] == ["09:26", "09:38", "09:40", "09:45", "09:50"]
    _, said, _ = run_days(datetime(2026, 12, 28, 18, 0), [scan])
    assert any("too late" in s for s in said)


def test_real_scans_say_when_they_run():
    scans = {name for name, s in load_scans().items() if s.first_run}
    assert scans == {"gap", "radar"}


def test_scanner_does_not_need_the_web_app():
    code = (
        "import sys, groww_claude.intraday_scan.cli as c; c.load_scans(); "
        "sys.exit(any(m == 'flask' or m.startswith('groww_claude.web') for m in sys.modules))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


# ------------------------------------------------------------------- the SignalDesk page
def page_data(folder, now=datetime(2026, 12, 28, 9, 32), **kw):
    return saved.snapshot(folder, load_scans().values(), now, kw.pop("top", 10), **kw)


def test_saved_results_are_read_back(session, tmp_path):
    empty = page_data(tmp_path)
    assert empty["day"] is None and [s["report"] for s in empty["scans"]] == [None, None]
    report = VolumeRadar().run(radar_context(session, FakeCandles(BUSY)))
    at = datetime(2026, 12, 28, 9, 31)
    save_report(report, tmp_path, keep_rounds=True, now=at)
    save_shortlist(["OK"], MON, tmp_path, AT)
    data = page_data(tmp_path, top=1)
    assert (data["day"], data["days"]) == ("2026-12-28", ["2026-12-28"])
    gap, radar = data["scans"]  # in the order they run
    assert (gap["title"], gap["report"]) == ("Gap scan", None)
    assert data["top"] == 1
    assert [r["symbol"] for r in radar["report"]["results"]] == ["OK", "WATCHED"]  # all of them
    assert radar["report"]["as_of"][11:16] == "09:30"
    assert [s["symbol"] for s in data["shortlist"]] == ["OK"]
    # A round that finds nothing replaces the old one instead of leaving it on the page.
    save_report(replace(report, results=[]), tmp_path, keep_rounds=True, now=at)
    radar = page_data(tmp_path)["scans"][1]
    assert radar["report"]["results"] == [] and radar["report"]["notes"] == report.notes


def test_a_new_scan_reaches_the_page_by_itself(tmp_path):
    new = fake_scan([], None, name="momentum", title="Momentum", help="bull flags")
    scans = [*load_scans().values(), new]
    shown = saved.snapshot(tmp_path, scans, AT, 10)["scans"]
    assert [s["title"] for s in shown] == ["Gap scan", "Volume radar", "Momentum"]
    # The page itself must not name any scan.
    page = Path(cli.__file__).parents[1] / "templates" / "intraday_scans.html"
    assert not re.search(r"gap scan|radar", page.read_text(), re.I)


def test_page_marks_a_radar_that_stopped(session, tmp_path):
    report = VolumeRadar().run(radar_context(session, FakeCandles(BUSY)))
    save_report(report, tmp_path, now=datetime(2026, 12, 28, 9, 31))
    late = lambda *hm: page_data(tmp_path, datetime(2026, 12, 28, *hm))["scans"][1]["late"]  # noqa: E731
    assert (late(9, 40), late(9, 50), late(16, 0)) == (False, True, False)


def test_runner_status(tmp_path):
    assert not saved.is_running(tmp_path)
    with saved.RunnerStatus(tmp_path) as status:
        assert saved.is_running(tmp_path)
        with pytest.raises(ValueError, match="already running"), saved.RunnerStatus(tmp_path):
            pass
        for n in range(saved.MESSAGES_KEPT + 5):
            status.note(AT, f"message {n}")
    data = page_data(tmp_path)
    assert not data["running"] and len(data["messages"]) == saved.MESSAGES_KEPT
    assert data["messages"][0]["text"] == f"message {saved.MESSAGES_KEPT + 4}"


def test_signaldesk_page_only_reads(session, tmp_path, monkeypatch):
    from groww_claude.app import create_app

    folder = tmp_path / "scans"
    monkeypatch.setattr(saved, "SCAN_FOLDER", folder)
    app = create_app(object(), f"sqlite:///{tmp_path / 'web.db'}", tmp_path / "none.json")
    client = app.test_client()
    assert b"Intraday scans" in client.get("/intraday-scans").data
    assert client.get("/api/intraday-scans").get_json()["data"]["day"] is None
    assert not folder.exists()
    save_report(GapScan().run(gap_context(session, GapFiles())), folder)
    before = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    gap = client.get("/api/intraday-scans?day=2026-12-28").get_json()["data"]["scans"][0]
    assert [r["symbol"] for r in gap["report"]["results"]] == ["WATCHED", "OK"]
    assert before == {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    assert client.get("/api/intraday-scans?day=../x").status_code == 400
    assert client.post("/api/intraday-scans").status_code == 405
