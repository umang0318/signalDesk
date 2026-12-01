"""Opt-in trace mode (groww_claude.trace): off by default, one tagged tree per request."""

import logging
import re
from datetime import datetime

import pytest

from groww_claude import trace
from groww_claude.app import create_app
from groww_claude.broker import ReadOnlyGroww
from groww_claude.config import Credentials, load_settings

SECRET_KEY, SECRET = "key-value-123456", "secret-value-654321"


class FakeClient:
    def get_user_profile(self, timeout=None):
        return {"ucc": "X1"}


def make_app(tmp_path):
    broker = ReadOnlyGroww(lambda: Credentials(SECRET_KEY, SECRET), lambda c: FakeClient())
    app = create_app(broker, f"sqlite:///{tmp_path / 't.db'}", tmp_path / "none.json")
    app.extensions["services"].clock = lambda: datetime(2026, 11, 20, 15, 45)
    return app


@pytest.fixture
def traced(tmp_path, caplog):
    trace.configure(True)
    caplog.set_level(logging.INFO, logger="groww_claude.trace")
    try:
        yield make_app(tmp_path).test_client(), caplog
    finally:
        trace.configure(False)


def lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "groww_claude.trace"]


def test_off_by_default_logs_nothing(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="groww_claude.trace")
    client = make_app(tmp_path).test_client()
    assert client.get("/").status_code == 200
    assert lines(caplog) == []
    with trace.span("x") as sp:  # still usable, just silent
        sp["n"] = 1


def test_scan_request_is_one_tagged_tree(traced):
    client, caplog = traced
    wid = client.get("/api/watchlists").json["data"][0]["id"]
    caplog.clear()
    r = client.get(f"/api/strategies/watchlist-sma-cross/scan?watchlist={wid}&source=sample")
    assert r.status_code == 200
    out = lines(caplog)
    tags = {re.match(r"\[(req \d+)\]", line).group(1) for line in out}
    assert len(tags) == 1  # every line belongs to this request
    text = "\n".join(out)
    for stage in (
        "┌ GET /api/strategies/watchlist-sma-cross/scan endpoint=strategies.strategy_scan",
        "scan.plan strategy=watchlist-sma-cross",
        "┌ scan.symbol",
        "┌ cache.frame",
        "cache.status",
        "┌ cache.download source=sample",
        "┌ strategy.compute",
        "┌ signals.label",
        "┌ alerts.sync",
        "└ GET /api/strategies/watchlist-sma-cross/scan",
    ):
        assert stage in text, stage
    assert re.search(r"└ GET /api/strategies/\S+ [\d.]+ ms status=200", text)
    # Nested stages are indented under the request.
    assert any(line.split("] ", 1)[1].startswith("│ │ ┌ cache.frame") for line in out)


def test_page_render_and_broker_login_are_traced_without_secrets(traced):
    client, caplog = traced
    assert client.get("/").status_code == 200
    assert client.get("/api/profile").status_code == 200
    text = "\n".join(lines(caplog))
    assert "┌ render dashboard.html" in text
    assert "┌ db.connect" in text and "┌ db.first-connect" in text
    assert "┌ groww.login" in text
    assert "┌ groww.api get_user_profile [non_trading]" in text
    assert SECRET_KEY not in text and SECRET not in text


def test_errors_close_the_span(traced):
    _, caplog = traced
    with pytest.raises(ZeroDivisionError), trace.span("boom"):
        raise ZeroDivisionError
    assert any("└ boom" in line and "error=ZeroDivisionError" in line for line in lines(caplog))


def test_job_gets_its_own_root(traced):
    _, caplog = traced
    from groww_claude.jobs import JobRunner

    JobRunner(synchronous=True).submit("demo", lambda job: None, label="x")
    assert any(line.startswith("[job ") and "┌ job kind=demo" in line for line in lines(caplog))


def test_sql_trace_shows_statements(tmp_path, caplog):
    trace.configure(True, sql=True)
    caplog.set_level(logging.INFO, logger="groww_claude.trace")
    try:
        make_app(tmp_path).test_client().get("/api/watchlists")
    finally:
        trace.configure(False)
    assert any("sql" in line and "SELECT" in line for line in lines(caplog))


def test_settings_flag_and_env_override(tmp_path, monkeypatch):
    cfg = tmp_path / "c.toml"
    cfg.write_text("[debug]\ntrace = true\n")
    monkeypatch.delenv("GROWW_TRACE", raising=False)
    assert load_settings(cfg).trace is True
    assert load_settings(cfg).trace_sql is False
    monkeypatch.setenv("GROWW_TRACE", "0")
    assert load_settings(cfg).trace is False
    monkeypatch.setenv("GROWW_TRACE_SQL", "1")
    assert load_settings(tmp_path / "missing.toml").trace_sql is True
