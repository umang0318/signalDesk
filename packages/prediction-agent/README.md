# prediction-agent

A standalone agent that predicts each instrument's **next session opening price**. It is
built on the Claude Agent SDK (`claude-agent-sdk`) and uses your **Claude subscription
login** (the same account as the Claude desktop app), never an API key.

It knows nothing about brokers, databases or where the data comes from. You send it a
`PredictionInput` (daily sessions, optional intraday candles, optional baseline forecasts
with their track records) and get a `PredictionOutput` back. It runs as its own process with
a small HTTP API, or in-process from Python. SignalDesk is one caller. Any script or app can be
another.

## Contracts (`prediction_agent/contract.py`, pydantic)

| Model | Direction | What it is |
|---|---|---|
| `PredictionInput` | caller → agent | **LLM input.** `instruments` (1–25): `symbol`, `sessions` (≥2, oldest first: date, OHLC, volume, vwap), `intraday` candles (optional), `baselines` (optional: model, predicted price, backtest hit rate / MAE / median / p80 error / bias / direction), `target_date`. Plus `context` instruments (e.g. an index, ≤5), `options` (`web_search`, `notes`, `tolerance_pct`), `as_of`, `request_id`. |
| `LlmAnswer` | LLM → agent | **LLM output.** Its JSON schema is given to the model as the structured-output format, and the reply is validated against it: `calls[]` (symbol, predicted_open, range_low ≤ predicted ≤ range_high, direction, confidence low/medium/high, based_on, rationale, key_factors), `summary`, `caveats`. |
| `PredictionOutput` | agent → caller | The model's calls after checks: one `Prediction` per instrument (last close, predicted open, change %, range, direction recomputed from the numbers, confidence, rationale). It also has `errors` (symbol → why it was skipped or rejected) and `run` (model, `api_key_source`, turns, duration, tool calls, API-equivalent cost, which is not billed on a subscription). |
| `PredictionJob` | HTTP | `{id, request_id, status: queued/running/done/failed, symbols, output, error}` |
| `AgentHealth` | HTTP | version, model, auth info (which env vars were ignored, CLI in use, last `apiKeySource`) |

`CONTRACT_VERSION` is `"1"`. Run `prediction-agent schema` to print every JSON schema.

Checks after the model answers: an unknown symbol is ignored, and a missing one is reported in
`errors`. A predicted open or range more than `max_change_pct` (20%) from the last close is
rejected. `direction` always comes from the numbers. Nothing is ever a buy/sell call.

## Run it

```bash
uv sync                                   # from the repo root (uv workspace member)
uv run prediction-agent check             # proves the subscription login works (one tiny call)
uv run prediction-agent serve             # HTTP API on http://127.0.0.1:5051
uv run prediction-agent predict packages/prediction-agent/examples/input.json
                                          # one run without the server; prints PredictionOutput
uv run prediction-agent schema            # JSON schemas of the contracts
```

`examples/input.json` is a small, complete `PredictionInput` (two stocks with 12 sessions,
closing candles and three baselines each, plus NIFTY as context). Its numbers are made up.
Copy it as a starting point. To send it to a running server:
`curl -s -X POST localhost:5051/v1/predictions -H 'Content-Type: application/json' -d @packages/prediction-agent/examples/input.json`.

Standalone elsewhere: `pip install ./packages/prediction-agent` (needs Python ≥ 3.12), then
the same `prediction-agent` command.

HTTP API (localhost only):

| | |
|---|---|
| `GET /health` | `AgentHealth` |
| `POST /v1/predictions` | body `PredictionInput` → 202 `PredictionJob` (queued) |
| `GET /v1/predictions/<id>` | `PredictionJob`: poll until `done` / `failed` |
| `GET /v1/predictions?limit=N` | recent jobs, newest first |

Errors return `{"error": "..."}` with 4xx/5xx (422 = input failed the contract). Jobs run one
at a time by default (`server.workers`). They are kept in memory, and every finished job is
appended to `storage.log_file` (JSON lines), so later runs can be scored against actual opens.

From Python:

```python
from prediction_agent.client import AgentClient  # talk to the running process

job = AgentClient("http://127.0.0.1:5051").submit(data)  # data: PredictionInput

from prediction_agent.agent import PredictionAgent  # or run in-process
from prediction_agent.config import load_config

output = await PredictionAgent(load_config()).predict(data)
```

## Auth: Claude subscription, not an API key

Claude Code (which the SDK drives) uses the first credential it finds, in roughly this order:
cloud-provider switches, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_API_KEY`, an `apiKeyHelper` in
settings, and only then your claude.ai login. A stray API key would silently bill the API.
The agent prevents that in three ways:

1. On start, `auth.scrub_env()` removes `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
   `ANTHROPIC_BASE_URL` and `CLAUDE_CODE_USE_BEDROCK/VERTEX/FOUNDRY` from the **agent process
   only**. The names (never the values) are logged and shown in `/health`.
   `CLAUDE_CODE_OAUTH_TOKEN` is a subscription token, so it is kept.
2. Each run's Claude Code session loads **no settings files** (`setting_sources=[]`), so an
   `apiKeyHelper`, hooks or CLAUDE.md in `~/.claude` can't apply.
3. Before the first model call, Claude Code reports `apiKeySource`. Unless it is `"none"`
   (no API key, so it's the login), the run stops with a clear error. It fails closed.

**One-time login on your Mac:** the SDK ships its own copy of the Claude Code CLI. That copy
reads the same login as any Claude Code on the machine, which is stored in the macOS Keychain.
If you already use Claude Code there, you're set. If `check` fails:

- run `claude` in a terminal, type `/login` and choose your Claude account (Pro/Max), or
- run `claude setup-token` and export the token it prints as `CLAUDE_CODE_OAUTH_TOKEN` (for
  example in your shell profile). This is useful when the agent runs where the Keychain login
  isn't available.

To use your installed `claude` instead of the bundled one, set `llm.cli_path`. Usage counts
against your plan's limits, the same as using Claude Code.

## Config (`config.toml`, independent of any caller)

The file is looked up at `--config PATH`, then `$PREDICTION_AGENT_CONFIG`, then
`./prediction_agent.toml` (a git-ignored private override), then this package's committed
`config.toml`, otherwise defaults are used. Env overrides: `PREDICTION_AGENT_PORT`,
`PREDICTION_AGENT_MODEL`, `PREDICTION_AGENT_TRACE`. Every key is commented in `config.toml`.

| Section | Keys (defaults) |
|---|---|
| `[server]` | `host` 127.0.0.1 (local only, enforced), `port` 5051 (env `PREDICTION_AGENT_PORT` wins), `workers` 1, `keep_jobs` 100 |
| `[llm]` | `model` (empty = Claude Code's default for your plan), `effort` medium, `max_turns` 30, `timeout_seconds` 600, `cli_path` (empty = bundled), `web_search_default` false |
| `[limits]` | `max_change_pct` 20 |
| `[storage]` | `workdir` data/workdir (an empty folder used as Claude Code's cwd), `log_file` data/predictions.jsonl, `transcripts_dir` data/transcripts |
| `[logging]` | see Logging below |

## Logging

The agent configures its own logging from `[logging]` in `prediction_agent.toml`. The app
that calls it is not involved.

- **Where:** the console and a rotating file, `logs/prediction-agent.log` (5 MB × 5).
  `-v` on any command switches to DEBUG.
- **Every line of a run is tagged with its job,** `[job 1a2b3c4d5e6f]` (`cli` for `predict`),
  so `grep 'job 1a2b'` pulls out one run.
- **INFO:** startup (config file, model, CLI, which env vars were ignored), job queued/running/done
  with wait and run times, the request (symbols, context, options), Claude Code ready (version,
  model, `apiKeySource`, session id), each tool the model calls (arguments, result size, time),
  the final answer, LLM totals (turns, tool calls, seconds, API-equivalent cost), each
  prediction, each rejected or missing ticker and the reason, HTTP POSTs and errors.
  Successful GET polls are logged at DEBUG.
- **DEBUG:** the full prompt, the model's text between tool calls, tool results (truncated),
  Claude Code's stderr.
- **Transcripts:** one JSON file per run in `data/transcripts/`
  (`<time>-<job>.json`). Each holds the system and user prompt, the init info, every model
  turn, every tool call with its arguments and full result, the raw structured answer, usage
  and cost, the checks and the final output. Use it to see exactly why the agent predicted
  what it did. Turn it off with `logging.transcripts = false`.
- **Secrets are masked** in log lines and transcripts: Anthropic keys/tokens (`sk-ant-…`),
  Bearer and JWT tokens, and the value of any env var whose name contains KEY, TOKEN, SECRET
  or PASSWORD. The agent never logs credentials. It logs only the *names* of env vars it
  ignored.

| `[logging]` key | default |
|---|---|
| `level` | INFO (DEBUG / INFO / WARNING / ERROR) |
| `console` | true |
| `file` | logs/prediction-agent.log (`""` = off) |
| `max_bytes`, `backup_count` | 5 MB, 5 |
| `transcripts` | true (folder: `[storage] transcripts_dir`) |
| `format` | `%(asctime)s %(levelname)-7s %(name)s: %(ctx)s%(message)s` (SignalDesk's layout; `ctx` = `[job <id>] ` inside a run) |
| `[logging.levels]` | per-logger levels, e.g. `"prediction_agent.access" = "WARNING"` |

## Debugging and trace mode

`PREDICTION_AGENT_TRACE=1 uv run prediction-agent serve` (or `[debug] trace = true`) logs
every stage of startup, each HTTP request (`[req N]`) and each run (`[job <id>]`) as an
indented tree with timings. A run covers the prompt build, the LLM run, Claude Code init with
its auth source, every model turn and tool call, and the answer parse/check. `DEBUGGING.md`
walks the whole flow with file:line references and covers the VS Code / PyCharm / pdb setup.
For the package's own rules and layout, see `CLAUDE.md`.

## What the model can do

- **Tools** (`tools.py`, in-process MCP server `data`, read-only, over the request's own data
  only): `baselines`, `gap_stats`, `sessions`, `intraday`. To add one, write
  `fn(data, **args) -> dict` and list it in `TOOLS`.
- **No built-in tools** (no Bash, file access or web fetch). `WebSearch` is enabled only when
  `options.web_search` is true, for news after the close.
- `permission_mode="dontAsk"` and `strict_mcp_config=True` mean anything not listed is denied,
  and no other MCP servers on the machine are loaded.
- The prompt lives in `prompts.py`: start from the baseline with the lowest backtest error,
  treat the previous close as the yardstick, give a realistic range, and give no trading advice.

## Layout

```
contract.py  pydantic contracts          config.py  own TOML config
auth.py      subscription-only guards    tools.py   read-only tools over the input
prompts.py   system prompt + digest      llm.py     LlmBackend protocol, ClaudeBackend (SDK)
agent.py     PredictionAgent: run, validate, check   server.py  HTTP API + job queue
logs.py      logging setup, job tags, masking, per-run transcripts
trace.py     opt-in execution trace (PREDICTION_AGENT_TRACE)
client.py    HTTP client                  cli.py     serve / check / predict / schema
```

Tests (`tests/`) use a fake backend, so they make no model calls. One test asserts that the
package never mentions the app that uses it.
