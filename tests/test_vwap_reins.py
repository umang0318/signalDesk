"""VWAP Reins strategy and the reusable intraday pieces it is built from."""

from datetime import date, datetime

import pandas as pd
import pytest
from test_app import make_broker

from groww_claude.app import create_app
from groww_claude.backtest import Trade, simulate
from groww_claude.portfolio import cap_daily_loss_events, cap_daily_loss_trades
from groww_claude.strategies import BUY, SELL, get_strategy
from groww_claude.strategies.intraday import indicators as ind
from groww_claude.strategies.intraday.exits import stop_price
from groww_claude.strategies.intraday.risk import RiskLimits

# A rally above VWAP, a dip that touches VWAP and holds, then a green candle that
# closes above the previous high (09:45) and runs to the target.
PULLBACK = [
    (100, 101, 99.9, 100.8),
    (100.8, 101.5, 100.6, 101.3),
    (101.3, 102, 101.1, 101.8),
    (101.8, 102.2, 101.5, 101.9),
    (101.9, 101.95, 101.0, 101.35),
    (101.2, 101.5, 100.9, 101.4),
    (101.4, 101.9, 101.3, 101.8),  # 09:45 trigger
]


def frame(rows, start="2026-11-20 09:15", volume=1000.0):
    idx = pd.date_range(start, periods=len(rows), freq="5min")
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)
    return df.assign(volume=volume)


def reins(**kw):
    """Universe and index filters off, so only the entry/exit logic is under test."""
    base = {"min_turnover_cr": 0, "min_rvol": 0, "index_rule": "off", "first_entry_time": "09:15"}
    return get_strategy("vwap-reins")({**base, **kw})


def flat(n, price=101.8):
    return [(price, price + 0.05, price - 0.05, price)] * n


# ----------------------------------------------------------------- indicators
def test_session_vwap_restarts_each_day_and_handles_no_volume():
    df = pd.concat([frame([(10, 12, 8, 10)] * 2, "2026-11-19 15:20"), frame([(20, 21, 19, 20)])])
    vwap = ind.session_vwap(df)
    assert vwap.iloc[-1] == pytest.approx(20)  # new day: only today's bar
    idx = frame([(10, 10, 10, 10), (20, 20, 20, 20)], volume=0.0)  # an index: no volume
    assert ind.session_vwap(idx).tolist() == [10, 15]


def test_relative_volume_vs_same_time_of_day():
    days = [frame(flat(3), f"2026-11-{d} 09:15", volume=100.0) for d in (17, 18, 19)]
    today = frame(flat(3), "2026-11-20 09:15", volume=200.0)
    rvol = ind.relative_volume(pd.concat([*days, today]), 3)
    assert rvol.iloc[-1] == pytest.approx(2.0)
    assert rvol.iloc[:3].isna().all()  # not enough history yet


def test_opening_range_known_only_after_it_ends():
    o = ind.opening_range(frame([(1, 5, 1, 2), (2, 6, 1, 3), (3, 4, 2, 3), (3, 7, 3, 7)]), 15)
    assert o["or_high"].isna().sum() == 3 and o["or_high"].iloc[-1] == 6


# ----------------------------------------------------------------- entry + exits
def test_target_is_twice_the_stop_distance_by_default():
    s = reins()
    assert (s.settings["target_mode"], s.settings["target_rr"]) == ("rr", 2.0)
    df = s.compute(frame([*PULLBACK, (101.8, 102.2, 101.7, 102.1), (102.1, 102.4, 102.0, 102.3)]))
    buy = df.iloc[6]
    # Stop 101.55 is 0.25 below the 101.80 entry, so the target is 2 x 0.25 above it.
    assert (buy["stop"], buy["target"]) == (101.55, 102.30)
    assert df["signal"].iloc[7] == 0  # 102.2 high: not there yet
    assert (df["exit_reason"].iloc[-1], df["exit_price"].iloc[-1]) == ("target", 102.30)


def test_target_multiple_is_configurable_and_follows_the_stop():
    # Wide stop cap: the stop sits at the pullback low (100.90), 0.90 below the entry.
    df = reins(stop_cap_bp=200, target_rr=1.5).compute(frame(PULLBACK))
    assert (df["stop"].iloc[6], df["target"].iloc[6]) == (100.90, 103.15)  # 101.80 + 1.5 x 0.90


def test_vwap_pullback_entry_then_fixed_bp_target():
    df = reins(target_mode="bp").compute(frame([*PULLBACK, (101.8, 102.2, 101.7, 102.1)]))
    assert df["signal"].tolist() == [0, 0, 0, 0, 0, 0, BUY, SELL]
    buy = df.iloc[6]
    # Pullback low 100.9 is 88 bp away, so the stop is capped at 25 bp below 101.8.
    assert buy["stop"] == pytest.approx(101.55)
    assert buy["target"] == pytest.approx(102.0)  # 20 bp
    # Per-trade risk 1000 / 0.25 = 4000 shares, but the fill cap (₹3,00,000) allows 2946.
    assert buy["quantity"] == 2946
    assert (df["exit_reason"].iloc[-1], df["exit_price"].iloc[-1]) == ("target", 102.0)


def test_stop_and_loss_limit_sizing():
    df = reins(capital=10_000_000, max_loss_per_trade=500).compute(
        frame([*PULLBACK, (101.8, 101.85, 101.4, 101.5)])
    )
    assert df["quantity"].iloc[6] == 2000  # 500 / (101.8 - 101.55)
    assert (df["exit_reason"].iloc[-1], df["exit_price"].iloc[-1]) == ("stop", 101.55)


def test_stop_at_vwap_basis_and_gap_through_stop():
    df = reins(stop_basis="vwap").compute(frame([*PULLBACK, (101.0, 101.1, 100.8, 101.0)]))
    assert df["stop"].iloc[6] == pytest.approx(101.55)  # VWAP 101.37 is beyond the 25 bp cap
    assert df["exit_reason"].iloc[-1] == "stop (gap)" and df["exit_price"].iloc[-1] == 101.0
    assert stop_price(100, 99.9, 25) == 99.9  # within the cap: stop at the level itself
    assert stop_price(100, 99.99, 25) == 99.95  # never closer than 5 bp


def test_forced_square_off_at_1515():
    s = reins(target_rr=10)
    assert s.square_off().strftime("%H:%M") == "15:10"  # the candle that closes at 15:15
    rows = [*PULLBACK, *flat(80)]
    df = s.compute(frame(rows, start="2026-11-20 09:15"))
    sells = df[df["signal"] == SELL]
    assert len(sells) == 1
    assert sells.index[0].strftime("%H:%M") == "15:10"
    assert sells["exit_reason"].iloc[0] == "square-off 15:15"
    (t,) = simulate("NSE_X", df, s, date(2026, 11, 20))
    assert t.exit_reason == "square-off 15:15" and t.exit_time.strftime("%H:%M") == "15:10"


def test_no_entries_outside_entry_window():
    df = reins(first_entry_time="09:50").compute(frame(PULLBACK))
    assert (df["signal"] == 0).all()


def test_entries_per_stock_capped_and_no_reentry_after_loss():
    # Same setup three times in a day; every trade stops out.
    loser = (101.8, 101.85, 101.4, 101.5)
    day = [*PULLBACK, loser, *PULLBACK, loser, *PULLBACK, loser]
    no_reentry = reins().compute(frame(day))
    assert (no_reentry["signal"] == BUY).sum() == 1
    capped = reins(reenter_after_loss="yes", max_entries_per_stock=2).compute(frame(day))
    assert (capped["signal"] == BUY).sum() == 2


def test_never_adds_to_an_open_position():
    # The setup repeats while the first trade is still open (wide target and stop).
    df = reins(target_rr=10, stop_cap_bp=200).compute(frame([*PULLBACK, *PULLBACK[4:]]))
    assert (df["signal"] == BUY).sum() == 1


def test_orb_entry_needs_volume():
    rows = [(100, 101, 99.5, 100.5), (100.5, 100.9, 100, 100.4), (100.4, 100.8, 100.1, 100.6)]
    breakout = (100.6, 101.5, 100.5, 101.4)
    vols = [1000.0, 1000, 1000, 3000]
    df = frame([*rows, breakout]).assign(volume=vols)
    out = reins(entry="orb_volume").compute(df)
    assert out["signal"].iloc[-1] == BUY  # first close above the 15-minute high, 3x volume
    assert out["stop"].iloc[-1] == pytest.approx(101.15)  # breakout low is >25 bp away
    quiet = reins(entry="orb_volume").compute(df.assign(volume=1000.0))
    assert (quiet["signal"] == 0).all()


def test_universe_filters_block_illiquid_or_quiet_stocks():
    history = [frame(flat(7), f"2026-11-{d} 09:15", volume=100.0) for d in (17, 18, 19)]
    today = frame(PULLBACK, volume=100.0)
    bars = pd.concat([*history, today])
    quiet = reins(min_rvol=1.5, rvol_days=3).compute(bars)
    assert (quiet["signal"] == 0).all()  # relative volume is only 1.0
    busy = reins(min_rvol=1.5, rvol_days=3).compute(
        pd.concat([*history, today.assign(volume=200.0)])
    )
    assert busy["signal"].iloc[-1] == BUY
    illiquid = reins(min_turnover_cr=1, liquidity_days=3).compute(bars)
    assert (illiquid["signal"] == 0).all()  # ~₹71k a day, needs ₹1 crore


def test_index_filter():
    s = reins(index_rule="vwap_or_ema", index_ema=3)
    assert s.reference_symbols() == ["NSE_NIFTY"]
    falling = frame([(100 - i, 100 - i, 100 - i, 100 - i) for i in range(7)], volume=0.0)
    s.use_references({"NSE_NIFTY": falling})
    assert (s.compute(frame(PULLBACK))["signal"] == 0).all()
    rising = frame([(100 + i, 100 + i, 100 + i, 100 + i) for i in range(7)], volume=0.0)
    s.use_references({"NSE_NIFTY": rising})
    assert s.compute(frame(PULLBACK))["signal"].iloc[-1] == BUY
    s.use_references({})  # no index data: stay out
    assert (s.compute(frame(PULLBACK))["signal"] == 0).all()
    assert reins(index_rule="off").reference_symbols() == []


# ----------------------------------------------------------------- generic hooks
def test_simulate_uses_strategy_quantity_and_exit_price():
    s = reins(target_mode="bp")
    df = s.compute(frame([*PULLBACK, (101.8, 102.2, 101.7, 102.1)]))
    (t,) = simulate("NSE_X", df, s, date(2026, 11, 20))
    assert (t.quantity, t.entry_price, t.exit_price, t.exit_reason) == (
        2946,
        101.8,
        102.0,
        "target",
    )


def _trade(sym, entry, exit_, pnl):
    d = datetime(2026, 11, 20)
    t = Trade(sym, d.replace(hour=entry), 100, d.replace(hour=exit_), 100 + pnl, 1, "x")
    return t


def test_daily_loss_cap_on_trades():
    trades = [
        _trade("A", 9, 10, -2000),
        _trade("B", 10, 11, -1500),  # opened at 10:00, when realised loss was 2000 < 3000
        _trade("C", 12, 13, 500),  # realised -3500 by now: skipped
        _trade("A", 11, 12, 100),  # entered 11:00, B exits at 11:00: -3500, skipped
    ]
    kept, blocked = cap_daily_loss_trades(trades, 3000)
    assert [t.symbol for t in kept] == ["A", "B"]
    assert len(blocked) == 2
    assert cap_daily_loss_trades(trades, None)[0] == trades


def test_daily_loss_cap_on_live_events():
    ev = [
        {"symbol": "A", "time": "2026-11-20 09:30", "signal": "BUY", "price": 100, "quantity": 100},
        {"symbol": "A", "time": "2026-11-20 09:45", "signal": "SELL", "price": 70, "quantity": 100},
        {"symbol": "B", "time": "2026-11-20 10:00", "signal": "BUY", "price": 50, "quantity": 10},
        {"symbol": "B", "time": "2026-11-20 10:30", "signal": "SELL", "price": 55, "quantity": 10},
    ]
    kept, blocked = cap_daily_loss_events(ev, 3000)
    assert [e["symbol"] for e in kept] == ["A", "A"]
    assert blocked == {"B": "2026-11-20 10:00"}


def test_risk_limits_quantity():
    r = RiskLimits(1000, 50_000, 2, 0, False)
    assert r.quantity(100, 99.75) == 500  # 50,000 / 100 caps the 4,000 the risk allows
    assert r.quantity(100, 100) == 0


# ----------------------------------------------------------------- app
@pytest.fixture
def client(tmp_path):
    app = create_app(make_broker(), f"sqlite:///{tmp_path / 'test.db'}", tmp_path / "none.json")
    app.extensions["services"].clock = lambda: datetime(2026, 11, 20, 15, 45)
    return app.test_client()


def test_page_and_entry_dropdown(client):
    html = client.get("/strategies/vwap-reins").data
    assert b"VWAP Reins" in html
    assert b'<select name="entry"' in html and b"Opening-range break + volume" in html


@pytest.mark.parametrize("entry", ["vwap_pullback", "orb_volume"])
def test_backtest_and_scan_on_sample_data(client, entry):
    r = client.post(
        "/api/backtest",
        json={
            "strategy": "vwap-reins",
            "symbols": "RELIANCE, INFY, TCS, SBIN, ITC",
            "start": "2026-10-01",
            "end": "2026-11-20",
            "source": "sample",
            "params": {"entry": entry},
        },
    ).json
    assert r["error"] is None
    trades = r["data"]["trades"]
    assert trades and all(t["side"] == "LONG" for t in trades)
    assert {t["exit_reason"].split(" ")[0] for t in trades} <= {"target", "stop", "square-off"}
    assert all(t["exit_time"][11:] <= "15:10" for t in trades)
    # Stops are capped at 25 bp and targets are 2x the stop distance.
    assert all(abs(t["return_pct"]) <= 0.51 or "square" in t["exit_reason"] for t in trades)
    wid = client.get("/api/watchlists").json["data"][0]["id"]
    scan = client.get(
        f"/api/strategies/vwap-reins/scan?watchlist={wid}&source=sample&entry={entry}"
    ).json
    assert scan["error"] is None and "notes" in scan["data"]
    chart = client.get("/api/strategies/vwap-reins/chart?symbol=INFY&source=sample").json
    assert "vwap" in chart["data"]["lines"]


def test_bad_entry_rejected(client):
    r = client.post(
        "/api/backtest",
        json={
            "strategy": "vwap-reins",
            "symbols": "INFY",
            "start": "2026-11-02",
            "end": "2026-11-20",
            "source": "sample",
            "params": {"entry": "nope"},
        },
    )
    assert r.status_code == 400 and "must be one of" in r.json["error"]


def test_config_sets_default_entry(tmp_path, monkeypatch, client):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[app]\ndata_source = "sample"\n[strategies."vwap-reins"]\nentry = "orb_volume"\n'
    )
    monkeypatch.setenv("GROWW_CONFIG", str(cfg))
    html = client.get("/strategies/vwap-reins").data.decode()
    assert '<option value="orb_volume" selected>' in html
    cls = get_strategy("vwap-reins")
    assert cls.from_form({}, {"entry": "orb_volume"}).settings["entry"] == "orb_volume"
    assert (
        cls.from_form({"entry": "vwap_pullback"}, {"entry": "orb_volume"}).settings["entry"]
        == "vwap_pullback"
    )


def test_chart_shows_where_to_buy_and_sell(client):
    data = client.get(
        "/api/strategies/vwap-reins/chart?symbol=SBIN&source=sample&start=2026-10-01&end=2026-11-20"
    ).json["data"]
    assert data["trades"], "sample data should produce at least one trade"
    t = data["trades"][0]
    assert t["stop"] < t["entry_price"] < t["target"]
    assert t["exit_time"] > t["entry_time"] and t["reason"]
    buys = [m for m in data["markers"] if m["signal"] == "BUY"]
    sells = [m for m in data["markers"] if m["signal"] == "SELL"]
    assert buys[0]["price"] == t["entry_price"]
    assert sells[0]["price"] == t["exit_price"] and sells[0]["reason"] == t["reason"]


def test_chart_trades_for_strategy_without_stops(client):
    data = client.get(
        "/api/strategies/watchlist-sma-cross/chart?symbol=INFY&source=sample&start=2026-11-17"
    ).json["data"]
    assert data["trades"]
    assert all(t["stop"] is None and t["entry_price"] > 0 for t in data["trades"])
    closed = [t for t in data["trades"] if not t["open"]]
    assert all(t["reason"] in ("sell signal", "square-off") for t in closed)
