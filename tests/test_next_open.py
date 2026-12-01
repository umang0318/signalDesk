from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from test_app import make_broker

from groww_claude.app import create_app
from groww_claude.forecast import all_models, get_model
from groww_claude.forecast.base import OpenModel
from groww_claude.forecast.features import FEATURES, daily_table
from groww_claude.forecast.service import closed_sessions, run_forecast
from groww_claude.forecast.walkforward import summarize, walk_forward


def session(day, open_, close, n=75, volume=1000.0):
    """n 5-minute bars from open_ to close in a straight line."""
    idx = pd.date_range(f"{day} 09:15", periods=n, freq="5min")
    px = np.linspace(open_, close, n + 1)
    return pd.DataFrame(
        {
            "open": px[:-1],
            "high": np.maximum(px[:-1], px[1:]) * 1.0005,
            "low": np.minimum(px[:-1], px[1:]) * 0.9995,
            "close": px[1:],
            "volume": volume,
        },
        index=idx,
    )


def weekdays(n, start=date(2026, 9, 1)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def build(gap_fn, n=50, start_price=100.0):
    """Sessions where each open = previous close x (1 + gap_fn(i, prev_session_return))."""
    frames, close, ret = [], start_price, 0.0
    for i, day in enumerate(weekdays(n)):
        open_ = close * (1 + gap_fn(i, ret)) if i else start_price
        ret = 0.004 * np.sin(i * 1.7)
        close = open_ * (1 + ret)
        frames.append(session(day, open_, close))
    return pd.concat(frames)


# ----------------------------------------------------------------------- features
def test_daily_table_gap_and_features():
    bars = pd.concat([session("2026-11-19", 100, 101), session("2026-11-20", 101.505, 102)])
    t = daily_table(bars)
    assert list(t.index) == [date(2026, 11, 19), date(2026, 11, 20)]
    assert t.loc[date(2026, 11, 19), "next_open"] == pytest.approx(101.505)
    assert t.loc[date(2026, 11, 19), "gap"] == pytest.approx(0.005)
    assert np.isnan(t.loc[date(2026, 11, 20), "gap"])
    assert t.loc[date(2026, 11, 20), "gap_in"] == pytest.approx(0.005)
    assert t.loc[date(2026, 11, 19), "ret_day"] == pytest.approx(0.01)
    assert set(FEATURES) <= set(t.columns)


def test_open_session_only_supplies_next_open():
    bars = pd.concat([session("2026-11-19", 100, 101), session("2026-11-20", 100.5, 100.7, n=20)])
    t = daily_table(bars, complete={date(2026, 11, 19)})
    assert list(t.index) == [date(2026, 11, 19)]
    assert t.iloc[0]["next_open"] == pytest.approx(100.5)


def test_closed_sessions_counts_today_only_after_close():
    bars = pd.concat([session("2026-11-19", 100, 101), session("2026-11-20", 101, 102, n=20)])
    assert closed_sessions(bars, datetime(2026, 11, 20, 11, 0)) == {date(2026, 11, 19)}
    assert date(2026, 11, 20) in closed_sessions(bars, datetime(2026, 11, 20, 15, 30))


def test_short_sessions_are_skipped():
    bars = pd.concat([session("2026-11-19", 100, 101), session("2026-11-20", 101, 102, n=5)])
    assert list(daily_table(bars).index) == [date(2026, 11, 19)]


# ------------------------------------------------------------------- walk-forward
class Spy(OpenModel):
    slug, name, description = "spy", "Spy", "records what it saw"

    def __post_init__(self):
        super().__post_init__()
        self.seen = []

    def predict(self, train, today):
        self.seen.append((train, today))
        return float(today["close"])


def test_walk_forward_never_sees_the_answer():
    t = daily_table(build(lambda i, r: 0.001))
    spy = Spy()
    rows = walk_forward(t, spy, window=10, test_days=20, tolerance_pct=0.05)
    assert len(rows) == 20
    for train, today in spy.seen:
        assert len(train) <= 10
        assert train.index.max() < today.name  # only earlier sessions...
        assert (train["next_date"] <= today.name).all()  # ...whose next open was known


def test_hits_and_ladder():
    t = daily_table(build(lambda i, r: 0.0008))  # every open 0.08% above the close
    rows = walk_forward(t, get_model("prev_close")(), 30, 15, 0.05)
    s = summarize(rows, 0.05)
    assert s["days"] == 15 and s["hits"] == 0 and s["hit_rate"] == 0
    assert s["ladder"]["0.1"] == 100.0
    assert s["mae_pct"] == pytest.approx(0.08, abs=0.001)
    assert s["bias_pct"] < 0  # predicted too low


def test_exact_open_is_a_hit():
    t = daily_table(build(lambda i, r: 0.0))
    s = summarize(walk_forward(t, get_model("prev_close")(), 30, 10, 0.05), 0.05)
    assert s["hit_rate"] == 100.0 and s["mae_pct"] == pytest.approx(0, abs=1e-6)


def test_median_gap_learns_a_constant_gap():
    t = daily_table(build(lambda i, r: 0.003))
    s = summarize(walk_forward(t, get_model("median_gap")(), 30, 10, 0.05), 0.05)
    assert s["hit_rate"] == 100.0


def test_ridge_beats_baseline_on_a_learnable_gap_and_not_on_noise():
    learnable = daily_table(build(lambda i, r: 0.8 * r))  # gap follows the session's return
    ridge = get_model("ridge_gap")({"ridge_lambda": 1.0})
    r_mae = summarize(walk_forward(learnable, ridge, 30, 15, 0.05), 0.05)["mae_pct"]
    b_mae = summarize(walk_forward(learnable, get_model("prev_close")(), 30, 15, 0.05), 0.05)[
        "mae_pct"
    ]
    assert r_mae < b_mae / 2

    rng = np.random.default_rng(1)
    noise = rng.normal(0, 0.006, 80)
    t = daily_table(build(lambda i, r: noise[i], n=80))
    s = summarize(walk_forward(t, get_model("ridge_gap")(), 30, 40, 0.05), 0.05)
    assert s["hit_rate"] < 20  # pure noise: no fake accuracy


def test_ridge_falls_back_and_clips():
    t = daily_table(build(lambda i, r: 0.002, n=8))
    today = t.iloc[-1]
    ridge = get_model("ridge_gap")()
    assert ridge.predict(t.iloc[:-1], today) == pytest.approx(today["close"] * 1.002)
    t = daily_table(build(lambda i, r: 0.001 + 0.0001 * (i % 3), n=40))
    p = ridge.predict(t.iloc[:-1], t.iloc[-1])
    gaps = t["gap"].dropna()
    close = t.iloc[-1]["close"]
    assert close * (1 + gaps.min()) - 1e-9 <= p <= close * (1 + gaps.max()) + 1e-9


def test_every_model_is_registered():
    slugs = [m.slug for m in all_models()]
    assert slugs[0] == "prev_close"
    assert {"prev_close", "vwap30", "median_gap", "ridge_gap"} <= set(slugs)


def test_run_forecast_rejects_bad_settings():
    with pytest.raises(ValueError, match="watchlist"):
        run_forecast(None, [], get_model("prev_close")())
    with pytest.raises(ValueError, match="Tolerance"):
        run_forecast(None, ["NSE_X"], get_model("prev_close")(), tolerance_pct=0)


# --------------------------------------------------------------------------- API
@pytest.fixture
def client(tmp_path):
    app = create_app(make_broker(), f"sqlite:///{tmp_path / 't.db'}", tmp_path / "none.json")
    app.extensions["services"].clock = lambda: datetime(2026, 11, 20, 15, 45)  # a Friday
    return app.test_client()


def post(client, **body):
    return client.post("/api/next-open", json={"source": "sample", **body})


def test_page_renders(client):
    html = client.get("/next-open").get_data(as_text=True)
    assert 'id="model"' in html and "ridge_gap" in html and "tolerance_pct" in html
    assert "Next-day open" in client.get("/").get_data(as_text=True)


def test_api_on_sample(client):
    r = post(client, symbols="RELIANCE, INFY", params={"test_days": 10, "model": "prev_close"})
    assert r.status_code == 200, r.json
    d = r.json["data"]
    assert d["tolerance_pct"] == 0.05 and d["window"] == 30
    assert [s["symbol"] for s in d["symbols"]] == ["NSE_RELIANCE", "NSE_INFY"]
    p = d["symbols"][0]
    assert p["as_of"] == "2026-11-20" and p["target_date"] == "2026-11-23"  # Fri -> Mon
    assert p["actual"] is None and p["predicted"] == p["last_close"]
    assert p["tolerance_low"] < p["predicted"] < p["tolerance_high"]
    assert len(p["rows"]) == 10 and p["train_days"] == 30
    assert d["overall"]["days"] == 20
    assert {c["slug"] for c in d["comparison"]} >= {"prev_close", "ridge_gap"}
    assert all(c["days"] == 20 for c in d["comparison"])
    assert "0.05" in d["ladder"] and d["verdict"]


def test_api_mid_session_uses_yesterday_and_shows_actual(client):
    client.application.extensions["services"].clock = lambda: datetime(2026, 11, 20, 11, 0)
    p = post(client, symbols="RELIANCE", params={"test_days": 5}).json["data"]["symbols"][0]
    assert p["as_of"] == "2026-11-19" and p["target_date"] == "2026-11-20"
    assert p["actual"] is not None and p["actual_error_pct"] is not None


def test_api_bad_model(client):
    r = post(client, symbols="RELIANCE", params={"model": "crystal_ball"})
    assert r.status_code == 400 and "must be one of" in r.json["error"]


def test_api_watchlist(client):
    wid = client.get("/api/watchlists").json["data"][0]["id"]
    r = post(client, watchlist=wid, params={"test_days": 3})
    assert r.status_code == 200 and r.json["data"]["symbols"]


def test_config_defaults(client, tmp_path, monkeypatch):
    cfg = tmp_path / "c.toml"
    cfg.write_text('[next_open]\nmodel = "median_gap"\ntolerance_pct = 0.25\ntest_days = 4\n')
    monkeypatch.setenv("GROWW_CONFIG", str(cfg))
    d = post(client, symbols="RELIANCE").json["data"]
    assert d["model"]["slug"] == "median_gap" and d["tolerance_pct"] == 0.25
    assert d["overall"]["days"] == 4 and "0.25" in d["ladder"]
    assert 'value="median_gap" selected' in client.get("/next-open").get_data(as_text=True)
