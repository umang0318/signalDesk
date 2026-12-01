# Debugging SignalDesk: how a run flows, and how to watch it

This walks through what happens from `uv run groww-claude` to a rendered page or JSON
reply, with file:line pointers, then shows how to watch each stage live (trace mode) and how
to step through it in a debugger. Line numbers are as of this guide; search for the function
name if they drift.

## 1. Watch it live: trace mode

```bash
GROWW_TRACE=1 uv run groww-claude                       # every stage, with timings
GROWW_TRACE=1 GROWW_TRACE_SQL=1 uv run groww-claude     # ...plus every SQL statement
# safe playground: synthetic data, throwaway DB, other port
GROWW_TRACE=1 DATA_SOURCE=sample DATABASE_URL=sqlite:///data/debug.db FLASK_PORT=5099 uv run groww-claude
```

Or set `trace = true` (and `trace_sql = true`) under `[debug]` in `config.toml`. Env vars win.
Off by default; when off, no hooks are installed and spans cost one dict lookup.

Output (console and `logs/groww-claude.log`, through the same secret-redaction filter):

```
[startup] ┌ startup
[startup] │ · config+credentials+logging 1.5 ms data_source=sample cache=incremental credentials=found ...
[startup] │ ┌ create_app
[startup] │ │ ┌ services.init broker login and DB connect stay lazy
[startup] │ │ ┌ blueprints.register
[startup] │ │ · route GET  /api/strategies/<slug>/scan   strategies.strategy_scan     (whole URL map)
[startup] └ startup 11.3 ms
[req 2] ┌ GET /api/strategies/watchlist-sma-cross/scan endpoint=strategies.strategy_scan args=watchlist=1
[req 2] │ · services.store source=sample cache=incremental
[req 2] │ · scan.plan strategy=watchlist-sma-cross symbols=4 session=2026-11-27 warm_from=2026-11-21
[req 2] │ ┌ scan.symbol NSE_RELIANCE
[req 2] │ │ ┌ cache.frame NSE_RELIANCE 2026-11-21..2026-11-27
[req 2] │ │ │ · cache.status days=5 cached=0 partial=0 missing=5
[req 2] │ │ │ ┌ cache.download source=sample 2026-11-23 09:15..2026-11-27 11:54
[req 2] │ │ │ │ ┌ groww.api get_historical_candles [historical]      (groww source only)
[req 2] │ │ │ └ cache.download 2.1 ms bars=331
[req 2] │ │ │ ┌ cache.write bars=331
[req 2] │ │ │ ┌ cache.read
[req 2] │ │ └ cache.frame 95.4 ms rows=331
[req 2] │ │ ┌ strategy.compute watchlist-sma-cross bars=331
[req 2] │ │ ┌ signals.label                      → calls=22
[req 2] │ └ scan.symbol 104.9 ms result=ok
[req 2] │ · scan.portfolio events=5 cap=None
[req 2] │ ┌ alerts.sync day=2026-11-27
[req 2] │ ┌ decisions.attach
[req 2] └ GET /api/strategies/watchlist-sma-cross/scan 564.5 ms status=200 bytes=843
```

`┌` opens a stage, `└` closes it with its duration and results, `·` is a one-line fact. Every
line of one request has the same `[req N]` tag (the server is threaded, so two requests can
interleave). Background jobs are tagged `[job <id>]`. Stages traced:

| Stage | Where |
|---|---|
| `startup`, `create_app`, `services.init`, `blueprints.register`, `route` | `app.py` |
| request root (`GET /…`, endpoint, status, bytes), `render <template>` | `app.py` `_install_request_trace` |
| `db.connect` (each URL tried), `db.first-connect` (seeding), `services.store` | `services.py` |
| `groww.login`, `groww.api <method> [<rate bucket>]` with `rate_wait_ms` | `broker.py` |
| `cache.frame` → `cache.status` → `cache.download` → `cache.write` → `cache.read` | `marketdata.py` |
| `scan.plan`, `scan.symbol`, `strategy.compute`, `signals.label`, `scan.portfolio` | `live.py` |
| `references.load`, `backtest.symbol`, `backtest.simulate` | `backtest.py` |
| `compare.run`, `forecast.symbol` | `compare.py`, `forecast/service.py` |
| `alerts.sync`, `decisions.attach` | `web/strategies.py` |
| `job` (journal uploads) | `jobs.py` |
| `sql` (statement + time + rows, never parameters) | `trace.py`, with `GROWW_TRACE_SQL=1` |

Add your own anywhere: `from . import trace` then
`with trace.span("my.stage", symbol=sym) as sp: ...; sp["rows"] = n`, or
`trace.event("my.fact", x=1)`. Never pass credentials or tokens as attributes.

## 2. Startup, step by step

1. **Entry point.** `pyproject.toml` maps the `groww-claude` command to
   `groww_claude:main` → `src/groww_claude/__init__.py:4` → `app.main()`
   (`python -m groww_claude` goes through `__main__.py` to the same place).
2. **Settings.** `app.py:182` `load_settings()` (`config.py:127`) reads `config.toml` and
   env overrides (`DATABASE_URL`, `DATA_SOURCE`, `FLASK_PORT`, `GROWW_RATE_LIMIT`,
   `GROWW_TRACE`…) into a frozen `Settings`. Note: `Services.settings` calls it again on
   every use, so edits to `config.toml` apply to the next request without a restart.
3. **Credentials, for redaction only.** `app.py:185` `load_credentials()`
   (`config.py:52`): env vars, else the `keys` file. The values are only handed to the log
   redactor; nothing logs in yet.
4. **Logging.** `app.py:187` `configure_logging()` (`logging_setup.py`) sets console + rotating
   file handlers, all with the `RedactSecrets` filter. Then `trace.configure()` (line 188).
5. **App factory.** `create_app()` (`app.py:47`):
   - `Services(...)` (line 63, `services.py`) holds the broker, DB sessions, settings, a
     `JobRunner` (`services.py:40`) and the clock. **Lazy:** no DB connection and no Groww
     login happen here.
   - `ReadOnlyGroww(load_credentials)` (`broker.py`) builds rate limiters (one overall, one per
     Groww request type: auth, live_data, non_trading, historical). No network yet.
   - Blueprints from `web/__init__.py` are registered (line 67): pages, account, watchlists,
     strategies, compare, forecast, decisions, journal.
   - Hooks: `before_request` timer, `after_request` access log for `/api/*` (line 78), error
     handlers (line 93: unhandled → 500 + traceback in the log; `DatabaseUnavailable` → 503),
     `context_processor` `layout_context` (line 112) feeding the sidebar on every page.
6. **Serve.** `app.run(host="127.0.0.1", port=…, debug=False)` (`app.py:213`). From here
   Werkzeug's threaded dev server runs one thread per request. Strategies are discovered on
   first use: `strategies/__init__.py:31` `_discover()` imports every module in
   `strategies/`, and each `@register` adds itself to the registry.

## 3. A page request (e.g. `GET /strategies/watchlist-sma-cross`)

1. Werkzeug thread → Flask matches the URL → `pages.strategy` (`web/pages.py:28`) looks the
   strategy up with `get_strategy(slug)`.
2. `render_template("strategy.html")` runs `layout_context` (`app.py:112`), which touches
   `svc.Session`. **On the very first request this connects the database**:
   `services.py:43` `Session` → `_connect()` (line 52) tries Postgres then SQLite (per
   `[database] backend`), creates tables, then runs `on_first_connect` (seed the Default
   watchlist, migrate old journal trades).
3. Jinja renders `templates/strategy.html` (extends `base.html`). The page is a shell: the
   data arrives from the JSON API calls its JavaScript makes next.

## 4. The live-scan cycle (the main loop of a strategy page)

**Browser side.** `templates/strategy.html:110` `runScan()` calls
`/api/strategies/<slug>/scan?watchlist=…&source=…&<params>` through `api()`
(`base.html:102`). `schedule()` (`strategy.html:193`) re-runs it a few seconds after each
refresh boundary (default every 5 min) while the market is open, 09:15–15:35 IST. That timer
is the only repeating cycle in the app: the server has no scheduler of its own.

**Server side**, `strategy_scan` (`web/strategies.py:34`):

1. **Parse input.** `strategy_from()` (`web/common.py:32`) → `Strategy.from_form()`
   (`strategies/base.py:82`): form values, else `config.toml [strategies.<slug>]`, else the
   param default. `source_from()` picks `groww` or `sample`. `symbols_for_watchlist()`
   (`web/common.py:41`) reads the watchlist from the DB.
2. **Candle store.** `services.store(src)` (`services.py:77`) builds a `CandleStore` around the
   source (`GrowwSource` / `SampleSource`, from the `SOURCES` registry, `marketdata.py:381`).
3. **Scan.** `live.scan()` (`live.py:154`):
   - session day = today (IST); warm-up start = enough earlier days for indicators.
   - reference symbols first (e.g. NSE_NIFTY for VWAP Reins), `backtest.load_references`.
   - for each ticker, `_scan_frame()` (`live.py:127`):
     - `store.frame()` (`marketdata.py:338`) → `ensure()` (line 245): `_status()` reads
       `FetchLog` to see which days are complete / partial / missing; missing days are
       grouped into runs (≤ 30 days each) and `_download()` (line 278) fetches each run, then
       deletes + inserts those candles and updates `FetchLog` in one transaction. For today,
       only bars after the last stored one are fetched, and none if no new bar has closed.
     - `GrowwSource.fetch()` → `ReadOnlyGroww.historical_candles()` → `_call()`
       (`broker.py:159`): `_get_client()` (line 141) logs in **on the first API call of the
       process** (`GrowwAPI.get_access_token` → `GrowwAPI(token)`); `_acquire()` waits for
       the rate limiters; the SDK call runs; on 429 it backs off 1, 2, 4, 8 s (line 181); on
       401 it re-logs in once (line 192); anything else becomes a safe `BrokerError`.
     - `compute_and_label()` (`live.py:144`): `strategy.compute(bars)` adds indicators and raw
       +1/−1 signals, then `signals.label_signals()` turns them into BUY / SELL (exit) /
       SHORT with the intraday reset and square-off.
     - a ticker with no candle yet today goes to `waiting` (never shows yesterday's state).
   - portfolio rules across tickers: daily loss cap (`live.py:233`), then `pair_alerts()`
     pairs each BUY with its exit into one alert row with P&L and charges.
4. **Persist.** Back in the view: `alerts.sync()` (`web/strategies.py:54`) inserts/updates
   rows in `alerts` (never deletes), re-reads them for the table; then
   `decisions.attach_to_tiles()` (line 83) adds your Taken / Not taken marks.
5. **Reply.** `ok(data)` → `{"data": …, "error": null}`; `after_request` logs
   `GET /api/... -> 200 in N ms`. Known errors (`BrokerError`, `ValueError`, …) come back as
   `{"data": null, "error": "…"}` with 400.

Clicking a tile calls `/api/strategies/<slug>/chart` → `strategy_chart` (line 92) →
`live.chart_data()` (`live.py:276`): same store + compute + label, over a date range.

## 5. Other request paths

- **Backtest** `POST /api/backtest` → `web/strategies.py:108` → `run_backtest()`
  (`backtest.py:222`): references, then per ticker `_backtest_symbol()` (line 209):
  `store.frame` → `strategy.compute` → `simulate()` (line 80); then charges, daily loss cap,
  `summarize()`.
- **Compare** `POST /api/compare` → `compare.run_compare()` (`compare.py:120`): for each
  picked strategy, the live scan (session mode) or a backtest (range mode), then set maths.
- **Next-day open** `POST /api/next-open` → `forecast/service.py:126` `run_forecast()`: per
  ticker, daily table from 5-min candles → walk-forward for every registered model.
- **Account** `/api/profile|funds|holdings|positions` → `web/account.py` → broker read calls.
- **Journal upload** `POST /api/journal/imports` (`web/journal.py:92`) →
  `Services.jobs.submit()` (`jobs.py:109`) starts a daemon thread running `_run()` (line 136);
  the page polls `GET /api/journal/imports/<id>` every 0.6 s until it finishes. This is the
  only background thread the app creates.

## 6. Step through it in a debugger

**VS Code** (`.vscode/launch.json` is included): select the `.venv` interpreter, then Run and
Debug → *SignalDesk: run with trace* (or *trace + SQL, sample data, throwaway DB*, which uses
port 5099 and `data/debug.db`, so your real data is untouched). Good first breakpoints:

| To see | Break at |
|---|---|
| startup order | `app.py` `main()` |
| first DB connect | `services.py` `_connect()` |
| each request entering Flask | `web/strategies.py` `strategy_scan()` |
| cache decisions (what gets downloaded) | `marketdata.py` `ensure()` |
| every Groww call, login, retries | `broker.py` `_call()` |
| a strategy's maths | the strategy's `compute()` in `strategies/` |
| signal labelling | `signals.py` `label_signals()` |

There is also *SignalDesk: debug current test file*, to step through a test (the tests use a
fake broker and sample data, so they're the fastest way to reproduce a path).

**PyCharm**: Run → Edit Configurations → + Python → *Module name* `groww_claude`, working
directory = project root, environment `GROWW_TRACE=1`, interpreter = `.venv`. Debug it.

**Plain terminal**: drop `breakpoint()` in the code and run `uv run groww-claude`; the server
pauses in `pdb` in that terminal when the line is hit (`n` next, `s` step in, `c` continue,
`p expr` print). Remove it afterwards.

Tips: the server runs with `debug=False` (no reloader), so restart after code changes;
templates are cached too. To see every Groww call even without trace mode, set
`"groww_claude.broker" = "DEBUG"` under `[logging.levels]`.
