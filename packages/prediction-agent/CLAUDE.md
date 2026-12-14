# CLAUDE.md — prediction-agent

Guidance for Claude (and humans) working on this package. It describes what the agent is, how
it is built and the rules it must keep, in enough detail to rebuild it from scratch. It follows
the same standards as SignalDesk (the app in this repo that calls it), but it is a separate
product. Umang's original requests for it are entries 29–33 in the repo's `prompts` file.

## Hard rules

- **Independent.** The package never imports or mentions the app that calls it. A test greps
  for "groww". It has its own config, logging, trace, docs and tests. Callers adapt to its
  contract, never the reverse. It must work installed on its own (`pip install
  ./packages/prediction-agent`).
- **Contracts first.** Everything in and out is a pydantic model in `contract.py`.
  `PredictionInput` is the LLM's input, `LlmAnswer` is the LLM's output schema (structured
  output), `PredictionOutput` is the checked result. Change a contract before changing code
  that uses it. Adding an optional field is fine. Removing or renaming a field means bumping
  `CONTRACT_VERSION`.
- **Claude subscription only, never an API key.** `auth.scrub_env()` runs before any Claude
  Code process starts. Every run uses `setting_sources=[]`. A run is aborted unless the init
  message's `apiKeySource` is `"none"`. Never add code that reads or passes
  `ANTHROPIC_API_KEY`.
- **Never print, log or commit secrets.** `logs.Redactor` masks keys/tokens in every log line
  and transcript. Log only the *names* of env vars, never their values. Don't pass tokens
  as trace attributes.
- **Bind to 127.0.0.1 only.** `config.load_config()` refuses any other host.
- **Least privilege for the model.** No built-in Claude Code tools (`tools=[]`), except
  `WebSearch` when the request asks for it. Only the read-only MCP tools in `tools.py` work on
  the request's own data. `permission_mode="dontAsk"` and `strict_mcp_config=True` stay on.
- **Analysis only.** No buy/sell/short advice or sizing, in the prompt or the output.
- **Keep it modular** (Umang's standing rule). Use registries and protocols (`TOOLS`,
  `LlmBackend`, `Target`), not `if name == …`.

## Stack

Python 3.12, uv (workspace member of the repo; own `pyproject.toml`). `claude-agent-sdk`
(bundles the Claude Code CLI), pydantic 2, anyio. The HTTP server and client use the standard
library only (`http.server`, `urllib`). Dev tools: ruff (line length 100, rules
E,F,I,B,UP,SIM), pytest, pre-commit (repo-level hooks).

## Commands

```bash
uv sync                                          # from the repo root
uv run prediction-agent check                    # one tiny call: proves the subscription login
uv run prediction-agent serve                    # http://127.0.0.1:5051
nohup uv run prediction-agent serve > agent.log 2>&1 &   # background
kill $(lsof -ti tcp:5051)                        # stop
uv run prediction-agent predict packages/prediction-agent/examples/input.json
uv run prediction-agent schema                   # JSON schemas of the contracts
PREDICTION_AGENT_TRACE=1 uv run prediction-agent serve   # execution trace (DEBUGGING.md)
uv run pytest -q packages/prediction-agent       # tests (no model calls)
uv run ruff check . && uv run ruff format .
```

Every command also takes `--config PATH` and `-v` (DEBUG logging). `python -m prediction_agent`
works the same way (for debuggers).

## Configuration (`config.toml`, committed, no secrets)

Lookup order: `--config` → env `PREDICTION_AGENT_CONFIG` → `./prediction_agent.toml`
(git-ignored private override) → this package's `config.toml` → defaults. Env overrides:
`PREDICTION_AGENT_PORT`, `PREDICTION_AGENT_MODEL`, `PREDICTION_AGENT_TRACE`. Relative paths
are resolved against the config file's folder. The file is parsed by
`config.load_config()` → `AgentConfig`.

| Section | Keys (defaults) |
|---|---|
| `[server]` | `host` 127.0.0.1 (enforced), `port` 5051, `workers` 1 (1–4), `keep_jobs` 100 |
| `[llm]` | `model` "" (Claude Code default), `effort` medium (low…max), `max_turns` 30, `timeout_seconds` 600, `cli_path` "" (bundled CLI), `web_search_default` false |
| `[limits]` | `max_change_pct` 20 |
| `[storage]` | `workdir` data/workdir, `log_file` data/predictions.jsonl, `transcripts_dir` data/transcripts |
| `[debug]` | `trace` false (env `PREDICTION_AGENT_TRACE` wins) |
| `[logging]` | `level` INFO, `console` true, `file` logs/prediction-agent.log, `max_bytes` 5 MB, `backup_count` 5, `format`, `transcripts` true; `[logging.levels]` per-logger (`prediction_agent.access` INFO) |

## File map

```
src/prediction_agent/
  __init__.py   version + re-exported contracts
  __main__.py   `python -m prediction_agent`
  contract.py   pydantic contracts: PredictionInput (Instrument, Session, Candle,
                BaselineForecast, PredictionOptions), LlmAnswer/LlmCall, PredictionOutput/
                Prediction/RunInfo, PredictionJob, AgentHealth, ErrorReply
  config.py     AgentConfig, load_config (lookup order, env overrides, validation)
  auth.py       scrub_env, require_subscription, LOGIN_HELP
  logs.py       logging setup (dictConfig), Redactor (masking + [job id] tag), Transcript
  trace.py      opt-in execution trace: span()/event(), [startup]/[req N]/[job id] roots
  tools.py      read-only tools over the input (baselines, gap_stats, sessions, intraday),
                TOOLS registry, call()
  prompts.py    SYSTEM_PROMPT, digest, user_prompt
  llm.py        LlmBackend protocol, LlmOutcome, ClaudeBackend (SDK options, query loop,
                MCP tool wrappers, check())
  agent.py      PredictionAgent.predict: prompt → LLM → parse_answer → check_calls → output
  server.py     JobStore (queue, workers, jsonl log, transcripts) + stdlib HTTP API
  client.py     AgentClient (HTTP, contract-typed), AgentUnavailable
  cli.py        serve / check / predict / schema
config.toml     committed settings     examples/input.json   valid sample input (made-up prices)
README.md       usage, contracts, auth  DEBUGGING.md          run flow, trace, debugger
tests/          test_prediction_agent.py (fake backend, local HTTP server, no model calls)
```

HTTP API: `GET /health`, `POST /v1/predictions` (202 + job), `GET /v1/predictions/<id>`,
`GET /v1/predictions?limit=N`. Errors return `{"error": "..."}` with 4xx/5xx (422 means the
input failed the contract).

## Behaviour

- **Run:** the prompt is a digest of each instrument (5 sessions, gap stats, baselines) plus
  tools for more detail. The model must answer as `LlmAnswer`. If the structured output is
  missing, JSON found in the final text is accepted.
- **Checks:** an unknown symbol is ignored. A missing symbol goes to `errors`. A predicted
  open or range more than `max_change_pct` from the last close is rejected into `errors`.
  `direction` is recomputed from the numbers (FLAT under 0.01%).
- **Jobs** run on `workers` threads, one at a time by default. They are kept in memory
  (`keep_jobs`), and each finished job is appended to `log_file`.
- **Logging:** the same layout as SignalDesk. Run lines are tagged `[job <id>]`. INFO =
  startup, jobs, LLM start/end, each tool call, each prediction or rejection, POSTs and
  errors. DEBUG = prompt, model text, tool results, Claude Code stderr. Transcripts hold one
  JSON per run (prompt, every turn, tool calls with full results, raw answer, checks, output).
- **Trace:** `PREDICTION_AGENT_TRACE=1` → indented stage tree with timings (DEBUGGING.md).

## How to extend

- **Tool:** write `fn(data: PredictionInput, **args) -> dict` in `tools.py` and add it to
  `TOOLS` with its description and params. The model gets it as `mcp__data__<name>`, and it
  is auto-allowed and traced. Keep tools read-only and limited to the input.
- **Target** (e.g. next close): add a `contract.Target` value and a branch in `prompts.py`,
  and check that `agent.check_calls` still makes sense.
- **Backend:** implement `llm.LlmBackend.run(...) -> LlmOutcome` (the tests use a fake one).
- **Contract field:** add it as optional with a default. Update `examples/input.json` if
  useful (a test validates it).

## Conventions

- Every behaviour change gets a test. Keep `uv run pytest`, ruff and pre-commit clean.
- Tests never call the model. Before handing over, check a real run by hand with
  `prediction-agent check` and `predict examples/input.json`.
- Plain-English messages. Errors a caller sees must be safe to show (no secrets, no stack
  traces).
