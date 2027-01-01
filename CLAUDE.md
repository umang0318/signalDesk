# CLAUDE.md — SignalDesk (groww-claude)

Product name in the UI: **SignalDesk** ("Intraday signals · Backtests · Journal"), set once in
`app.py` (`APP_NAME`, `APP_TAGLINE`); the package/command stay `groww_claude` / `groww-claude`.

Guidance for Claude (and humans) working on this repo. It describes what the app is, how it
is built, and the rules it must keep, in enough detail to rebuild it from scratch.
Umang's original requests are in `prompts` (chronological, in his own words).

## Hard rules

- **Read-only on the broker account.** Never place, modify or cancel orders, and never add
  code that can. `broker.ReadOnlyGroww` only wraps read calls; a test asserts no order
  methods exist. Strategies only *alert*; the user trades manually on Groww.
- **Never print, log or commit secrets.** Credentials live in the git-ignored `keys` file
  (`API-key: …` / `API-secret: …`) or `GROWW_API_KEY` / `GROWW_API_SECRET` (env or `.env`).
  Read them only at runtime. `Credentials` has `repr=False`; `logging_setup.RedactSecrets`
  masks the key, secret and any JWT/Bearer/long token in every log line. A pre-commit hook
  blocks committing `keys` / `.env`. Don't open/print the `keys` file contents.
- **Keep the design modular and extensible** (standing instruction). Strategy-specific code
  lives only in `strategies/`. Generic code (live pages, signals, backtests, charges, web)
  must never mention a specific strategy or data source. New feature = domain module +
  blueprint in `web/` (+ template). Prefer registries/hooks over `if name == …`.
- **Bind the server to 127.0.0.1 only** (private account data).
- Ask before anything irreversible or outward-facing (installing system software, sending
  anything outside the machine).

## Stack

- Python 3.12, managed with **uv** (`pyproject.toml`, `uv.lock`, `.python-version`).
- Flask (app factory + blueprints), Jinja templates, vanilla JS, lightweight-charts 4.1.3
  from unpkg for candlesticks / equity curve.
- Official Groww SDK `growwapi` (1.5.x). Auth: approval-type key → `GrowwAPI.get_access_token(
  api_key, secret=…)` (checksum of secret + timestamp) → `GrowwAPI(token)`. Tokens expire
  daily; the key must be approved daily in Groww → Trading APIs. Groww also caps token
  generation at 150/day, so only re-login on a 401 (never on 403).
- SQLAlchemy 2 + Postgres (`psycopg`) with automatic SQLite fallback; pandas for candles.
- Dev: ruff (lint + format), pytest, pre-commit (hooks call the project's own ruff via
  `uv run`), python-dotenv.

## Commands

```bash
uv sync                                  # install everything (incl. dev tools)
uv run pre-commit install                # once
uv run groww-claude                      # serve http://127.0.0.1:5050
nohup uv run groww-claude > server.log 2>&1 &   # background
kill $(lsof -ti tcp:5050)                # stop
uv run prediction-agent serve            # the prediction agent, its own process (:5051)
uv run prediction-agent check            # confirm it uses the Claude subscription login
uv run intraday-scan run                 # gap scan and volume radar at their own times
uv run intraday-scan prepare             # daily data + common filters for the next session
uv run pytest -q                         # tests (all must pass; includes packages/*/tests)
uv run ruff check . && uv run ruff format .
uv run pre-commit run --all-files
```

Optional Postgres (user installs it; don't install system software without asking):
`brew install postgresql@17 && brew services start postgresql@17 && /usr/local/opt/postgresql@17/bin/createdb groww`.

## Configuration (`config.toml`, committed, no secrets)

Env vars override: `DATABASE_URL`, `DATA_SOURCE`, `FLASK_PORT`, `GROWW_RATE_LIMIT`,
`GROWW_CONFIG` (path to another config file). Parsed by `config.load_settings()`.

| Section | Keys (defaults) |
|---|---|
| `[database]` | `backend` = `auto` (Postgres if reachable, else SQLite) / `postgres` / `sqlite`; `postgres_url` = `postgresql+psycopg://localhost/groww`; `sqlite_path` = `data/groww.db` |
| `[app]` | `port` = 5050; `data_source` = `groww` (or `sample`) |
| `[data]` | `cache_mode` = `incremental` (download only missing candles) / `refresh`; `max_days_per_request` = 30 (Groww max for 5-min) |
| `[groww]` | `rate_limit_per_second` = 8 (overall cap); `max_retries` = 4; `retry_base_seconds` = 1.0 (backoff 1,2,4,8 s) |
| `[groww.limits]` | per request type `[per_second, per_minute]`: `auth` [5,30], `live_data` [10,300], `non_trading` [20,500], `historical` [3,100] (historical isn't documented by Groww; conservative) |
| `[charges]` | Groww intraday equity: `brokerage_pct` 0.1 (max ₹20, min ₹5 per order), `stt_sell_pct` 0.025, `stamp_buy_pct` 0.003, `exchange_nse_pct` 0.00307, `exchange_bse_pct` 0.00375, `sebi_pct` 0.0001, `ipft_nse_pct` 0.0001, `gst_pct` 18 (on brokerage+exchange+SEBI+IPFT) |
| `[strategies."<slug>"]` | default values for that strategy's params (e.g. `vwap-reins` `entry` = `vwap_pullback` / `orb_volume`) |
| `[prediction_agent]` | `url` `http://127.0.0.1:5051` (env `PREDICTION_AGENT_URL` wins), `context_symbols` ["NSE_NIFTY"], `intraday_bars` 24. The agent's own settings are in `packages/prediction-agent/config.toml` |
| `[scanner]` | News + volume scanner: `enabled` true, `news_sources` ["nse"], check intervals, `requests_per_minute` 60, `lookback_sessions` 20, starting filters (`min_market_cap_cr` 30000, `volume_multiple` 2, `only_up` true) |
| `[intraday_scan]` | Terminal scanners: `volradar_multiple` 2, `volradar_min_move_pct` 2, `candle_requests_per_minute` 30; common filters: `price_min` 10, `price_max` 20000, `avg_volume_min` 1000000, `avg_volume_sessions` 20, `atr_sessions` 14, `atr_min_pct` 2.0, `mcap_min_cr` 30000, `gap_min_pct` 2, `preopen_min` 0 (= not chosen), `near_circuit_pct` 1, `sector_move_min` 3, `top` 10, `history_sessions` 40 |
| `[debug]` | `trace` false, `trace_sql` false (env `GROWW_TRACE` / `GROWW_TRACE_SQL` win): execution trace, see DEBUGGING.md |
| `[logging]` | `level` INFO; `console` true; `file` `logs/groww-claude.log` (`""` = off); `max_bytes` 5 MB; `backup_count` 5; `format`; `[logging.levels]` per-logger overrides (`werkzeug` WARNING, `groww_claude.access` INFO) |

## Architecture / file map

```
src/groww_claude/
  __init__.py          main() entry point (console script `groww-claude`)
  app.py               create_app(): Services, blueprints, error handlers, request log,
                       sidebar context; main() configures logging then runs on 127.0.0.1
  config.py            Credentials (keys file / env), Settings from config.toml
  logging_setup.py     dictConfig from [logging]; RedactSecrets filter (shared `redactor`)
  trace.py             opt-in execution trace: span()/event(), [req N]/[job id] tags,
                       indented tree with timings; optional SQL; off = no hooks
  __main__.py          `python -m groww_claude` (debuggers; .vscode/launch.json)
  broker.py            ReadOnlyGroww: read-only SDK wrapper, RateLimiter (rolling 1s/60s
                       windows + pause), per-type limiters (CATEGORY_OF), retry on rate
                       limit with backoff, re-login once on 401, sanitised BrokerError
  db.py                Models: Candle, FetchLog, Watchlist(+Item), JournalLeg,
                       JournalTrade (legacy, migrated), TradeDecision, Alert; make_engine/init_db
  services.py          Services: broker, lazy DB (Postgres→SQLite fallback, seeding),
                       settings, store(source) → CandleStore
  marketdata.py        Bar, CandleSource protocol, GrowwSource, SampleSource (deterministic
                       synthetic), SOURCES registry (register_source/SourceSpec),
                       CandleStore (incremental cache, FetchLog per day, resume today from
                       last bar, FetchStats), trading_days, IST helpers, is_market_open
  strategies/          base.py (Strategy, Param incl. kind "choice", Indicator, BUY/SELL/
                       NONE, hooks: size, square_off, lookback_days, reference_symbols/
                       use_references, daily_loss_cap; optional compute columns quantity/
                       exit_price/exit_reason), __init__.py (register/all/get, auto-
                       discovery), sma_cross.py, sma_volume_cross.py, vwap_reins.py,
                       intraday/ (indicators, entries registry, exits walker, risk)
  portfolio.py         cross-ticker rules: daily loss cap for backtest trades + live events
  signals.py           label_signals(): BUY / SELL (exit of a long opened that day) /
                       SHORT (sell with nothing open), intraday reset + square-off
  live.py              scan() for tiles/alerts (today-only state, short-side hiding),
                       chart_data() (candles, volume, indicator lines, markers)
  backtest.py          simulate() (long; optional shorts), apply_charges, summarize
                       (gross/charges/net, by_side, drawdown, equity curve), run_backtest
  charges.py           ChargeRates, order_charges, round_trip
  journal.py           JournalLeg validation, FIFO matching → open positions / closed
                       trades / realised P&L by product, is_open_buy, legacy migration
  journal_import.py    CSV upload of journal legs: parse_file (header aliases in COLUMNS),
                       validate_row (row-level sanity), run_import (job body: one DB
                       transaction per row, skip duplicates, rejected rows + reasons)
  jobs.py              Generic background jobs (JobRunner on Services.jobs): worker thread,
                       progress/counts/issues, cancel; in memory only
  compare.py           Compare strategies: run several (copies allowed, own params) over the
                       same tickers; union / intersection / only-in / missed-by / matrix /
                       pairwise overlap of reported tickers (latest-session calls or
                       backtest trades in a range). Saves nothing.
  forecast/            Next-day open forecast (analysis, no signals): OpenModel registry
                       (`@register_model`, auto-discovered), features.daily_table (one row
                       per closed session + next_open/gap), models.py (prev_close, vwap30,
                       median_gap, ridge_gap), walkforward.py (walk_forward, summarize,
                       LADDER), service.run_forecast, page.py (PAGE_PARAMS, model_param)
  scanner/             News + volume scanner (rules only, no LLM): nse.py (NSE public files +
                       announcement search), news.py (NEWS_SOURCES registry, is_routine),
                       calendar.py (holidays, sessions, news window), volume.py (measure),
                       rules.py (evaluate, classify), store.py, service.py (Scanner.run_once,
                       background thread started only by app.main())
  intraday_scan/       Terminal scanners (`intraday-scan`, spec in new-specs/spec1.md; steps 1-3 of 5
                       built): config.py, nse_files.py (NseFiles extends scanner's NseClient,
                       dated files kept in data/nse), actions.py (split/bonus factors),
                       daily.py (candles source "nse", interval "1day"), indicators.py (ATR),
                       filters.py, prepare.py (one session, earlier data only), preopen.py,
                       base.py (Scan registry, Result, rank), gap.py, radar.py,
                       runner.py (`run`: each scan at its own time), news.py, sectors.py,
                       output.py (text, CSV, JSON, shortlist), saved.py (what pages read back,
                       runner lock + messages), cli.py
  prediction.py        Adapter to the standalone prediction agent: build_input() turns
                       cached candles + every forecast/ model (as baselines with walk-
                       forward records) into prediction_agent.contract.PredictionInput
  decisions.py         Taken/Not taken: record (upsert/clear), listing, attach_to_tiles
  alerts.py            Persistent alerts (table `alerts`, UUID id): sync() inserts/closes,
                       never deletes; for_day() feeds the alerts table; alerted tickers
                       stay visible
  watchlist.py         normalise symbols (NSE_/BSE_), CRUD, seed "Default" (imports old
                       data/watchlist.json)
  web/                 Blueprints: pages, account, watchlists, strategies (scan, chart,
                       backtest), decisions, journal; common.py (svc(), ok/fail, parsing)
  templates/           base.html (sidebar, theme, api(), click-to-sort tables),
                       dashboard, watchlists, strategy (generic per strategy), backtest,
                       journal, error; partials _controls (source select, toggles),
                       _params (strategy params → fields), _chart (candles, volume, markers)
packages/prediction-agent/   Standalone uv workspace member (own pyproject, config, README,
                       tests): pydantic contracts (PredictionInput = LLM input, LlmAnswer =
                       LLM output schema, PredictionOutput, PredictionJob), Claude Agent SDK
                       backend (subscription login only), read-only MCP tools over the input,
                       HTTP server + client, CLI `prediction-agent`. Never imports groww_claude.
tests/test_app.py      ~76 tests; tests/test_prediction_agent_page.py adapter + page; tests/test_next_open.py next-day open forecast; tests/test_journal_import.py journal CSV upload; tests/test_vwap_reins.py VWAP Reins + intraday toolkit; (fake broker, SQLite tmp DBs, sample data, frozen clock)
```

All JSON APIs return `{"data": …, "error": …}`. Routes: `/`, `/watchlists`,
`/strategies/<slug>`, `/compare`, `/next-open`, `/scanner`, `/intraday-scans`, `/prediction-agent`, `/backtest`, `/journal`; `/api/profile|funds|holdings|positions`,
`/api/reconnect`, `/api/watchlists[...]` (+ `/import-account`),
`/api/strategies/<slug>/scan|chart`, `/api/compare`, `/api/next-open`, `/api/scanner[/filters|/watchlist|/lookup|/scan|/notifications|/history]`, `/api/intraday-scans`, `/api/prediction-agent/health|jobs[/<id>]`, `/api/backtest`, `/api/decisions`, `/api/journal[...]`
(+ `PUT /<id>`, `POST /<id>/product`).

## Features and their exact behaviour

**Dashboard**: profile, funds/margins (nested sections), holdings, positions (read-only),
watchlist summary. Groww's Trade API has **no watchlist endpoint**, so watchlists are local
(DB), with import from holdings/positions or CSV, and manual add.

**Candles & cache**: 5-minute bars, bar `ts` = bar start in IST (naive). Only closed bars are
stored (`ts + 5 min <= now`). Incremental mode downloads only runs of missing days (never
re-requests stored days), and for a partly stored day only bars after the last stored one
(no request if no new bar closed). Sample and Groww data are stored separately (`source`).
Groww 5-min history: max 30 days per request.

**Strategy: watchlist-sma-cross** (`strategies/sma_cross.py`)
- SMA(`sma_length`, default 20) of 5-min closes, continuous across days (no daily reset).
- BUY alert: green candle (close > open) that crosses the SMA (open ≤ SMA, or previous close
  ≤ previous SMA) and closes above it. SELL alert: red candle crossing down, closing below.
- No alerts from candles starting before `first_signal_time` (default **09:25**), so a 09:15
  gap-cross is ignored by design. Square-off `15:20`. Alerts only, no auto-entry.
- Sizing: floor(`capital` ₹3,00,000 ÷ price) per ticker.
- `side`: latest alert *of that day*, else price vs SMA. Variant hook: `buy_filter(df)`.

**Strategy: watchlist-sma-volume-cross**: same, plus BUY needs the green candle's volume >
sum of the previous `volume_lookback` (3) candles (continuing across days). Sells unchanged.

**Strategy: vwap-reins** (`strategies/vwap_reins.py`, see README "VWAP Reins"): long-only
intraday. Universe = watchlist ∩ liquid (avg daily turnover) ∩ relative volume. Longs only
while the index (reference symbol, default NSE_NIFTY) is above its VWAP or 20-EMA. Entry is
pluggable (`intraday/entries.py` registry): `vwap_pullback` (default) or `orb_volume`;
default set in config.toml `[strategies."vwap-reins"] entry`. Exits priced inside the candle:
target = entry + `target_rr` (default 2) x stop distance, or fixed `target_bp` when
`target_mode` = bp; stop at pullback low/VWAP capped at `stop_cap_bp`, square-off 15:15 (close of the
15:10 candle). Risk: qty = loss limit ÷ (entry − stop) capped by capital per stock, max
entries per stock per day, no re-entry after a loss (default), never adds to a position,
daily loss cap across tickers (`portfolio.py`). Alerts only; nothing converts to delivery.

**Live strategy page** (one generic template for every strategy): watchlist + data source +
strategy params; ticker tiles green BUY / red "SELL (exit)" / dashed SHORT; **only today's
session is shown** (`live.session_day`, IST clock): earlier days only warm up indicators, and
on a new day a ticker with no candle yet today (pre-open, weekend, holiday) gets no tile and is
listed in `waiting` with a note, so the previous day's tickers/signals never carry over; SHORT tiles and short-sell alerts hidden unless "Show short-sell calls"
is ticked (off by default, remembered); today's alerts table where a BUY and the
SELL (exit) after it share one row with gross P&L, estimated Groww charges and net P&L (open
buys valued at the last price; `live.pair_alerts`). Alerts are saved in the `alerts` table
(UUID primary key, not shown in the UI) and **never deleted**: an exit updates the same row
(shown greyed out once complete), short-sell calls become separate rows only when "Show
short-sell calls" is ticked, and a ticker with a buy alert that day stays on the page even if
it later moves to the short-sell side; desktop notifications;
click tile → candle chart with SMA + markers; Taken / Not taken buttons per tile (saved in
`trade_decisions`, per strategy+ticker+day+signal time, click again to clear); auto-refresh
box (minutes, min 1, "Never" option, default 5, per page, aligned to interval boundaries +8s,
only 09:15–15:35 IST weekdays).

**Backtest page**: any strategy, watchlist or typed symbols, date range (≤120 days), data
source, strategy params. Long trades: enter at BUY candle close, exit at SELL candle close
or square-off. "Include short-sell calls" (off by default): a SELL with nothing open opens a
short, covered at next BUY (which also opens a long) or square-off; a SELL that closes a long
never opens a short. "Include Groww charges" (on by default). Shows net/gross/charges with
breakdown, long vs short table, win rate, profit factor, drawdown, equity curve, per-ticker
table, per-ticker 5-min chart with SMA and entry/exit markers (B/S, SS/C), trade lists,
data stats (API requests vs cached days). Charges on shorts: sell leg = entry.

**Compare strategies** (`/compare`, sidebar under Strategies): add any registered strategy
(several copies allowed, each with its own params, remembered in the browser), pick a
watchlist or symbols and a mode: *today's calls* (ticker reported = buy call
today, via the same live scan, or a short call if ticked; nothing saved to `alerts`) or *trades in a date
range* (ticker reported = at least one backtest trade). Shows union, in-all, only-in-X,
missed-by-X, a ticker × strategy matrix with filters, a pairwise overlap table and (range)
backtest totals. New strategies appear automatically.

**Next-day open** (`/next-open`, sidebar under Analysis; `forecast/`): predicts each ticker's
next opening price from 5-minute candles. Session table: one row per closed session (today
closed only after 15:30 IST; a session with < 10 bars is skipped); target = next session's
first-candle open. Walk-forward: each of the last `test_days` (30) sessions is predicted from
only the previous `window_days` (30) sessions whose gaps were already known, then scored. Hit
= |predicted / actual − 1| ≤ `tolerance_pct` (0.05%). Reports hit rate at the tolerance and
0.05/0.1/0.25/0.5/1%, MAE, median, p80, RMSE, bias, gap-direction rate, pooled over tickers,
for every model side by side (baseline = previous close), plus per-ticker forecast, ±tolerance
range, "typical miss" band (p50/p80 of its own backtest errors), actual open if already known,
and a day-by-day table. Default model `ridge_gap` (ridge on standardized FEATURES, lambda 10,
falls back to median gap with < 10 rows, clipped to training gap range). The UI states plainly
that ±0.05% is rarely achievable (gaps are driven by after-hours news). Defaults:
config.toml `[next_open]`. Saves nothing.

**News + volume scanner** (`/scanner`, sidebar under Analysis; `scanner/`; README has the
rules): Nifty 500 stocks with fresh non-routine NSE announcements (since the previous close) and
volume >= 2x the 20-session same-time average, market cap > ₹30,000 cr, price above the previous
official close. Tabs: News + volume (main, next-session news after the close), Unusual volume (any
stock passing the volume rule, news or not), Saved shortlists (`scanner_picks`, never deleted),
Stock lookup (`Scanner.lookup`, any NSE ticker, saves no reading); scope = Nifty 500 or one watchlist
(`Scanner.scope`, saved in `scanner_state`); failing tickers with reasons on demand. `run_once()` is idempotent, so a restart
catches up on news from the last successful sync and prepares the next session. Never treat an
NSE failure as "no news": raise NseError so it shows on the page. User-facing events go through
`Scanner.note()` (app log + the page's Recent activity). Tests call `run_once()`;
`create_app()` must not start the thread. Volume checks use at most `requests_per_minute`.

**Intraday scans page** (`/intraday-scans`, sidebar under Analysis; `web/intraday.py`): shows the
JSON files `intraday-scan` saves in `data/scans/<day>/` through `intraday_scan/saved.py`. It only
reads: it must never start a scan or write there. New scans appear by themselves (`Scan.title`):
a multi-select dropdown (unticked ones are remembered in the browser), a panel per ticked scan and
"In all ticked scanners" (tickers in the newest result of each). The page never names a scan.
Only one `intraday-scan run` at a time (`RunnerStatus` lock).

**Intraday scanners** (`intraday-scan`, run in the terminal): never use Groww's or NSE's past prices
across a split or bonus without `actions.adjust`; neither source is adjusted, and NSE's pre-open
`previousClose` isn't either (use price minus change). `prepare()` must only read files dated
before the session. They must run without the web app (a test checks). A scan sets its own
times (`first_run`, `every`, `last_run`); `runner.py` never names a scan. Groww keys come from env/.env only (`cli.env_credentials`).

**Prediction agent** (`/prediction-agent`, sidebar under Analysis): a Claude agent
(Agent SDK) predicts each ticker's next open with range, confidence and reasoning. The agent
is a **separate package and process** (`packages/prediction-agent`, `uv run prediction-agent
serve`, 127.0.0.1:5051) with its own committed `config.toml`, logging, trace mode (`PREDICTION_AGENT_TRACE`), docs
(`packages/prediction-agent/CLAUDE.md`, README, DEBUGGING.md) and pydantic contracts;
it must stay independent: it never imports `groww_claude` (a test enforces this) and knows
nothing about Groww or the DB. The app side is only `prediction.py` (build_input) +
`web/prediction.py` (proxies to the agent via `prediction_agent.client.AgentClient`) +
`templates/prediction.html` (polls the job). Auth: Claude subscription login only. The agent
scrubs ANTHROPIC_API_KEY/AUTH_TOKEN/BASE_URL/provider switches from its own env, runs Claude
Code with `setting_sources=[]`, no built-in tools (WebSearch only when ticked), read-only MCP
tools over the request data, `permission_mode="dontAsk"`, and aborts unless the init
message's `apiKeySource` is `"none"`. Output checks: predicted open/range within 20% of the
last close, direction recomputed, missing/extra symbols reported. Analysis only, no orders,
no buy/sell advice. Jobs live in the agent's memory and its `data/predictions.jsonl`.
Agent logging is its own (`logs.py`, `[logging]` in its config.toml): console + rotating
`packages/prediction-agent/logs/prediction-agent.log`, every run line tagged `[job <id>]`,
secrets masked, per-run JSON transcripts in its `data/transcripts/`. Work on the agent
follows `packages/prediction-agent/CLAUDE.md`.

**Trade journal**: independent BUY and SELL entries (date, time, ticker, qty, price, product
INTRADAY/MTF/DELIVERY, strategy, notes). FIFO matching per symbol → open positions (avg
price, products), closed trades (days held, P&L), realised P&L by product. Edit any entry,
delete, "Record sell" prefill. Convert to MTF only for buys with quantity still open
(button disabled otherwise; server also rejects).
**Journal upload** (CSV, `POST /api/journal/imports`, multipart `file`, `skip_duplicates`):
runs as a background job (`Services.jobs`); the page polls `GET /api/journal/imports/<id>`
and shows progress, counts, rejected rows with reasons (`/rejected.csv` to download),
Cancel; reopening the page resumes a running upload. Row-level sanity: a row is written
only if complete and valid (all columns present, required fields set, BUY/SELL, whole
positive qty, positive finite price, real date not in the future, HH:MM, known product,
valid symbol), and each row is its own transaction, so cancel/crash/DB error never leaves
a half-written row. Re-uploads skip rows identical to stored legs. Template at
`/api/journal/imports/template.csv`. Bad header/encoding fails at once with 400.

**All tables** are click-to-sort (numeric aware, ▲/▼, survives re-render) via `base.html`.

**Logging**: every module uses `logging.getLogger(__name__)`. INFO logs startup, DB choice,
logins, downloads, scan/backtest summaries, every `/api` request with timing
(`groww_claude.access`), journal/watchlist/decision changes, retries and errors (with
traceback for unhandled ones). DEBUG adds each Groww call with timing.

**Debugging**: `GROWW_TRACE=1 uv run groww-claude` logs each stage of startup and every
request (route, DB connect, cache status/download/write/read, Groww API with rate wait,
strategy compute, labelling, alerts, render) with timings. DEBUGGING.md walks the full flow
with file:line refs and debugger setup. New stages: `with trace.span("name", k=v) as sp:`.
Never pass secrets as attributes.

## How to extend

- **Strategy**: new file in `strategies/`, subclass `Strategy`, `@register`, set `slug`,
  `name`, `description`, `params` (Param list → form fields), `indicators`, implement
  `compute(bars)` returning `signal` (+1/−1/0) and `side`; optionally override
  `lookback_days`, `size`, `square_off`. It appears everywhere automatically. Full example in
  README "Adding a strategy". Subclass an existing strategy for variants.
- **Data source**: implement `fetch(symbol, start, end) -> list[Bar]` with `name` and
  `max_days_per_request`; `register_source(SourceSpec(name, label, factory, uses_api))`.
- **News source**: class with `name` and `fetch(start, end) -> list[NewsRecord]` (ticker already
  resolved), `register_news_source(name, factory)`, then list it in `[scanner] news_sources`.
- **Next-open model**: subclass `forecast.base.OpenModel` in a module of `forecast/`,
  `@register_model`, implement `predict(train, today) -> price` (train = earlier sessions with
  `gap`; never peek at `today["next_open"]`). Appears in the dropdown and comparison.
- **Prediction agent**: new tool = function in `packages/prediction-agent/.../tools.py`
  listed in `TOOLS`; new target = `contract.Target` value + prompt branch. Contract changes:
  add optional fields, bump `CONTRACT_VERSION` for breaking ones. Keep the package free of
  app imports; the app adapts to the agent, never the reverse.
- **Feature/page**: domain module (testable without Flask) + `web/<feature>.py` blueprint
  listed in `web/__init__.py` + template (use `_controls.html` macros).

## Conventions

- Tests for every behaviour change; keep `uv run pytest`, ruff and pre-commit clean.
- Line length 100, ruff rules E,F,I,B,UP,SIM.
- Times are IST; market 09:15–15:30 weekdays; holidays simply return no candles.
- UI copy is plain English; amounts in ₹ with Indian grouping.
- After code changes, restart the server (templates are cached when debug is off).
- When checking UI changes that write data, use a throwaway instance
  (`DATABASE_URL=sqlite:///… FLASK_PORT=5099 uv run groww-claude`) rather than the real DB.
