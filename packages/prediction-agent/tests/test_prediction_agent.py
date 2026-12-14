"""Tests for the standalone prediction agent. No model calls: a fake LlmBackend stands in
for Claude, and the HTTP server runs on a random local port."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import date, datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from pydantic import ValidationError

import prediction_agent
from prediction_agent.agent import PredictionAgent, PredictionError, check_calls, parse_answer
from prediction_agent.auth import (
    SubscriptionAuthError,
    require_subscription,
    scrub_env,
)
from prediction_agent.client import AgentClient, AgentUnavailable
from prediction_agent.config import AgentConfig, load_config
from prediction_agent.contract import (
    BaselineForecast,
    Candle,
    Direction,
    Instrument,
    LlmAnswer,
    LlmCall,
    PredictionInput,
    PredictionOptions,
    Session,
    Status,
)
from prediction_agent.llm import ClaudeBackend, LlmOutcome, input_schema, mcp_tools, tool_names
from prediction_agent.prompts import user_prompt
from prediction_agent.server import JobStore, make_handler
from prediction_agent.tools import TOOLS, ToolError, call, gap_stats, intraday, sessions

PKG = Path(prediction_agent.__file__).parent


# --------------------------------------------------------------------------- data
def make_sessions(n=12, start=100.0, gap=0.01):
    out, close, d = [], start, date(2026, 11, 2)
    for i in range(n):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        open_ = close * (1 + (gap if i % 2 else -gap / 2)) if i else start
        close = open_ * 1.002
        out.append(
            Session(
                date=d,
                open=open_,
                high=max(open_, close) * 1.01,
                low=min(open_, close) * 0.99,
                close=close,
                volume=1000,
            )
        )
        d += timedelta(days=1)
    return out


def make_input(symbols=("NSE_AAA", "NSE_BBB"), **opts) -> PredictionInput:
    insts = []
    for s in symbols:
        sess = make_sessions()
        last = sess[-1]
        insts.append(
            Instrument(
                symbol=s,
                sessions=sess,
                intraday=[
                    Candle(
                        ts=datetime(2026, 11, 17, 15, 25),
                        open=last.close,
                        high=last.close * 1.001,
                        low=last.close * 0.999,
                        close=last.close,
                        volume=10,
                    )
                ],
                baselines=[
                    BaselineForecast(model="prev_close", predicted=last.close, mae_pct=1.0),
                    BaselineForecast(model="ridge", predicted=last.close * 1.003, mae_pct=0.8),
                ],
            )
        )
    ctx = [Instrument(symbol="NSE_NIFTY", sessions=make_sessions(5, 20000))]
    return PredictionInput(instruments=insts, context=ctx, options=PredictionOptions(**opts))


def answer_for(data: PredictionInput, change=0.003, **over) -> dict:
    calls = []
    for inst in data.instruments:
        p = inst.last.close * (1 + change)
        calls.append(
            {
                "symbol": inst.symbol,
                "predicted_open": p,
                "range_low": p * 0.99,
                "range_high": p * 1.01,
                "direction": "up",
                "confidence": "low",
                "based_on": "ridge",
                "rationale": "Followed the best baseline.",
                "key_factors": ["ridge has the lowest error"],
                **over,
            }
        )
    return {"calls": calls, "summary": "Small gap up expected.", "caveats": ["No news"]}


class FakeBackend:
    def __init__(self, answer=None, text=None, error=None, raise_=None, tools=()):
        self.answer, self.text, self.error, self.raise_ = answer, text, error, raise_
        self.tools = tools
        self.seen: dict = {}
        self.last_api_key_source = "none"

    async def run(self, *, system_prompt, prompt, data, output_schema):
        self.seen = {"system": system_prompt, "prompt": prompt, "schema": output_schema}
        if self.raise_:
            raise self.raise_
        out = LlmOutcome(llm_model="fake", api_key_source="none", num_turns=1)
        for name, args in self.tools:
            out.tool_calls.append(name)
            call(data, name, args)
        out.structured = self.answer(data) if callable(self.answer) else self.answer
        out.text, out.error = self.text, self.error
        return out


def run(agent, data):
    return anyio.run(agent.predict, data)


# ------------------------------------------------------------------------ contract
def test_symbols_are_normalised_and_validated():
    inst = Instrument(symbol=" nse_infy ", sessions=make_sessions(2))
    assert inst.symbol == "NSE_INFY"
    with pytest.raises(ValidationError):
        Instrument(symbol="bad symbol!", sessions=make_sessions(2))


def test_sessions_must_be_ordered_unique_and_sane():
    s = make_sessions(3)
    with pytest.raises(ValidationError, match="oldest first"):
        Instrument(symbol="X", sessions=[s[1], s[0]])
    with pytest.raises(ValidationError, match="oldest first"):
        Instrument(symbol="X", sessions=[s[0], s[0]])
    with pytest.raises(ValidationError, match="low <= open"):
        Session(date=date(2026, 1, 1), open=10, high=9, low=8, close=9)
    with pytest.raises(ValidationError):
        Instrument(symbol="X", sessions=s[:1])  # need 2 sessions


def test_input_rejects_duplicates_and_extra_fields():
    data = make_input()
    with pytest.raises(ValidationError, match="only once"):
        PredictionInput(instruments=[*data.instruments, data.instruments[0]])
    raw = json.loads(data.model_dump_json())
    raw["surprise"] = 1
    with pytest.raises(ValidationError):
        PredictionInput.model_validate(raw)


def test_input_round_trips_as_json():
    data = make_input(web_search=True, notes="results tomorrow")
    again = PredictionInput.model_validate_json(data.model_dump_json())
    assert again == data


def test_llm_call_range_must_hold_prediction():
    with pytest.raises(ValidationError, match="range_low"):
        LlmCall(
            symbol="X",
            predicted_open=10,
            range_low=11,
            range_high=12,
            direction="up",
            confidence="low",
            rationale="",
        )


def test_llm_answer_schema_is_plain_json_schema():
    schema = LlmAnswer.model_json_schema()
    assert schema["type"] == "object" and "calls" in schema["required"]
    json.dumps(schema)


# --------------------------------------------------------------------------- tools
def test_tools_read_only_the_input():
    data = make_input()
    g = gap_stats(data, "nse_aaa")
    assert g["gaps"] == 11 and g["max_up_pct"] > 0 > g["max_down_pct"]
    assert len(sessions(data, "NSE_AAA", 3)["sessions"]) == 3
    assert sessions(data, "NSE_AAA", 3)["sessions"][-1]["gap_in_pct"] is not None
    assert len(intraday(data, "NSE_AAA")["candles"]) == 1
    assert sessions(data, "NSE_NIFTY", 2)["symbol"] == "NSE_NIFTY"  # context instrument
    with pytest.raises(ToolError, match="not in the input"):
        gap_stats(data, "NSE_ZZZ")
    with pytest.raises(ToolError, match="Unknown argument"):
        call(data, "sessions", {"symbol": "NSE_AAA", "evil": 1})
    with pytest.raises(ToolError, match="Unknown tool"):
        call(data, "bash", {})


def test_tool_schemas_mark_required_params():
    for _, _, params in TOOLS.values():
        schema = input_schema(params)
        assert schema["required"] == ["symbol"]


def test_mcp_tool_handlers_return_json_and_errors():
    data = make_input()
    calls: list[str] = []
    tools = {t.name: t for t in mcp_tools(data, calls)}
    assert set(tools) == set(TOOLS)
    ok = asyncio.run(tools["gap_stats"].handler({"symbol": "NSE_AAA"}))
    assert json.loads(ok["content"][0]["text"])["symbol"] == "NSE_AAA"
    bad = asyncio.run(tools["sessions"].handler({"symbol": "NOPE"}))
    assert bad["is_error"] and "not in the input" in bad["content"][0]["text"]
    assert calls == ["gap_stats(symbol=NSE_AAA)", "sessions(symbol=NOPE)"]


def test_prompt_contains_digest_but_not_whole_history():
    data = make_input(notes="RBI policy at 10:00")
    p = user_prompt(data)
    assert "NSE_AAA" in p and "RBI policy" in p and "disabled" in p
    assert "NSE_NIFTY" in p and '"baselines"' in p


# ---------------------------------------------------------------------------- auth
def test_scrub_env_drops_api_keys_but_keeps_oauth_token():
    env = {
        "ANTHROPIC_API_KEY": "sk-x",
        "ANTHROPIC_AUTH_TOKEN": "t",
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "CLAUDE_CODE_OAUTH_TOKEN": "oauth",
        "PATH": "/bin",
    }
    removed = scrub_env(env)
    assert set(removed) == {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK"}
    assert env == {"CLAUDE_CODE_OAUTH_TOKEN": "oauth", "PATH": "/bin"}


@pytest.mark.parametrize(
    "source", ["ANTHROPIC_API_KEY", "apiKeyHelper", "/login managed key", None]
)
def test_anything_but_the_subscription_login_is_refused(source):
    with pytest.raises(SubscriptionAuthError, match="subscription"):
        require_subscription(source)
    require_subscription("none")


def test_claude_options_isolate_the_session(tmp_path):
    cfg = AgentConfig(workdir=tmp_path / "w", model="sonnet")
    data = make_input()
    backend = ClaudeBackend(cfg)
    opts = backend.options("sys", {"type": "object"}, False, mcp_tools(data, []))
    assert opts.tools == []  # no built-in tools at all
    assert opts.setting_sources == []  # no ~/.claude settings / apiKeyHelper / hooks
    assert opts.strict_mcp_config and opts.permission_mode == "dontAsk"
    assert opts.allowed_tools == tool_names(False)
    assert all(t.startswith("mcp__data__") for t in opts.allowed_tools)
    assert opts.output_format == {"type": "json_schema", "schema": {"type": "object"}}
    assert opts.model == "sonnet" and (tmp_path / "w").is_dir()
    web = backend.options("sys", {}, True, mcp_tools(data, []))
    assert web.tools == ["WebSearch"] and "WebSearch" in web.allowed_tools


# -------------------------------------------------------------------------- config
def test_config_defaults_file_and_env(tmp_path, monkeypatch):
    monkeypatch.delenv("PREDICTION_AGENT_CONFIG", raising=False)
    monkeypatch.delenv("PREDICTION_AGENT_PORT", raising=False)
    monkeypatch.chdir(tmp_path)
    assert load_config().port == 5051
    f = tmp_path / "custom.toml"
    f.write_text(
        '[server]\nport = 6000\n[llm]\nmodel = "opus"\neffort = "high"\n'
        '[storage]\nlog_file = "logs/p.jsonl"\n'
    )
    cfg = load_config(f)
    assert (cfg.port, cfg.model, cfg.effort) == (6000, "opus", "high")
    assert cfg.log_file == tmp_path / "logs/p.jsonl"
    monkeypatch.setenv("PREDICTION_AGENT_PORT", "6001")
    monkeypatch.setenv("PREDICTION_AGENT_CONFIG", str(f))
    assert load_config().port == 6001


def test_config_refuses_public_host_and_bad_values(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('[server]\nhost = "0.0.0.0"\n')
    with pytest.raises(ValueError, match="local"):
        load_config(f)
    f.write_text('[llm]\neffort = "turbo"\n')
    with pytest.raises(ValueError, match="effort"):
        load_config(f)


def test_committed_config_loads():
    cfg = load_config(PKG.parents[1] / "config.toml")
    assert cfg.port == 5051 and cfg.effort == "medium" and cfg.trace is False
    assert cfg.log_file == PKG.parents[1] / "data/predictions.jsonl"
    assert cfg.logging.file == PKG.parents[1] / "logs/prediction-agent.log"


# --------------------------------------------------------------------------- agent
def test_predict_checks_and_merges_calls(tmp_path):
    data = make_input()
    backend = FakeBackend(answer=answer_for, tools=[("gap_stats", {"symbol": "NSE_AAA"})])
    out = run(PredictionAgent(AgentConfig(workdir=tmp_path), backend), data)
    assert [p.symbol for p in out.predictions] == ["NSE_AAA", "NSE_BBB"]
    p = out.predictions[0]
    assert p.predicted_change_pct == pytest.approx(0.3, abs=1e-3)
    assert p.direction == Direction.UP and p.as_of == data.instruments[0].last.date
    assert out.request_id == data.request_id and out.errors == {}
    assert out.run.auth == "subscription" and out.run.tool_calls == ["gap_stats"]
    assert "calls" in backend.seen["schema"]["properties"]


def test_direction_comes_from_the_numbers(tmp_path):
    data = make_input(("NSE_AAA",))
    out = run(PredictionAgent(AgentConfig(), FakeBackend(lambda d: answer_for(d, -0.01))), data)
    assert out.predictions[0].direction == Direction.DOWN  # model said "up"
    flat = run(PredictionAgent(AgentConfig(), FakeBackend(lambda d: answer_for(d, 0.0))), data)
    assert flat.predictions[0].direction == Direction.FLAT


def test_absurd_or_missing_calls_go_to_errors():
    data = make_input()
    ans = answer_for(data)
    ans["calls"][0]["predicted_open"] *= 1.5  # +50%: outside the 20% band
    ans["calls"][0]["range_high"] *= 1.5
    ans["calls"][0]["range_low"] *= 1.5
    del ans["calls"][1]
    ans["calls"].append({**answer_for(data)["calls"][1], "symbol": "NSE_ZZZ"})  # not asked
    preds, errors = check_calls(data, LlmAnswer.model_validate(ans), 20)
    assert preds == []
    assert "Rejected" in errors["NSE_AAA"] and "no prediction" in errors["NSE_BBB"]


def test_text_fallback_and_bad_answers():
    data = make_input(("NSE_AAA",))
    text = "Here you go: " + json.dumps(answer_for(data))
    assert parse_answer(LlmOutcome(text=text)).calls[0].symbol == "NSE_AAA"
    with pytest.raises(PredictionError, match="no answer"):
        parse_answer(LlmOutcome())
    with pytest.raises(PredictionError, match="max_turns"):
        parse_answer(LlmOutcome(error="error_max_turns"))
    with pytest.raises(PredictionError, match="contract"):
        parse_answer(LlmOutcome(structured={"calls": [{"symbol": "X"}], "summary": ""}))


def test_auth_failure_stops_the_run():
    agent = PredictionAgent(AgentConfig(), FakeBackend(raise_=SubscriptionAuthError("no")))
    with pytest.raises(SubscriptionAuthError):
        run(agent, make_input())


# -------------------------------------------------------------------- server/client
@pytest.fixture
def server(tmp_path):
    cfg = AgentConfig(port=0, workdir=tmp_path / "w", log_file=tmp_path / "log.jsonl")
    backend = FakeBackend(answer=answer_for)
    store = JobStore(PredictionAgent(cfg, backend), cfg)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(store))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield AgentClient(f"http://127.0.0.1:{httpd.server_address[1]}"), store, backend, cfg
    httpd.shutdown()
    httpd.server_close()


def test_http_round_trip(server):
    client, store, _, cfg = server
    h = client.health()
    assert h.ok and h.auth.mode == "subscription" and h.auth.cli == "bundled"
    data = make_input()
    job = client.submit(data)
    assert job.request_id == data.request_id and job.symbols == ["NSE_AAA", "NSE_BBB"]
    job = client.wait(job.id, timeout=10, every=0.05)
    assert job.status == Status.DONE and len(job.output.predictions) == 2
    assert client.recent()[0].id == job.id
    logged = [json.loads(line) for line in cfg.log_file.read_text().splitlines()]
    assert logged[-1]["id"] == job.id


@pytest.mark.filterwarnings("ignore::UserWarning")  # model_construct on purpose
def test_http_errors(server):
    client, store, backend, _ = server
    with pytest.raises(AgentUnavailable, match="No such"):
        client.get("nope")
    raw = json.loads(make_input().model_dump_json())
    raw["instruments"] = []
    req = PredictionInput.model_construct(**raw)  # skip client-side validation
    with pytest.raises(AgentUnavailable, match="Invalid input"):
        client.submit(req)
    backend.raise_ = SubscriptionAuthError("Claude Code would use ANTHROPIC_API_KEY")
    job = client.wait(client.submit(make_input()).id, timeout=10, every=0.05)
    assert job.status == Status.FAILED and "ANTHROPIC_API_KEY" in job.error


def test_client_reports_agent_down():
    with pytest.raises(AgentUnavailable, match="isn't running"):
        AgentClient("http://127.0.0.1:9", timeout=1).health()


# -------------------------------------------------------------------- independence
def test_package_imports_nothing_from_the_app():
    for f in PKG.rglob("*.py"):
        text = f.read_text()
        assert "groww" not in text.lower(), f"{f.name} mentions the app"


def test_example_input_is_valid():
    raw = (PKG.parents[1] / "examples" / "input.json").read_text()
    data = PredictionInput.model_validate_json(raw)
    assert [i.symbol for i in data.instruments] == ["NSE_RELIANCE", "NSE_INFY"]
    assert all(i.baselines and i.intraday for i in data.instruments) and data.context


# ------------------------------------------------------------------------- logging
def test_redactor_masks_secrets():
    from prediction_agent.logs import Redactor

    r = Redactor()
    r.add_env_secrets({"MY_API_KEY": "supersecretvalue", "PATH": "/usr/bin/whatever"})
    text = r.mask(
        "key sk-ant-api03-abcdefghijkl token Bearer abcdefghijklmnop "
        "jwt eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKK val supersecretvalue /usr/bin/whatever"
    )
    assert "sk-ant" not in text and "abcdefghijklmnop" not in text and "eyJ" not in text
    assert "supersecretvalue" not in text and "/usr/bin/whatever" in text


def test_logging_config_file_level_and_job_tag(tmp_path):
    import logging as std_logging

    from prediction_agent import logs

    f = tmp_path / "c.toml"
    f.write_text('[logging]\nlevel = "debug"\nconsole = false\nfile = "l/agent.log"\n')
    cfg = load_config(f)
    assert cfg.logging.level == "DEBUG" and cfg.logging.file == tmp_path / "l/agent.log"
    assert cfg.transcripts_dir == tmp_path / "data/transcripts"
    logs.configure(cfg.logging)
    token = logs.job_id.set("abc123")
    try:
        std_logging.getLogger("prediction_agent.test").info("hello sk-ant-oat01-secretsecret")
    finally:
        logs.job_id.reset(token)
    for h in std_logging.getLogger().handlers:
        h.flush()
    line = (tmp_path / "l/agent.log").read_text()
    assert "[job abc123]" in line and "hello ***" in line and "secretsecret" not in line
    f.write_text('[logging]\nlevel = "loud"\n')
    with pytest.raises(ValueError, match="logging.level"):
        load_config(f)


def test_server_run_writes_transcript(tmp_path):
    cfg = AgentConfig(workdir=tmp_path / "w", log_file=None, transcripts_dir=tmp_path / "tr")
    backend = FakeBackend(answer=answer_for, tools=[("gap_stats", {"symbol": "NSE_AAA"})])
    store = JobStore(PredictionAgent(cfg, backend), cfg)
    job = store.submit(make_input())
    for _ in range(200):
        if store.get(job.id).finished:
            break
        threading.Event().wait(0.02)
    files = list((tmp_path / "tr").glob(f"*-{job.id}.json"))
    assert len(files) == 1
    t = json.loads(files[0].read_text())
    assert t["status"] == "done" and t["symbols"] == ["NSE_AAA", "NSE_BBB"]
    kinds = [e["kind"] for e in t["events"]]
    assert kinds[0] == "prompt" and "checked" in kinds
    assert t["output"]["predictions"][0]["symbol"] == "NSE_AAA"


def test_package_config_is_found_from_any_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("PREDICTION_AGENT_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    assert load_config().source == PKG.parents[1] / "config.toml"
    (tmp_path / "prediction_agent.toml").write_text("[server]\nport = 6100\n")
    assert load_config().port == 6100  # a private override in the current folder wins


def test_trace_env_wins_and_traces_a_run(tmp_path, monkeypatch, caplog):
    from prediction_agent import trace

    f = tmp_path / "c.toml"
    f.write_text("[debug]\ntrace = false\n")
    monkeypatch.setenv("PREDICTION_AGENT_TRACE", "1")
    assert load_config(f).trace is True
    trace.configure(True)
    try:
        caplog.set_level("INFO", logger="prediction_agent.trace")
        backend = FakeBackend(answer=answer_for)
        run(PredictionAgent(AgentConfig(), backend), make_input())
    finally:
        trace.configure(False)
    lines = [r.getMessage() for r in caplog.records if r.name == "prediction_agent.trace"]
    text = "\n".join(lines)
    for stage in ("┌ predict", "┌ prompt.build", "┌ answer.parse", "└ answer.check", "└ predict"):
        assert stage in text, stage
    assert "predicted=2" in text


def test_trace_is_silent_when_off(caplog):
    from prediction_agent import trace

    trace.configure(False)
    caplog.set_level("DEBUG")
    with trace.span("x", a=1) as sp:
        sp["b"] = 2
    trace.event("y")
    assert not [r for r in caplog.records if r.name == "prediction_agent.trace"]
