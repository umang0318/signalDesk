"""SignalDesk side of the prediction agent: building its input, and the page/API that talk
to the agent process (faked here; the agent package has its own tests)."""

from datetime import datetime

import pytest
from prediction_agent.client import AgentUnavailable
from prediction_agent.contract import PredictionInput, PredictionJob
from test_app import make_broker

from groww_claude.app import create_app
from groww_claude.forecast import all_models
from groww_claude.prediction import build_input
from groww_claude.web import prediction as web_prediction

NOW = datetime(2026, 11, 20, 15, 45)


@pytest.fixture
def app(tmp_path):
    app = create_app(make_broker(), f"sqlite:///{tmp_path / 't.db'}", tmp_path / "none.json")
    app.extensions["services"].clock = lambda: NOW
    return app


class FakeClient:
    def __init__(self):
        self.sent: list[PredictionInput] = []
        self.jobs: dict[str, PredictionJob] = {}

    def submit(self, data):
        self.sent.append(data)
        job = PredictionJob(
            request_id=data.request_id, symbols=[i.symbol for i in data.instruments]
        )
        self.jobs[job.id] = job
        return job

    def get(self, job_id):
        if job_id not in self.jobs:
            raise AgentUnavailable("No such prediction job")
        return self.jobs[job_id]

    def recent(self, limit=10):
        return list(self.jobs.values())[:limit]

    def health(self):
        raise AgentUnavailable("The prediction agent isn't running at http://127.0.0.1:5051")


@pytest.fixture
def fake(monkeypatch):
    c = FakeClient()
    monkeypatch.setattr(web_prediction, "client", lambda: c)
    return c


def test_build_input_from_sample_candles(app):
    store = app.extensions["services"].store("sample")
    data, skipped = build_input(
        store,
        ["NSE_RELIANCE", "NSE_INFY"],
        now=NOW,
        window=10,
        test_days=5,
        context_symbols=["NSE_NIFTY"],
        web_search=True,
        notes="hello",
    )
    assert skipped == {}
    assert [i.symbol for i in data.instruments] == ["NSE_RELIANCE", "NSE_INFY"]
    inst = data.instruments[0]
    assert inst.last.date == NOW.date()  # today closed at 15:30
    assert inst.target_date and inst.target_date > NOW.date()
    assert {b.model for b in inst.baselines} == {m.slug for m in all_models()}
    assert inst.intraday and inst.intraday[-1].ts.date() == NOW.date()
    assert [c.symbol for c in data.context] == ["NSE_NIFTY"] and not data.context[0].baselines
    assert data.options.web_search and data.options.notes == "hello"
    # what crosses the process boundary survives a JSON round trip
    assert PredictionInput.model_validate_json(data.model_dump_json()) == data


def test_build_input_skips_tickers_without_data(app, monkeypatch):
    store = app.extensions["services"].store("sample")
    real = store.frame
    monkeypatch.setattr(
        store, "frame", lambda s, a, b: real(s, a, b).iloc[:0] if s == "NSE_INFY" else real(s, a, b)
    )
    data, skipped = build_input(store, ["NSE_RELIANCE", "NSE_INFY"], now=NOW, window=10)
    assert [i.symbol for i in data.instruments] == ["NSE_RELIANCE"]
    assert "Not enough" in skipped["NSE_INFY"]
    with pytest.raises(ValueError, match="at most 25"):
        build_input(store, [f"NSE_X{i}" for i in range(26)], now=NOW)


def test_api_submits_to_agent_and_polls(app, fake):
    c = app.test_client()
    r = c.post(
        "/api/prediction-agent/jobs",
        json={
            "source": "sample",
            "symbols": "reliance, infy",
            "web_search": True,
            "params": {"window_days": 10, "test_days": 5},
        },
    ).get_json()
    assert r["error"] is None
    job = r["data"]["job"]
    assert job["symbols"] == ["NSE_RELIANCE", "NSE_INFY"] and job["status"] == "queued"
    assert fake.sent[0].options.web_search
    got = c.get(f"/api/prediction-agent/jobs/{job['id']}").get_json()
    assert got["data"]["id"] == job["id"]
    assert c.get("/api/prediction-agent/jobs/nope").status_code == 404
    assert len(c.get("/api/prediction-agent/jobs").get_json()["data"]) == 1


def test_api_when_agent_is_down(app, fake):
    c = app.test_client()
    r = c.get("/api/prediction-agent/health")
    assert r.status_code == 503 and "isn't running" in r.get_json()["error"]

    def down(data):
        raise AgentUnavailable("The prediction agent isn't running")

    fake.submit = down
    r = c.post("/api/prediction-agent/jobs", json={"source": "sample", "symbols": "INFY"})
    assert r.status_code == 503


def test_api_validates_symbols(app, fake):
    r = app.test_client().post("/api/prediction-agent/jobs", json={"symbols": "bad sym!"})
    assert r.status_code == 400


def test_page_renders_with_sidebar_link(app):
    html = app.test_client().get("/prediction-agent").get_data(as_text=True)
    assert "Prediction agent" in html and "Ask the agent" in html
    assert 'href="/prediction-agent"' in app.test_client().get("/").get_data(as_text=True)
