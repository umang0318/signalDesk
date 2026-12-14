# Debugging the prediction agent: how a run flows, and how to watch it

This guide walks through what happens from `uv run prediction-agent serve` to a finished
prediction, with file:line pointers. It then shows how to watch each stage live (trace mode)
and how to step through it in a debugger. It follows the same pattern as SignalDesk's
DEBUGGING.md. Paths are under `src/prediction_agent/`. If a line number has drifted, search
for the function name.

## 1. Watch it live: trace mode

```bash
PREDICTION_AGENT_TRACE=1 uv run prediction-agent serve          # every stage, with timings
PREDICTION_AGENT_TRACE=1 uv run prediction-agent predict examples/input.json   # one run, no server
PREDICTION_AGENT_TRACE=1 uv run prediction-agent -v serve       # ...plus prompt, model text, tool results
```

You can also set `trace = true` under `[debug]` in `config.toml`; the env var wins. Trace is
off by default, and when it's off each span costs one dict lookup.

The output goes to the console and to `logs/prediction-agent.log`, through the same
secret-masking filter. This is a real run:

```
[startup] ┌ startup cmd=serve
[startup] │ · config source=…/packages/prediction-agent/config.toml port=5051
[startup] │ · auth.scrub_env removed=ANTHROPIC_BASE_URL
[startup] └ startup 0.2 ms
[req 1] ┌ POST /v1/predictions
[job 1e0847f5be96] ┌ job symbols=NSE_RELIANCE,NSE_INFY waited_s=0.0
[req 1] └ POST /v1/predictions 2.1 ms status=202
[job 1e0847f5be96] │ ┌ predict request=example-001 instruments=2 context=1 web=False
[job 1e0847f5be96] │ │ ┌ prompt.build
[job 1e0847f5be96] │ │ └ prompt.build 0.3 ms chars=4575
[job 1e0847f5be96] │ │ ┌ llm.run model=default effort=medium max_turns=30
[job 1e0847f5be96] │ │ │ · claude.init version=2.1.332 model=claude-opus-5-5 api_key_source=none
[job 1e0847f5be96] │ │ │ · model.turn n=1 blocks=ToolUse
[job 1e0847f5be96] │ │ │ ┌ tool.sessions symbol=NSE_NIFTY count=5
[job 1e0847f5be96] │ │ │ └ tool.sessions 0.1 ms chars=941
[job 1e0847f5be96] │ │ │ · model.turn n=2 blocks=ToolUse
[job 1e0847f5be96] │ │ │ ┌ tool.intraday symbol=NSE_RELIANCE count=6
[job 1e0847f5be96] │ │ │ └ tool.intraday 0.1 ms chars=745
[job 1e0847f5be96] │ │ │ · model.turn n=5 blocks=Thinking
[job 1e0847f5be96] │ │ │ · model.turn n=6 blocks=ToolUse          (the structured answer)
[job 1e0847f5be96] │ │ └ llm.run 17791.1 ms turns=6 tools=4 cost_usd=0.0679
[job 1e0847f5be96] │ │ ┌ answer.parse structured=True
[job 1e0847f5be96] │ │ └ answer.parse 0.1 ms calls=2
[job 1e0847f5be96] │ │ ┌ answer.check calls=2
[job 1e0847f5be96] │ │ └ answer.check 0.1 ms predicted=2 rejected=0
[job 1e0847f5be96] │ └ predict 18193.2 ms predicted=2 skipped=0
[job 1e0847f5be96] └ job 18223.6 ms status=done
[req 2] ┌ GET /health
[req 2] └ GET /health 0.2 ms status=200
```

How to read it:
- `┌` opens a stage and `└` closes it, with its duration and results. `·` is a one-line fact.
- Every line of one HTTP request carries the same `[req N]` tag. Every line of one prediction
  run carries `[job <id>]`, the same id the API returns and the transcript file is named after.
- Ordinary log lines inside a run are tagged `[job <id>]` too, so `grep <id>` pulls out
  everything about one run.

Stages traced:

| Stage | Where |
|---|---|
| `startup`, `config`, `auth.scrub_env` | `cli.py` `main()` (54–58) |
| request root (`POST /v1/predictions`, `GET /health`, status) | `server.py` `parse_request()` / `handle_one_request()` (~170–190) |
| `job` (queue wait, final status) | `server.py` `JobStore._run()` (86) |
| `predict`, `prompt.build`, `answer.parse`, `answer.check` | `agent.py` `predict()` / `_predict()` (124–176) |
| `llm.run`, `claude.init` (model, `api_key_source`), `model.turn` (block types) | `llm.py` `ClaudeBackend._query()` (130–240) |
| `tool.<name>` (arguments, result size) | `llm.py` `mcp_tools()` handler (76–82) |

To add your own stage, import with `from . import trace`, then either
`with trace.span("my.stage", symbol=sym) as sp: ...; sp["rows"] = n` or
`trace.event("my.fact", x=1)`. Never pass credentials or tokens as attributes.

What trace mode doesn't show, and where to find it instead:
- The full prompt, the model's own words and tool results are in the logs at DEBUG (`-v`, or
  `level = "DEBUG"`).
- Everything for one run, untruncated, is in its transcript:
  `data/transcripts/<time>-<job>.json`.

## 2. Startup, step by step (`prediction-agent serve`)

1. `cli.py:33` `main()` parses the arguments. `schema` returns before anything else.
2. `config.py:62` `load_config()` picks the config file: `--config` →
   `PREDICTION_AGENT_CONFIG` → `./prediction_agent.toml` → the package's `config.toml` →
   defaults. It resolves relative paths against that file's folder, applies the env overrides
   and validates (the host must be local).
3. `cli.py:54` `logs.configure()` sets up console + rotating file + masking filter. Line 55
   `trace.configure()` turns trace mode on or off.
4. `cli.py:58` → `auth.py:50` `scrub_env()` drops `ANTHROPIC_API_KEY` and the like from this
   process before any Claude Code subprocess can inherit them.
5. `cli.py:74` creates `ClaudeBackend(config)`. Nothing has started yet: Claude Code is
   launched per run.
6. `cli.py:123` `JobStore` (worker pool of `server.workers` threads), then `server.py:260`
   `serve()` binds `127.0.0.1:<port>` and blocks in `serve_forever()`.

## 3. A prediction, end to end

1. **HTTP in.** `server.py:235` `do_POST` reads the body, validates it as `PredictionInput`
   (`contract.py`; 422 with the first errors if it's invalid), then `JobStore.submit()`
   (`server.py:49`) stores a `queued` `PredictionJob`, hands it to the pool and returns 202.
2. **Worker.** `server.py:86` `_run()` sets the job id contextvar (log tags), starts the
   transcript and the `job` trace root, marks the job `running` and calls
   `anyio.run(agent.predict, data)` (line 102).
3. **Prompt.** `agent.py:138` `_predict()` → `prompts.py:61` `user_prompt()` builds a digest
   per instrument with `prompts.py:40` `digest()`: last 5 sessions, gap stats, baselines. The
   system prompt is `prompts.py:10`.
4. **LLM.** `llm.py:254` `ClaudeBackend.run()` wraps `tools.TOOLS` as in-process MCP tools
   (`llm.py:69`) and builds `ClaudeAgentOptions` (`llm.py:105`). That means no built-in
   tools, no settings files, `dontAsk` permissions, and structured output = `LlmAnswer`'s
   JSON schema. It then streams `query()` (`llm.py:159`):
   - `SystemMessage init` → `require_subscription()` (`llm.py:186` → `auth.py:66`). Any
     `apiKeySource` other than `"none"` raises here, before any model call.
   - `AssistantMessage` blocks are logged: text at DEBUG, tool use at INFO.
   - A tool call runs the handler (`llm.py:76`) → `tools.py:156` `call()` → for example
     `tools.py:41` `gap_stats()`, purely over the request's own data.
   - `ResultMessage` (`llm.py:212`) gives the structured output, turns, cost and any error.
5. **Parse.** `agent.py:43` `parse_answer()` validates against `LlmAnswer`. It falls back to
   JSON found in the text. A failure raises `PredictionError`, and the job is `failed`.
6. **Check.** `agent.py:61` `check_calls()`, per instrument: missing → `errors`; more than
   `max_change_pct` from the last close → rejected into `errors`; direction recomputed from
   the numbers. The result is `PredictionOutput`.
7. **Done.** Back in `server.py` `_run()`, the job is updated to `done`/`failed`, the
   transcript is saved (line 116) and the job is appended to `data/predictions.jsonl`
   (`_log`, line 135). The caller polls `GET /v1/predictions/<id>` until `finished_at` is set.

`prediction-agent predict FILE` runs steps 3–6 directly (`cli.py`, job tag `cli`), with no
server and no queue.

## 4. Step through it in a debugger

**VS Code:** the repo's `.vscode/launch.json` has agent entries. Select the `.venv`
interpreter, then Run and Debug →
- *Prediction agent: serve with trace*: port 5051, trace on.
- *Prediction agent: predict example with trace*: runs `examples/input.json` once. This is
  the quickest way to hit every stage.
- *Prediction agent: debug current test file*: the tests use a fake backend, so they need
  no login and cost nothing.

Good first breakpoints:

| To see | Break at |
|---|---|
| which config file and values won | `config.py` `load_config()` |
| what the model is sent | `prompts.py` `user_prompt()` (return value) |
| the exact SDK options (tools, permissions, schema) | `llm.py` `ClaudeBackend.options()` |
| auth decision | `auth.py` `require_subscription()` |
| each tool call the model makes | `llm.py` `mcp_tools()` → `handler` |
| raw model answer | `llm.py` `_query()` at `isinstance(msg, ResultMessage)` |
| why a ticker was rejected | `agent.py` `check_calls()` |
| HTTP input validation | `server.py` `do_POST()` |

Breakpoints in `async` code work normally in debugpy. A run only waits on Claude while
`llm.run` is open. Pausing elsewhere doesn't time out, but pausing inside it counts towards
`llm.timeout_seconds`.

**PyCharm:** Run → Edit Configurations → + Python → *Module name* `prediction_agent`,
parameters `serve` (or `predict packages/prediction-agent/examples/input.json`), working
directory = repo root, environment `PREDICTION_AGENT_TRACE=1`, interpreter = `.venv`.

**Plain terminal:** drop `breakpoint()` in the code and run
`uv run prediction-agent predict packages/prediction-agent/examples/input.json`. It pauses
in `pdb`: `n` next, `s` step in, `c` continue, `p expr` print.

## 5. Common problems

| Symptom | Look at |
|---|---|
| `check` says FAIL / "would use ANTHROPIC_API_KEY" | the `auth.scrub_env` and `claude.init api_key_source` trace lines. Run `claude`, then `/login`, or set `CLAUDE_CODE_OAUTH_TOKEN` (README "Auth") |
| job `failed`: "didn't match the contract" | transcript `result.structured_output` vs `LlmAnswer`. Usually a range that doesn't contain the prediction |
| ticker in `errors` as Rejected | `answer.check` line, then the WARNING with predicted/range/close |
| slow runs | `llm.run` duration vs `tool.*` durations (tools are sub-millisecond, so it's the model). Try `effort = "low"` or a faster `model` |
| app says agent isn't running | `curl localhost:5051/health`, port in `config.toml` / `PREDICTION_AGENT_PORT` vs the app's `[prediction_agent] url` |
| want Claude Code's own messages | `-v` shows its stderr at DEBUG (`claude stderr:` lines) |
