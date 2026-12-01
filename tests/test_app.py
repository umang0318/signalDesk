from datetime import date, datetime

import pandas as pd
import pytest

from groww_claude.app import create_app
from groww_claude.backtest import simulate, summarize
from groww_claude.broker import BrokerError, ReadOnlyGroww
from groww_claude.config import Credentials, parse_keys_file
from groww_claude.marketdata import _parse_row, _runs
from groww_claude.strategies import BUY, SELL, all_strategies, get_strategy
from groww_claude.watchlist import normalise


class FakeClient:
    def get_user_profile(self, timeout=None):
        return {"ucc": "X1", "nse_enabled": True}

    def get_available_margin_details(self, timeout=None):
        return {"clear_cash": 100.0, "equity_margin_details": {"cnc_balance_available": 50.0}}

    def get_holdings_for_user(self, timeout=None):
        return {"holdings": [{"trading_symbol": "INFY", "quantity": 2}]}

    def get_positions_for_user(self, timeout=None):
        return {"positions": []}

    def get_ltp(self, exchange_trading_symbols, segment, timeout=None):
        return {s: 123.4 for s in exchange_trading_symbols}


def make_broker(factory=None):
    return ReadOnlyGroww(lambda: Credentials("k", "s"), factory or (lambda c: FakeClient()))


@pytest.fixture
def app(tmp_path):
    app = create_app(make_broker(), f"sqlite:///{tmp_path / 'test.db'}", tmp_path / "none.json")
    # Freeze "now" to a weekday afternoon so sample data is deterministic.
    app.extensions["services"].clock = lambda: datetime(2026, 11, 20, 15, 45)
    return app


@pytest.fixture
def client(app):
    return app.test_client()


# ----------------------------------------------------------------- config/broker
def test_parse_keys_file():
    assert parse_keys_file("API-key: abc\n\nAPI-secret: xyz \n") == {
        "api_key": "abc",
        "api_secret": "xyz",
    }


def test_credentials_repr_hides_values():
    assert "secret-value" not in repr(Credentials("key-value", "secret-value"))


def test_broker_exposes_no_order_methods():
    broker = make_broker()
    for name in ("place_order", "modify_order", "cancel_order", "create_smart_order"):
        assert not hasattr(broker, name)


def test_reauth_on_expired_token():
    class AuthErr(Exception):
        code = "401"

    made = []

    class Expiring(FakeClient):
        def get_user_profile(self, timeout=None):
            if len(made) == 1:
                raise AuthErr()
            return {"ok": True}

    def factory(creds):
        made.append(1)
        return Expiring()

    assert make_broker(factory).profile() == {"ok": True}
    assert len(made) == 2


def test_auth_failure_is_reported(tmp_path):
    def boom(creds):
        raise RuntimeError("bad key")

    app = create_app(make_broker(boom), f"sqlite:///{tmp_path / 't.db'}")
    resp = app.test_client().get("/api/profile")
    assert resp.status_code == 502
    assert "authenticate" in resp.json["error"]
    assert issubclass(BrokerError, RuntimeError)


# ----------------------------------------------------------------- pages + account
@pytest.mark.parametrize(
    "path", ["/", "/watchlists", "/backtest", "/journal", "/strategies/watchlist-sma-cross"]
)
def test_pages_render(client, path):
    resp = client.get(path)
    assert resp.status_code == 200
    assert b"Watchlist SMA cross" in resp.data  # side panel lists the strategy
    assert b"SignalDesk" in resp.data and b"Groww Trader" not in resp.data


def test_unknown_strategy_404(client):
    assert client.get("/strategies/nope").status_code == 404


def test_account_endpoints(client):
    assert client.get("/api/profile").json["data"]["ucc"] == "X1"
    assert client.get("/api/funds").json["data"]["clear_cash"] == 100.0
    assert client.get("/api/holdings").json["data"]["holdings"][0]["trading_symbol"] == "INFY"


# ----------------------------------------------------------------- watchlists
def test_watchlist_crud(client):
    lists = client.get("/api/watchlists").json["data"]
    assert lists[0]["name"] == "Default"  # seeded on first run
    r = client.post("/api/watchlists", json={"name": "Banks", "symbols": "hdfcbank, sbin"})
    wid = r.json["data"]["id"]
    assert r.json["data"]["symbols"] == ["NSE_HDFCBANK", "NSE_SBIN"]
    r = client.post(f"/api/watchlists/{wid}/symbols", json={"symbol": "BSE_TCS"})
    assert "BSE_TCS" in r.json["data"]["symbols"]
    r = client.delete(f"/api/watchlists/{wid}/symbols/NSE_SBIN")
    assert "NSE_SBIN" not in r.json["data"]["symbols"]
    assert client.post("/api/watchlists", json={"name": "Banks"}).status_code == 400
    assert client.post(f"/api/watchlists/{wid}/symbols", json={"symbol": "<x>"}).status_code == 400
    client.delete(f"/api/watchlists/{wid}")
    assert len(client.get("/api/watchlists").json["data"]) == 1


def test_normalise():
    assert normalise(" bse_tcs ") == "BSE_TCS"
    assert normalise("infy") == "NSE_INFY"
    with pytest.raises(ValueError):
        normalise("NYSE_AAPL")


# ----------------------------------------------------------------- strategy logic
def bars(rows, start="2026-11-20 09:15"):
    idx = pd.date_range(start, periods=len(rows), freq="5min")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx).assign(volume=0)


def sma_cross(**kw):
    return get_strategy("watchlist-sma-cross")(
        {"sma_length": 3, "first_signal_time": "09:15", **kw}
    )


def test_registry_discovers_strategy():
    assert "watchlist-sma-cross" in [s.slug for s in all_strategies()]


def test_buy_needs_green_candle_crossing_up():
    # SMA(3) of closes; bar 3 is green and crosses from below to close above.
    df = sma_cross().compute(
        bars([(100, 101, 99, 100), (100, 101, 99, 100), (100, 101, 99, 100), (99, 106, 98, 105)])
    )
    assert df["signal"].tolist()[-1] == BUY
    assert df["side"].iloc[-1] == BUY


def test_red_candle_above_sma_is_not_buy():
    df = sma_cross().compute(
        bars([(100, 101, 99, 100)] * 3 + [(107, 108, 103, 104)])  # red, closes above SMA
    )
    assert df["signal"].iloc[-1] == 0


def test_sell_on_red_candle_crossing_down():
    df = sma_cross().compute(
        bars([(100, 101, 99, 100)] * 3 + [(101, 102, 94, 95)])  # red, closes below SMA
    )
    assert df["signal"].iloc[-1] == SELL
    assert df["side"].iloc[-1] == SELL


def test_no_signal_before_first_signal_time():
    rows = [(100, 101, 99, 100)] * 3 + [(99, 106, 98, 105)]
    df = sma_cross(first_signal_time="09:30").compute(bars(rows))
    assert df["signal"].iloc[-1] == BUY  # the crossing bar starts at 09:30
    df2 = sma_cross(first_signal_time="09:35").compute(bars(rows))
    assert (df2["signal"] == 0).all()


def test_sma_continues_across_days():
    day1 = bars([(100, 101, 99, 100)] * 2, start="2026-11-19 15:20")
    day2 = bars([(99, 106, 98, 105)], start="2026-11-20 09:15")
    df = sma_cross().compute(pd.concat([day1, day2]))
    # SMA on the first bar of day 2 uses the two bars from the previous day.
    assert df["sma"].iloc[-1] == pytest.approx((100 + 100 + 105) / 3)
    assert df["signal"].iloc[-1] == BUY


def test_sizing_for_capital():
    s = sma_cross(capital=300_000)
    assert s.size(2_456.5) == 122
    assert s.size(0) == 0


# ----------------------------------------------------------------- backtest
def test_simulate_enters_on_buy_exits_on_sell():
    s = sma_cross(capital=10_000)
    df = pd.DataFrame(
        {"close": [100.0, 102.0, 105.0], "signal": [BUY, 0, SELL]},
        index=pd.date_range("2026-11-20 10:00", periods=3, freq="5min"),
    )
    (t,) = simulate("NSE_X", df, s, date(2026, 11, 20))
    assert (t.entry_price, t.exit_price, t.quantity, t.exit_reason) == (
        100,
        105,
        100,
        "sell signal",
    )
    assert t.pnl == 500


def test_simulate_squares_off():
    s = sma_cross(capital=1_000, square_off_time="15:20")
    df = pd.DataFrame(
        {"close": [100.0, 99.0, 98.0], "signal": [BUY, 0, 0]},
        index=pd.date_range("2026-11-20 15:10", periods=3, freq="5min"),
    )
    (t,) = simulate("NSE_X", df, s, date(2026, 11, 20))
    assert t.exit_reason == "square-off" and t.exit_time.strftime("%H:%M") == "15:20"
    assert summarize([t])["net_pnl"] == -20


def test_backtest_api_with_sample_data(client):
    r = client.post(
        "/api/backtest",
        json={
            "strategy": "watchlist-sma-cross",
            "symbols": "RELIANCE, INFY",
            "start": "2026-11-02",
            "end": "2026-11-20",
            "source": "sample",
            "params": {"sma_length": "20"},
        },
    )
    data = r.json["data"]
    assert r.json["error"] is None
    assert data["summary"]["trades"] > 0
    assert {p["symbol"] for p in data["per_symbol"]} == {"NSE_RELIANCE", "NSE_INFY"}
    # Second run reads from the DB cache and gives identical results.
    again = client.post(
        "/api/backtest",
        json={
            "strategy": "watchlist-sma-cross",
            "symbols": "RELIANCE, INFY",
            "start": "2026-11-02",
            "end": "2026-11-20",
            "source": "sample",
            "params": {"sma_length": "20"},
        },
    ).json["data"]
    assert again["summary"] == data["summary"]


def test_scan_and_chart_with_sample_data(client):
    wid = client.get("/api/watchlists").json["data"][0]["id"]
    r = client.get(f"/api/strategies/watchlist-sma-cross/scan?watchlist={wid}&source=sample")
    data = r.json["data"]
    assert len(data["tiles"]) + len(data["hidden_short"]) == 4
    assert {t["side"] for t in data["tiles"]} <= {"BUY", "SELL"}
    assert all(t["quantity"] > 0 for t in data["tiles"])
    assert data["as_of"] == "2026-11-20"
    c = client.get("/api/strategies/watchlist-sma-cross/chart?symbol=RELIANCE&source=sample")
    assert len(c.json["data"]["candles"]) > 0
    assert "sma" in c.json["data"]["lines"]
    data = c.json["data"]
    assert len(data["volume"]) == len(data["candles"])
    v, k = data["volume"][0], data["candles"][0]
    assert v["time"] == k["time"] and v["value"] > 0 and v["up"] == (k["close"] >= k["open"])


def test_bad_params_are_rejected(client):
    r = client.post(
        "/api/backtest",
        json={
            "strategy": "watchlist-sma-cross",
            "symbols": "INFY",
            "start": "2026-11-02",
            "end": "2026-11-20",
            "source": "sample",
            "params": {"sma_length": "1"},
        },
    )
    assert r.status_code == 400 and "at least" in r.json["error"]


# ----------------------------------------------------------------- data helpers
def test_parse_groww_candle_rows():
    b = _parse_row([1763610900, 100, 101, 99, 100.5, 1234])
    assert b.ts == datetime(2025, 11, 20, 9, 25)  # epoch seconds -> IST
    b2 = _parse_row(["2026-11-20T09:15:00", 1, 2, 0.5, 1.5, None])
    assert b2.ts == datetime(2026, 11, 20, 9, 15) and b2.volume == 0
    assert _parse_row(["bad"]) is None


def test_runs_never_span_stored_days():
    days = [date(2026, 11, d) for d in (16, 17, 18, 19, 20, 23, 24)]
    wanted = {date(2026, 11, d) for d in (16, 17, 19, 20, 23)}  # 18th and 24th stored
    assert _runs(days, wanted, 30) == [
        [date(2026, 11, 16), date(2026, 11, 17)],
        [date(2026, 11, 19), date(2026, 11, 20), date(2026, 11, 23)],
    ]
    assert _runs(days, set(days), 3) == [days[:3], days[3:5], days[5:]]


# ----------------------------------------------------------------- journal
def _leg(client, **kw):
    body = {
        "trade_date": "2026-11-20",
        "symbol": "INFY",
        "side": "BUY",
        "quantity": 10,
        "price": 1500,
        "product": "INTRADAY",
        **kw,
    }
    r = client.post("/api/journal", json=body)
    assert r.json["error"] is None, r.json
    return r.json["data"]


def test_journal_buy_and_sell_are_separate_entries(client):
    buy = _leg(client, trade_time="09:40")
    j = client.get("/api/journal").json["data"]
    assert j["open"][0]["quantity"] == 10 and j["closed"] == []
    # Sell part of it later the same day, the rest two days later.
    _leg(client, side="SELL", quantity=4, price=1510, trade_time="11:00")
    _leg(client, trade_date="2026-11-23", side="SELL", quantity=6, price=1490)
    j = client.get("/api/journal").json["data"]
    assert j["open"] == []
    pnls = sorted(c["pnl"] for c in j["closed"])
    assert pnls == [-60.0, 40.0] and j["summary"]["realised_pnl"] == -20.0
    assert {c["open_id"] for c in j["closed"]} == {buy["id"]}
    assert max(c["days_held"] for c in j["closed"]) == 3


def test_journal_fifo_matches_oldest_buy_first(client):
    _leg(client, trade_date="2026-11-18", price=100, quantity=5)
    _leg(client, trade_date="2026-11-19", price=110, quantity=5)
    _leg(client, side="SELL", price=120, quantity=7)
    j = client.get("/api/journal").json["data"]
    assert sorted(c["pnl"] for c in j["closed"]) == [20.0, 100.0]  # 5@100 then 2@110
    (pos,) = j["open"]
    assert pos["quantity"] == 3 and pos["avg_price"] == 110


def test_journal_convert_to_mtf_and_edit(client):
    buy = _leg(client)
    r = client.post(f"/api/journal/{buy['id']}/product", json={"product": "MTF"})
    assert r.json["data"]["product"] == "MTF"
    _leg(client, trade_date="2026-11-25", side="SELL", price=1550, product="MTF")
    j = client.get("/api/journal").json["data"]
    assert j["closed"][0]["product"] == "MTF" and j["summary"]["by_product"] == {"MTF": 500.0}
    # Edit the buy price; P&L is recalculated.
    edited = client.put(f"/api/journal/{buy['id']}", json={**buy, "price": 1540, "product": "MTF"})
    assert edited.json["data"]["price"] == 1540
    assert client.get("/api/journal").json["data"]["summary"]["realised_pnl"] == 100.0
    bad = client.put(f"/api/journal/{buy['id']}", json={**buy, "side": "HOLD"})
    assert bad.status_code == 400
    assert client.get("/api/journal").json["data"]["legs"][-1]["side"] == "BUY"  # unchanged
    client.delete(f"/api/journal/{buy['id']}")
    j = client.get("/api/journal").json["data"]
    assert j["open"][0]["direction"] == "SHORT"  # the sell is now unmatched


def test_journal_validation(client):
    r = client.post(
        "/api/journal", json={"symbol": "INFY", "side": "HOLD", "quantity": 1, "price": 1}
    )
    assert r.status_code == 400
    r = client.post(
        "/api/journal",
        json={"symbol": "INFY", "side": "BUY", "quantity": 1, "price": 1, "product": "CNC"},
    )
    assert r.status_code == 400


def test_old_journal_rows_are_migrated(tmp_path):
    from groww_claude.db import JournalTrade, init_db, make_engine

    url = f"sqlite:///{tmp_path / 'old.db'}"
    session = init_db(make_engine(url))
    with session.begin() as s:
        s.add(
            JournalTrade(
                trade_date=date(2026, 11, 20),
                symbol="NSE_INFY",
                side="BUY",
                quantity=10,
                entry_price=100,
                exit_price=105,
            )
        )
    app = create_app(make_broker(), url)
    j = app.test_client().get("/api/journal").json["data"]
    assert len(j["legs"]) == 2 and j["summary"]["realised_pnl"] == 50.0


# ----------------------------------------------------------------- settings / sqlite fallback
def test_settings_backends(tmp_path, monkeypatch):
    from groww_claude.config import load_settings

    monkeypatch.delenv("DATABASE_URL", raising=False)
    cfg = tmp_path / "config.toml"
    cfg.write_text('[database]\nbackend = "sqlite"\nsqlite_path = "x/y.db"\n')
    s = load_settings(cfg)
    assert s.database_urls() == [s.sqlite_url] and s.sqlite_url.endswith("x/y.db")
    cfg.write_text('[database]\nbackend = "auto"\n')
    assert len(load_settings(cfg).database_urls()) == 2
    monkeypatch.setenv("DATABASE_URL", "sqlite:///z.db")
    assert load_settings(cfg).database_urls() == ["sqlite:///z.db"]
    cfg.write_text('[database]\nbackend = "mysql"\n')
    with pytest.raises(ValueError):
        load_settings(cfg)


def test_auto_falls_back_to_sqlite(tmp_path):
    from groww_claude.services import Services

    svc = Services(make_broker())
    svc.db_urls = [
        "postgresql+psycopg://localhost:1/nope?connect_timeout=1",
        f"sqlite:///{tmp_path / 'fallback.db'}",
    ]
    svc.Session  # noqa: B018
    assert svc.db_label == "SQLite (fallback.db)"
    assert (tmp_path / "fallback.db").exists()


def test_import_watchlist_from_holdings(client):
    r = client.post("/api/watchlists/import-account", json={"what": "holdings"})
    assert r.json["data"]["name"] == "Groww holdings"
    assert r.json["data"]["symbols"] == ["NSE_INFY"]
    # Re-importing refreshes the same list rather than failing on the duplicate name.
    again = client.post("/api/watchlists/import-account", json={"what": "holdings"})
    assert again.status_code == 200
    r = client.post("/api/watchlists/import-account", json={"what": "positions"})
    assert r.status_code == 400 and "No positions" in r.json["error"]


# ----------------------------------------------------------------- rate limit
def test_rate_limiter_caps_calls_per_second():
    from groww_claude.broker import RateLimiter

    now = [0.0]
    slept = []

    def sleep(dt):
        slept.append(dt)
        now[0] += dt

    rl = RateLimiter(8, clock=lambda: now[0], sleep=sleep)
    for _ in range(8):
        rl.acquire()
    assert slept == []  # first 8 calls go straight through
    rl.acquire()  # 9th must wait for the window to roll
    assert now[0] == pytest.approx(1.05)
    for _ in range(7):
        rl.acquire()
    assert now[0] == pytest.approx(1.05)  # only 8 calls so far in the 2nd second


def test_broker_calls_go_through_limiter():
    broker = ReadOnlyGroww(lambda: Credentials("k", "s"), lambda c: FakeClient(), 8)
    calls = []
    broker.limiter.acquire = lambda: calls.append(1)
    broker.profile()
    broker.margins()
    assert len(calls) == 3  # token request + two API calls


def test_rate_limit_setting(tmp_path, monkeypatch):
    from groww_claude.config import load_settings

    monkeypatch.delenv("GROWW_RATE_LIMIT", raising=False)
    cfg = tmp_path / "config.toml"
    cfg.write_text("[groww]\nrate_limit_per_second = 3\n")
    assert load_settings(cfg).rate_limit_per_second == 3
    assert load_settings(tmp_path / "missing.toml").rate_limit_per_second == 8
    cfg.write_text("[groww]\nrate_limit_per_second = 0\n")
    with pytest.raises(ValueError):
        load_settings(cfg)


# ----------------------------------------------------------------- charges
def test_round_trip_charges_groww_intraday():
    from groww_claude.charges import ChargeRates, round_trip

    c = round_trip(ChargeRates(), "NSE_X", 122, 2456.5, 2460.0)
    assert c["brokerage"] == 40.0  # ₹20 cap on each leg
    assert c["stt"] == pytest.approx(300_120 * 0.00025, abs=0.01)  # sell side only
    assert c["stamp_duty"] == pytest.approx(299_693 * 0.00003, abs=0.01)  # buy side only
    assert c["gst"] == pytest.approx(
        0.18 * (c["brokerage"] + c["exchange"] + c["sebi"] + c["ipft"]), abs=0.02
    )
    assert c["total"] == pytest.approx(154.3, abs=0.2)


def test_small_order_uses_percentage_and_minimum_brokerage():
    from groww_claude.charges import ChargeRates, order_charges

    assert order_charges(ChargeRates(), 10_000, "BUY")["brokerage"] == pytest.approx(10.0)
    assert order_charges(ChargeRates(), 1_000, "BUY")["brokerage"] == pytest.approx(5.0)
    assert order_charges(ChargeRates(), 10_000, "BUY", "BSE")["ipft"] == 0


def test_charges_config(tmp_path):
    from groww_claude.config import load_settings

    cfg = tmp_path / "config.toml"
    cfg.write_text("[charges]\nbrokerage_max = 0\n")
    assert load_settings(cfg).charges.brokerage_max == 0
    cfg.write_text("[charges]\nbrokrage = 1\n")
    with pytest.raises(ValueError):
        load_settings(cfg)


def test_backtest_net_of_charges(client):
    body = {
        "strategy": "watchlist-sma-cross",
        "symbols": "RELIANCE",
        "start": "2026-11-02",
        "end": "2026-11-20",
        "source": "sample",
        "params": {},
    }
    gross = client.post("/api/backtest", json={**body, "include_charges": False}).json["data"]
    net = client.post("/api/backtest", json=body).json["data"]
    assert gross["summary"]["charges"] == 0 and not gross["charges_applied"]
    s = net["summary"]
    assert s["charges"] > 0 and net["charges_applied"]
    assert s["gross_pnl"] == pytest.approx(gross["summary"]["net_pnl"], abs=0.01)
    assert s["net_pnl"] == pytest.approx(s["gross_pnl"] - s["charges"], abs=0.05)
    t = net["trades"][0]
    assert t["pnl"] == pytest.approx(t["gross_pnl"] - t["charges"], abs=0.01)


class GrowwErr(Exception):
    def __init__(self, msg, code):
        super().__init__(msg)
        self.msg, self.code = msg, code


def _broker_with(client_cls, made=None, sleeps=None):
    def factory(creds):
        if made is not None:
            made.append(1)
        return client_cls()

    return ReadOnlyGroww(
        lambda: Credentials("k", "s"),
        factory,
        rate_limit_per_second=100,
        category_limits={},
        max_retries=3,
        retry_base_seconds=1.0,
        sleep=(sleeps.append if sleeps is not None else lambda s: None),
    )


def test_rate_limit_error_is_retried_with_backoff():
    calls, sleeps = [], []

    class Flaky(FakeClient):
        def get_user_profile(self, timeout=None):
            calls.append(1)
            if len(calls) <= 2:
                raise GrowwErr("Rate limit has breached for your request.", "GA_RATE")
            return {"ok": True}

    assert _broker_with(Flaky, sleeps=sleeps).profile() == {"ok": True}
    assert sleeps == [1.0, 2.0]


def test_rate_limit_gives_up_after_max_retries():
    class Always(FakeClient):
        def get_user_profile(self, timeout=None):
            raise GrowwErr("Rate limit has breached for your request.", "429")

    with pytest.raises(BrokerError, match="rate-limiting"):
        _broker_with(Always, sleeps=[]).profile()


def test_forbidden_does_not_burn_a_new_token():
    made = []

    class Forbidden(FakeClient):
        def get_user_profile(self, timeout=None):
            raise GrowwErr("Access forbidden for this request.", "403")

    with pytest.raises(BrokerError, match="forbidden"):
        _broker_with(Forbidden, made=made).profile()
    assert len(made) == 1  # only the initial login


def test_limiter_per_minute_window_and_pause():
    from groww_claude.broker import RateLimiter

    now = [0.0]

    def sleep(dt):
        now[0] += dt

    rl = RateLimiter(10, per_minute=12, clock=lambda: now[0], sleep=sleep)
    for _ in range(12):
        rl.acquire()
    assert now[0] == pytest.approx(1.05)  # 10 in the first second, 2 more after it
    rl.acquire()  # 13th has to wait for the minute window
    assert now[0] == pytest.approx(60.05)
    rl.pause(5)
    rl.acquire()
    assert now[0] == pytest.approx(65.05)


def test_api_limit_settings(tmp_path):
    from groww_claude.config import load_settings

    cfg = tmp_path / "config.toml"
    cfg.write_text("[groww.limits]\nhistorical = [1, 30]\n")
    s = load_settings(cfg)
    assert s.api_limits["historical"] == (1, 30)
    assert s.api_limits["non_trading"] == (20, 500)  # defaults kept
    cfg.write_text("[groww.limits]\nhistorical = [0, 30]\n")
    with pytest.raises(ValueError):
        load_settings(cfg)


# ----------------------------------------------------------------- SMA-volume cross
def sma_vol(**kw):
    cls = get_strategy("watchlist-sma-volume-cross")
    return cls({"sma_length": 3, "first_signal_time": "09:15", "volume_lookback": 3, **kw})


def vbars(rows, volumes):
    return bars(rows).assign(volume=volumes)


CROSS_UP = [(100, 101, 99, 100)] * 3 + [(99, 106, 98, 105)]


def test_volume_cross_buys_only_on_volume_surge():
    weak = sma_vol().compute(vbars(CROSS_UP, [100, 100, 100, 300]))  # 300 == sum, not greater
    assert weak["signal"].iloc[-1] == 0
    strong = sma_vol().compute(vbars(CROSS_UP, [100, 100, 100, 301]))
    assert strong["signal"].iloc[-1] == BUY
    # The plain SMA cross ignores volume.
    assert sma_cross().compute(vbars(CROSS_UP, [100, 100, 100, 1]))["signal"].iloc[-1] == BUY


def test_volume_cross_sell_unchanged():
    rows = [(100, 101, 99, 100)] * 3 + [(101, 102, 94, 95)]
    df = sma_vol().compute(vbars(rows, [100, 100, 100, 1]))
    assert df["signal"].iloc[-1] == SELL


def test_volume_cross_is_its_own_page(client):
    assert {"watchlist-sma-cross", "watchlist-sma-volume-cross"} <= {
        s.slug for s in all_strategies()
    }
    page = client.get("/strategies/watchlist-sma-volume-cross")
    assert page.status_code == 200 and b"Volume vs previous N candles" in page.data
    r = client.post(
        "/api/backtest",
        json={
            "strategy": "watchlist-sma-volume-cross",
            "symbols": "INFY",
            "start": "2026-11-02",
            "end": "2026-11-20",
            "source": "sample",
            "params": {},
        },
    )
    assert r.json["error"] is None


# ----------------------------------------------------------------- short-sell calls
def test_label_signals_long_only_view():
    from groww_claude.services import label_signals

    s = sma_cross(square_off_time="15:20")
    idx = pd.to_datetime(
        [
            "2026-11-19 10:00",
            "2026-11-19 11:00",
            "2026-11-19 12:00",
            "2026-11-20 09:30",
            "2026-11-20 10:00",
            "2026-11-20 15:25",
        ]
    )
    df = pd.DataFrame({"signal": [SELL, BUY, SELL, SELL, BUY, SELL]}, index=idx)
    # Day 1: sell with nothing open = short call; buy; sell = exit.
    # Day 2: positions don't carry over, so the first sell is a short call again;
    # a sell after square-off time is also a short call (the long was squared off).
    assert label_signals(df, s).tolist() == ["SHORT", "BUY", "SELL", "SHORT", "BUY", "SHORT"]


def test_short_calls_hidden_unless_requested(client):
    wid = client.get("/api/watchlists").json["data"][0]["id"]
    url = f"/api/strategies/watchlist-sma-cross/scan?watchlist={wid}&source=sample"
    off = client.get(url).json["data"]["alerts"]
    on = client.get(url + "&show_shorts=on").json["data"]["alerts"]
    assert all(a["signal"] in ("BUY", "EXIT") for a in off)
    assert any(a["signal"] == "SHORT" for a in on)
    assert len(on) > len(off)
    chart = "/api/strategies/watchlist-sma-cross/chart?symbol=RELIANCE&source=sample"
    assert "SHORT" not in {m["signal"] for m in client.get(chart).json["data"]["markers"]}


# ----------------------------------------------------------------- backtest short sells
def _sig_df(times, closes, signals):
    return pd.DataFrame({"close": closes, "signal": signals}, index=pd.to_datetime(times))


def test_shorts_ignored_by_default_and_traded_when_enabled():
    s = sma_cross(capital=1_000)
    df = _sig_df(
        ["2026-11-20 10:00", "2026-11-20 10:30", "2026-11-20 11:00", "2026-11-20 11:30"],
        [100.0, 95.0, 97.0, 99.0],
        [SELL, BUY, SELL, 0],
    )
    (long_only,) = simulate("NSE_X", df, s, date(2026, 11, 20))
    assert long_only.side == "LONG" and long_only.gross_pnl == 20  # 95 -> 97, qty 10

    short, long_ = simulate("NSE_X", df, s, date(2026, 11, 20), allow_short=True)
    assert (short.side, short.entry_price, short.exit_price) == ("SHORT", 100, 95)
    assert short.gross_pnl == 50 and short.exit_reason == "buy signal (cover)"
    assert short.return_pct == pytest.approx(5.0)
    assert long_.side == "LONG" and long_.gross_pnl == 20
    # The SELL that closed the long does not open a short (it's an exit call).
    assert len(simulate("NSE_X", df, s, date(2026, 11, 20), allow_short=True)) == 2


def test_short_squared_off_and_charged_as_sell_then_buy():
    from groww_claude.backtest import apply_charges
    from groww_claude.charges import ChargeRates

    s = sma_cross(capital=300_000, square_off_time="15:20")
    df = _sig_df(["2026-11-20 15:10", "2026-11-20 15:20"], [1000.0, 990.0], [SELL, 0])
    (t,) = simulate("NSE_X", df, s, date(2026, 11, 20), allow_short=True)
    assert t.side == "SHORT" and t.exit_reason == "square-off" and t.gross_pnl == 3000
    apply_charges([t], ChargeRates())
    # STT is on the sell leg, which for a short is the entry at 1000.
    assert t.charge_breakdown["stt"] == pytest.approx(300 * 1000 * 0.00025, abs=0.01)
    summary = summarize([t])
    assert summary["by_side"]["short"]["trades"] == 1
    assert summary["by_side"]["long"]["trades"] == 0


def test_backtest_api_include_shorts(client):
    body = {
        "strategy": "watchlist-sma-cross",
        "symbols": "RELIANCE",
        "start": "2026-11-02",
        "end": "2026-11-20",
        "source": "sample",
        "params": {},
    }
    off = client.post("/api/backtest", json=body).json["data"]
    on = client.post("/api/backtest", json={**body, "include_shorts": True}).json["data"]
    assert {t["side"] for t in off["trades"]} == {"LONG"} and not off["shorts_included"]
    assert "SHORT" in {t["side"] for t in on["trades"]} and on["shorts_included"]
    s = on["summary"]
    assert s["net_pnl"] == pytest.approx(
        s["by_side"]["long"]["net_pnl"] + s["by_side"]["short"]["net_pnl"], abs=0.05
    )


# ----------------------------------------------------------------- incremental downloads
class CountingSource:
    """Sample candles, but records every request."""

    name = "count"
    max_days_per_request = 30

    def __init__(self):
        from groww_claude.marketdata import SampleSource

        self.inner, self.calls = SampleSource(), []

    def fetch(self, symbol, start, end):
        self.calls.append((start, end))
        return self.inner.fetch(symbol, start, end)


def _store(tmp_path, clock, mode="incremental"):
    from groww_claude.db import init_db, make_engine
    from groww_claude.marketdata import CandleStore

    session = init_db(make_engine(f"sqlite:///{tmp_path / 'c.db'}"))
    src = CountingSource()
    return CandleStore(session, src, clock=lambda: clock[0], mode=mode), src


def test_incremental_downloads_only_missing_data(tmp_path):
    now = [datetime(2026, 11, 20, 18, 0)]
    store, src = _store(tmp_path, now)
    store.frame("NSE_X", date(2026, 11, 16), date(2026, 11, 18))
    assert len(src.calls) == 1
    store.frame("NSE_X", date(2026, 11, 16), date(2026, 11, 18))
    assert len(src.calls) == 1  # all cached, no API call
    df = store.frame("NSE_X", date(2026, 11, 12), date(2026, 11, 20))
    # Only 12-13 Nov and 19-20 Nov are requested; 16-18 Nov are never re-fetched.
    assert [(a.date(), b.date()) for a, b in src.calls[1:]] == [
        (date(2026, 11, 12), date(2026, 11, 13)),
        (date(2026, 11, 19), date(2026, 11, 20)),
    ]
    assert len(df) == 7 * 75


def test_today_resumes_after_last_stored_bar(tmp_path):
    now = [datetime(2026, 11, 20, 10, 2)]
    store, src = _store(tmp_path, now)
    df = store.frame("NSE_X", date(2026, 11, 20), date(2026, 11, 20))
    assert df.index[-1] == datetime(2026, 11, 20, 9, 55)  # last *closed* candle
    now[0] = datetime(2026, 11, 20, 10, 3)
    store.frame("NSE_X", date(2026, 11, 20), date(2026, 11, 20))
    assert len(src.calls) == 1  # no new candle has closed yet: no request
    now[0] = datetime(2026, 11, 20, 10, 31)
    df = store.frame("NSE_X", date(2026, 11, 20), date(2026, 11, 20))
    assert src.calls[-1][0] == datetime(2026, 11, 20, 10, 0)  # starts after the last bar
    assert df.index[-1] == datetime(2026, 11, 20, 10, 25) and len(df) == 15


def test_refresh_mode_redownloads(tmp_path):
    now = [datetime(2026, 11, 20, 18, 0)]
    store, src = _store(tmp_path, now, mode="refresh")
    store.frame("NSE_X", date(2026, 11, 16), date(2026, 11, 18))
    store.frame("NSE_X", date(2026, 11, 16), date(2026, 11, 18))
    assert len(src.calls) == 2


def test_cache_settings(tmp_path):
    from groww_claude.config import load_settings

    cfg = tmp_path / "config.toml"
    cfg.write_text('[data]\ncache_mode = "refresh"\nmax_days_per_request = 10\n')
    s = load_settings(cfg)
    assert (s.cache_mode, s.max_days_per_request) == ("refresh", 10)
    cfg.write_text('[data]\ncache_mode = "sometimes"\n')
    with pytest.raises(ValueError):
        load_settings(cfg)


def test_short_side_tickers_hidden_unless_requested(client):
    r = client.post(
        "/api/watchlists",
        json={"name": "Many", "symbols": "RELIANCE, INFY, TCS, HDFCBANK, SBIN, ITC, LT, AXISBANK"},
    )
    wid = r.json["data"]["id"]
    url = f"/api/strategies/watchlist-sma-cross/scan?watchlist={wid}&source=sample"
    off, on = client.get(url).json["data"], client.get(url + "&show_shorts=on").json["data"]
    assert len(on["tiles"]) == 8 and on["hidden_short"] == []
    assert all(t["side"] in ("BUY", "SELL") for t in off["tiles"])
    assert len(off["tiles"]) + len(off["hidden_short"]) == 8
    shorts_on = {t["symbol"] for t in on["tiles"] if t["side"] == "SHORT"}
    hidden = set(off["hidden_short"])
    assert hidden and hidden <= shorts_on  # sample data has some
    # Short-side tickers that had a buy alert today stay visible (alerts are never lost).
    kept = shorts_on - hidden
    alerted = {a["symbol"] for a in off["alerts"]}
    assert kept <= alerted
    assert {t["symbol"] for t in off["tiles"]} >= kept


def test_mtf_conversion_blocked_once_sold(client):
    buy = _leg(client)
    sell = _leg(client, side="SELL", price=1510)
    r = client.post(f"/api/journal/{buy['id']}/product", json={"product": "MTF"})
    assert r.status_code == 400 and "sold" in r.json["error"]
    assert (
        client.post(f"/api/journal/{sell['id']}/product", json={"product": "MTF"}).status_code
        == 400
    )
    partly = _leg(client, quantity=10)
    _leg(client, side="SELL", quantity=4, price=1510)
    ok = client.post(f"/api/journal/{partly['id']}/product", json={"product": "MTF"})
    assert ok.status_code == 200  # 6 shares still open


def test_tile_state_ignores_previous_days_calls():
    from types import SimpleNamespace

    from groww_claude.services import scan

    # Friday: price crosses down (a short call). Monday: gaps up above the SMA at 09:15,
    # before the first signal time, so there's no call today.
    fri = bars([(100, 101, 99, 100)] * 3 + [(101, 102, 94, 95)], start="2026-11-20 15:00")
    mon = bars([(110, 112, 109, 111), (111, 113, 110, 112)], start="2026-11-23 09:15")
    df = pd.concat([fri, mon])
    store = SimpleNamespace(
        clock=lambda: datetime(2026, 11, 23, 10, 0),
        frame=lambda *a: df,
        stats=SimpleNamespace(as_dict=dict, requests=0),
    )
    out = scan(store, sma_cross(first_signal_time="09:25"), ["NSE_X"], show_shorts=False)
    assert out["errors"] == {}, out
    assert out["tiles"][0]["side"] == "BUY" and out["hidden_short"] == []


# ----------------------------------------------------------------- taken / not taken
def test_trade_decisions_saved_and_shown_on_tiles(client):
    wid = client.get("/api/watchlists").json["data"][0]["id"]
    url = f"/api/strategies/watchlist-sma-cross/scan?watchlist={wid}&source=sample&show_shorts=on"
    tile = client.get(url).json["data"]["tiles"][0]
    assert tile["taken"] is None
    body = {"strategy": "watchlist-sma-cross", "symbol": tile["symbol"], **tile["decision_key"]}
    r = client.post("/api/decisions", json={**body, "taken": True})
    assert r.json["data"]["taken"] is True
    assert client.get(url).json["data"]["tiles"][0]["taken"] is True
    # Changing your mind updates the same row; null clears it.
    client.post("/api/decisions", json={**body, "taken": False})
    rows = client.get("/api/decisions?strategy=watchlist-sma-cross").json["data"]
    assert len(rows) == 1 and rows[0]["taken"] is False
    client.post("/api/decisions", json={**body, "taken": None})
    assert client.get("/api/decisions").json["data"] == []
    # Decisions are per strategy.
    other = url.replace("watchlist-sma-cross", "watchlist-sma-volume-cross")
    client.post("/api/decisions", json={**body, "taken": True})
    assert all(t["taken"] is None for t in client.get(other).json["data"]["tiles"])


def test_trade_decision_validation(client):
    bad = {"strategy": "nope", "symbol": "INFY", "taken": True}
    assert client.post("/api/decisions", json=bad).status_code == 400
    bad = {"strategy": "watchlist-sma-cross", "symbol": "INFY", "taken": "yes"}
    assert client.post("/api/decisions", json=bad).status_code == 400


# ----------------------------------------------------------------- extension points
def test_new_strategy_plugs_in_everywhere(client):
    """A strategy defined anywhere and registered gets a page, a nav link, scans and
    backtests without touching the web code."""
    from groww_claude.strategies import _REGISTRY, Param, Strategy, register

    @register
    class AlwaysBuyAt10(Strategy):
        slug = "test-always-buy"
        name = "Test always buy"
        description = "Buys at 10:00, sells at 11:00."
        params = [Param("capital", "Capital", 10_000, "float", 1)]

        def compute(self, bars):
            df = bars.copy()
            t = df.index.strftime("%H:%M")
            df["signal"] = (t == "10:00").astype(int) - (t == "11:00").astype(int)
            df["side"] = 1
            return df

    try:
        assert b"Test always buy" in client.get("/").data
        assert client.get("/strategies/test-always-buy").status_code == 200
        r = client.post(
            "/api/backtest",
            json={
                "strategy": "test-always-buy",
                "symbols": "INFY",
                "start": "2026-11-16",
                "end": "2026-11-20",
                "source": "sample",
                "params": {},
            },
        )
        assert r.json["data"]["summary"]["trades"] == 5
        assert {t["exit_time"][11:] for t in r.json["data"]["trades"]} == {"11:00"}
    finally:
        _REGISTRY.pop("test-always-buy")


def test_new_data_source_plugs_in(client):
    from groww_claude.marketdata import SOURCES, SampleSource, SourceSpec, register_source

    class Flat(SampleSource):
        name = "flat"

    register_source(SourceSpec("flat", "Flat test data", lambda _b: Flat()))
    try:
        assert b"Flat test data" in client.get("/backtest").data
        r = client.post(
            "/api/backtest",
            json={
                "strategy": "watchlist-sma-cross",
                "symbols": "INFY",
                "start": "2026-11-16",
                "end": "2026-11-20",
                "source": "flat",
                "params": {},
            },
        )
        assert r.json["error"] is None
        assert (
            client.post(
                "/api/backtest",
                json={
                    "strategy": "watchlist-sma-cross",
                    "symbols": "INFY",
                    "start": "2026-11-16",
                    "end": "2026-11-20",
                    "source": "nope",
                },
            ).status_code
            == 400
        )
    finally:
        SOURCES.pop("flat")


# ----------------------------------------------------------------- logging
def test_redaction_masks_secrets_and_tokens():
    from groww_claude.logging_setup import RedactSecrets

    r = RedactSecrets(["my-secret-value-123"])
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abcDEF123_-xyz"
    out = r.redact(f"key=my-secret-value-123 auth=Bearer {jwt} plain=NSE_RELIANCE ok")
    assert "my-secret-value-123" not in out and jwt not in out
    assert "NSE_RELIANCE ok" in out and "Bearer ***" in out


def test_logging_writes_file_and_redacts(tmp_path):
    import logging

    from groww_claude.logging_setup import LoggingSettings, configure_logging

    cfg = LoggingSettings.from_dict(
        {
            "level": "DEBUG",
            "console": False,
            "file": str(tmp_path / "app.log"),
            "levels": {"noisy": "ERROR"},
        },
        tmp_path,
    )
    configure_logging(cfg, secrets=["topsecretvalue"])
    try:
        logging.getLogger("groww_claude.test").info("token %s used", "topsecretvalue")
        logging.getLogger("noisy").warning("should be filtered by level")
        for h in logging.getLogger().handlers:
            h.flush()
        text = (tmp_path / "app.log").read_text()
        assert "token *** used" in text and "topsecretvalue" not in text
        assert "should be filtered" not in text
    finally:
        logging.config.dictConfig({"version": 1, "disable_existing_loggers": False})


def test_logging_settings_validation(tmp_path):
    from groww_claude.config import load_settings

    cfg = tmp_path / "config.toml"
    cfg.write_text('[logging]\nlevel = "LOUD"\n')
    with pytest.raises(ValueError):
        load_settings(cfg)
    cfg.write_text('[logging]\nfile = ""\n')
    assert load_settings(cfg).logging.file is None


def test_api_requests_and_backtests_are_logged(client, caplog):
    import logging

    caplog.set_level(logging.INFO)
    client.post(
        "/api/backtest",
        json={
            "strategy": "watchlist-sma-cross",
            "symbols": "INFY",
            "start": "2026-11-16",
            "end": "2026-11-20",
            "source": "sample",
            "params": {},
        },
    )
    text = caplog.text
    assert "Backtest watchlist-sma-cross done" in text
    assert "POST /api/backtest -> 200" in text
    assert "Downloaded" in text


# ----------------------------------------------------------------- paired alerts
def test_buy_and_exit_share_one_alert_with_pnl_and_charges():
    from groww_claude.charges import ChargeRates, round_trip
    from groww_claude.live import pair_alerts

    ev = [
        {"time": "2026-11-23 09:40", "signal": "BUY", "price": 1000.0, "quantity": 300},
        {"time": "2026-11-23 09:50", "signal": "BUY", "price": 1002.0, "quantity": 299},  # repeat
        {"time": "2026-11-23 10:30", "signal": "SELL", "price": 1010.0, "quantity": 297},
        {"time": "2026-11-23 11:00", "signal": "SHORT", "price": 1005.0, "quantity": 298},
        {"time": "2026-11-23 12:00", "signal": "BUY", "price": 1001.0, "quantity": 299},
    ]
    rates = ChargeRates()
    closed, short, still_open = pair_alerts("NSE_X", ev, 1004.0, rates)
    assert closed["signal"] == "EXIT" and closed["status"] == "closed"
    assert (closed["buy_time"], closed["exit_time"]) == ("2026-11-23 09:40", "2026-11-23 10:30")
    assert closed["gross_pnl"] == 3000.0  # (1010 - 1000) x 300
    expected = round_trip(rates, "NSE_X", 300, 1000.0, 1010.0)["total"]
    assert closed["charges"] == pytest.approx(expected, abs=0.01)
    assert closed["net_pnl"] == pytest.approx(3000.0 - expected, abs=0.01)
    assert short["signal"] == "SHORT"
    assert still_open["status"] == "open" and still_open["last_price"] == 1004.0
    assert still_open["gross_pnl"] == pytest.approx(3 * 299)


def test_scan_alerts_include_charges(client):
    wid = client.get("/api/watchlists").json["data"][0]["id"]
    url = f"/api/strategies/watchlist-sma-cross/scan?watchlist={wid}&source=sample"
    exits = [a for a in client.get(url).json["data"]["alerts"] if a["signal"] == "EXIT"]
    assert exits, "sample data should produce at least one buy followed by an exit"
    a = exits[0]
    assert a["charges"] > 0
    assert a["net_pnl"] == pytest.approx(a["gross_pnl"] - a["charges"], abs=0.01)


# ----------------------------------------------------------------- persistent alerts
def test_alerts_are_saved_with_uuid_and_never_deleted(app, client):
    import uuid

    from groww_claude.db import Alert

    wid = client.get("/api/watchlists").json["data"][0]["id"]
    base = f"/api/strategies/watchlist-sma-cross/scan?watchlist={wid}&source=sample"
    first = client.get(base).json["data"]["alerts"]
    assert first and all(uuid.UUID(a["id"]) for a in first)
    assert all(a["signal"] != "SHORT" for a in first)
    svc = app.extensions["services"]
    with svc.Session() as s:
        stored = s.query(Alert).count()
        kinds = {a.kind for a in s.query(Alert)}
    assert stored == len(first) and kinds == {"LONG"}

    # Shorts are only saved when the box is ticked; they are new rows.
    with_shorts = client.get(base + "&show_shorts=on").json["data"]["alerts"]
    assert any(a["signal"] == "SHORT" for a in with_shorts)
    with svc.Session() as s:
        assert s.query(Alert).filter_by(kind="SHORT").count() > 0
        total = s.query(Alert).count()

    # Changing a setting so the strategy no longer produces those alerts doesn't remove
    # them: they stay in the database and on the page.
    later = client.get(base + "&first_signal_time=15:00").json["data"]["alerts"]
    with svc.Session() as s:
        assert s.query(Alert).count() >= total
    assert {a["id"] for a in first} <= {a["id"] for a in later}


def test_completed_alert_is_closed_with_pnl(app, client):
    wid = client.get("/api/watchlists").json["data"][0]["id"]
    url = f"/api/strategies/watchlist-sma-cross/scan?watchlist={wid}&source=sample"
    alerts = client.get(url).json["data"]["alerts"]
    closed = [a for a in alerts if a["status"] == "closed"]
    assert closed
    a = closed[0]
    assert a["signal"] == "EXIT" and a["exit_price"] and a["charges"] > 0
    assert a["net_pnl"] == pytest.approx(a["gross_pnl"] - a["charges"], abs=0.01)
    # Same alert id on the next scan (updated in place, not duplicated).
    again = client.get(url).json["data"]["alerts"]
    assert sorted(x["id"] for x in again) == sorted(x["id"] for x in alerts)


def test_alert_sync_opens_then_closes_same_row():
    from groww_claude.alerts import for_day, sync
    from groww_claude.db import init_db, make_engine

    Session = init_db(make_engine("sqlite://"))
    day, now = date(2026, 11, 23), datetime(2026, 11, 23, 10, 0)
    buy = {
        "symbol": "NSE_X",
        "signal": "BUY",
        "status": "open",
        "time": "2026-11-23 09:40",
        "buy_time": "2026-11-23 09:40",
        "buy_price": 100.0,
        "quantity": 10,
        "price": 100.0,
    }
    with Session.begin() as s:
        sync(
            s,
            strategy="st",
            source="sample",
            day=day,
            computed=[buy],
            include_shorts=False,
            now=now,
        )
    closed = {
        **buy,
        "signal": "EXIT",
        "status": "closed",
        "time": "2026-11-23 10:30",
        "exit_time": "2026-11-23 10:30",
        "exit_price": 105.0,
        "gross_pnl": 50.0,
        "charges": 10.0,
        "net_pnl": 40.0,
    }
    with Session.begin() as s:
        sync(
            s,
            strategy="st",
            source="sample",
            day=day,
            computed=[closed],
            include_shorts=False,
            now=now,
        )
        # Computed list empty later (e.g. settings changed): nothing is removed.
        sync(s, strategy="st", source="sample", day=day, computed=[], include_shorts=False, now=now)
    with Session() as s:
        (row,) = for_day(
            s,
            strategy="st",
            source="sample",
            day=day,
            include_shorts=False,
            last_prices={},
            rates=None,
        )
    assert row["status"] == "closed" and row["net_pnl"] == 40.0 and row["exit_price"] == 105.0


@pytest.mark.parametrize("slug", [s.slug for s in all_strategies()])
def test_new_day_does_not_show_previous_day_tickers(app, client, slug):
    """Every strategy's live scan shows only today's session: on a new day, tickers with
    no candle yet today get no tile, and no signal/alert from the previous day shows."""
    services = app.extensions["services"]
    wid = client.get("/api/watchlists").json["data"][0]["id"]
    url = f"/api/strategies/{slug}/scan?watchlist={wid}&source=sample&show_shorts=1"

    friday = client.get(url).json["data"]  # clock: Fri 2026-11-20 15:45
    assert friday["as_of"] == "2026-11-20"
    assert friday["tiles"] or friday["hidden_short"]

    for clock in (datetime(2026, 11, 21, 12, 0), datetime(2026, 11, 23, 9, 10)):
        services.clock = lambda c=clock: c  # Saturday, then Monday before the first candle
        data = client.get(url).json["data"]
        assert data["as_of"] == clock.date().isoformat()
        assert data["tiles"] == [] and data["hidden_short"] == [] and data["alerts"] == []
        assert len(data["waiting"]) == 4 and data["notes"]

    services.clock = lambda: datetime(2026, 11, 23, 9, 40)  # Monday, candles from today
    data = client.get(url).json["data"]
    assert data["as_of"] == "2026-11-23" and data["waiting"] == []
    assert len(data["tiles"]) + len(data["hidden_short"]) == 4
    for t in data["tiles"]:
        assert t["bar_time"].startswith("2026-11-23")
        assert t["last_signal"] is None or t["last_signal"]["time"].startswith("2026-11-23")
        assert t["decision_key"]["trade_date"] == "2026-11-23"
    assert all(a["time"].startswith("2026-11-23") for a in data["alerts"])
