"""Compare strategies: set logic, API (latest session + date range) and the page."""

from datetime import datetime

import pytest
from test_app import make_broker

from groww_claude.app import create_app
from groww_claude.compare import compare_reports, make_runs
from groww_claude.strategies import all_strategies, get_strategy


@pytest.fixture
def app(tmp_path):
    app = create_app(make_broker(), f"sqlite:///{tmp_path / 'test.db'}", tmp_path / "none.json")
    app.extensions["services"].clock = lambda: datetime(2026, 11, 20, 15, 45)
    return app


@pytest.fixture
def client(app):
    return app.test_client()


def test_compare_reports_union_intersection_and_only():
    r = compare_reports(
        {
            "a": {"INFY": {"x": 1}, "TCS": {}, "SBIN": {}},
            "b": {"TCS": {}, "SBIN": {}, "HDFC": {}},
            "c": {"SBIN": {}, "ITC": {}},
        }
    )
    assert r["union"] == ["HDFC", "INFY", "ITC", "SBIN", "TCS"]
    assert r["intersection"] == ["SBIN"]
    assert r["only"] == {"a": ["INFY"], "b": ["HDFC"], "c": ["ITC"]}
    assert r["missing"]["c"] == ["HDFC", "INFY", "TCS"]
    assert r["counts"] == {"a": 3, "b": 3, "c": 2}
    assert (
        r["overlap"]["a"]["b"] == 2 and r["overlap"]["a"]["c"] == 1 and r["overlap"]["c"]["c"] == 2
    )
    # Matrix: most-reported first, details kept per strategy.
    assert [m["symbol"] for m in r["matrix"]][:2] == ["SBIN", "TCS"]
    infy = next(m for m in r["matrix"] if m["symbol"] == "INFY")
    assert infy == {"symbol": "INFY", "count": 1, "by": {"a": {"x": 1}}}


def test_compare_reports_edge_cases():
    empty = compare_reports({})
    assert empty["union"] == [] and empty["intersection"] == []
    one = compare_reports({"a": {"INFY": {}}})
    assert one["intersection"] == ["INFY"] and one["only"] == {"a": ["INFY"]}
    none = compare_reports({"a": {}, "b": {"TCS": {}}})
    assert (
        none["intersection"] == []
        and none["only"]["b"] == ["TCS"]
        and none["missing"]["a"] == ["TCS"]
    )


def test_copies_of_a_strategy_get_unique_keys():
    cls = get_strategy("watchlist-sma-cross")
    runs = make_runs([cls({"sma_length": 20}), cls({"sma_length": 50})])
    assert [r.key for r in runs] == ["watchlist-sma-cross", "watchlist-sma-cross#2"]
    assert runs[1].label == f"{cls.name} (2)"


def _scan_symbols(client, slug, wid, extra=""):
    data = client.get(f"/api/strategies/{slug}/scan?watchlist={wid}&source=sample{extra}").json
    return {a["symbol"] for a in data["data"]["alerts"] if a["signal"] != "SHORT"}


def test_compare_latest_session_matches_each_strategys_scan(app, client):
    from groww_claude.db import Alert

    wid = client.get("/api/watchlists").json["data"][0]["id"]
    body = {
        "watchlist": wid,
        "source": "sample",
        "mode": "session",
        "runs": [
            {"strategy": "watchlist-sma-cross", "params": {"sma_length": "20"}},
            {"strategy": "watchlist-sma-cross", "params": {"sma_length": "10"}},
            {"strategy": "watchlist-sma-volume-cross", "params": {}},
        ],
    }
    r = client.post("/api/compare", json=body)
    assert r.json["error"] is None, r.json["error"]
    d = r.json["data"]
    # Comparing is analysis only: nothing is written to the alerts table.
    with app.extensions["services"].Session() as s:
        assert s.query(Alert).count() == 0
    keys = [run["key"] for run in d["runs"]]
    assert keys == ["watchlist-sma-cross", "watchlist-sma-cross#2", "watchlist-sma-volume-cross"]
    assert d["symbols_scanned"] == 4 and d["mode"] == "session"
    assert d["runs"][1]["settings"]["sma_length"] == 10

    expected = {
        keys[0]: _scan_symbols(client, "watchlist-sma-cross", wid, "&sma_length=20"),
        keys[1]: _scan_symbols(client, "watchlist-sma-cross", wid, "&sma_length=10"),
        keys[2]: _scan_symbols(client, "watchlist-sma-volume-cross", wid),
    }
    assert set(d["union"]) == set().union(*expected.values())
    assert set(d["intersection"]) == set.intersection(*expected.values())
    for k, syms in expected.items():
        assert d["counts"][k] == len(syms)
        others = set().union(*(v for o, v in expected.items() if o != k))
        assert set(d["only"][k]) == syms - others
    for row in d["matrix"]:
        for info in row["by"].values():
            assert info["signal"] in {"BUY", "EXIT"} and info["calls"] >= 1


def test_compare_date_range_uses_backtest_trades(client):
    body = {
        "symbols": "RELIANCE, INFY",
        "source": "sample",
        "mode": "range",
        "start": "2026-11-02",
        "end": "2026-11-20",
        "runs": [
            {"strategy": "watchlist-sma-cross", "params": {"sma_length": "20"}},
            {"strategy": "vwap-reins", "params": {}},
        ],
    }
    d = client.post("/api/compare", json=body).json["data"]
    bt = client.post(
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
    traded = {p["symbol"] for p in bt["per_symbol"] if p["trades"]}
    assert d["counts"]["watchlist-sma-cross"] == len(traded)
    sma = d["runs"][0]
    assert sma["trades"] == bt["summary"]["trades"] and sma["net_pnl"] == bt["summary"]["net_pnl"]
    for row in d["matrix"]:
        if "watchlist-sma-cross" in row["by"]:
            assert row["by"]["watchlist-sma-cross"]["trades"] > 0


def test_compare_validation(client):
    base = {"symbols": "INFY", "source": "sample"}
    assert "at least one" in client.post("/api/compare", json=base).json["error"]
    runs = [{"strategy": "watchlist-sma-cross"}] * 11
    assert "at most" in client.post("/api/compare", json={**base, "runs": runs}).json["error"]
    one = [{"strategy": "watchlist-sma-cross", "params": {}}]
    r = client.post("/api/compare", json={**base, "runs": one, "mode": "range"})
    assert r.status_code == 400 and "date range" in r.json["error"]
    r = client.post("/api/compare", json={**base, "runs": one, "mode": "weekly"})
    assert "Mode" in r.json["error"]
    bad = [{"strategy": "watchlist-sma-cross", "params": {"sma_length": "1"}}]
    assert "at least" in client.post("/api/compare", json={**base, "runs": bad}).json["error"]
    assert (
        client.post("/api/compare", json={**base, "runs": [{"strategy": "nope"}]}).status_code
        == 404
    )


def test_compare_page_lists_every_strategy(client):
    html = client.get("/compare").data.decode()
    assert 'href="/compare"' in html  # sidebar link, under Strategies
    for cls in all_strategies():
        assert f'data-slug="{cls.slug}"' in html
        for p in cls.params:
            assert f'name="{p.name}"' in html


def test_new_strategy_shows_up_in_compare(client):
    from groww_claude.strategies import _REGISTRY, Param, Strategy, register

    @register
    class BuyAt10(Strategy):
        slug = "test-compare-buy"
        name = "Test compare buy"
        description = "Buys at 10:00 every day."
        params = [Param("capital", "Capital", 10_000, "float", 1)]

        def compute(self, bars):
            df = bars.copy()
            df["signal"] = (df.index.strftime("%H:%M") == "10:00").astype(int)
            df["side"] = 1
            return df

    try:
        assert b'data-slug="test-compare-buy"' in client.get("/compare").data
        body = {
            "symbols": "INFY, TCS",
            "source": "sample",
            "runs": [{"strategy": "test-compare-buy"}, {"strategy": "watchlist-sma-cross"}],
        }
        d = client.post("/api/compare", json=body).json["data"]
        both = {"NSE_INFY", "NSE_TCS"}
        sma = set(d["union"]) - set(d["only"]["test-compare-buy"])
        assert d["counts"]["test-compare-buy"] == 2  # buys every ticker at 10:00
        assert set(d["union"]) == both
        assert set(d["intersection"]) == sma & both
        assert d["only"]["watchlist-sma-cross"] == []
    finally:
        _REGISTRY.pop("test-compare-buy")
