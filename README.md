# SignalDesk (groww-claude)

Intraday signals · Backtests · Journal.

A local, **read-only** trading workbench for a Groww account, built with Flask and the official
[`growwapi`](https://pypi.org/project/growwapi/) SDK. It never places, modifies or cancels orders.

- **Dashboard:** profile, funds/margins, holdings, positions
- **Watchlists:** named lists stored in the database. Groww's Trade API has no watchlist
  endpoint, so lists can't be pulled from the Groww app; you can import them from your
  holdings, today's positions, or a CSV file instead
- **Strategies:** one live page per strategy (side panel), with green/red ticker tiles,
  alerts, position sizing and a 5-minute candle chart; refreshes every 5 min in market hours
- **Backtest:** run any strategy on a watchlist and date range with 5-minute Groww data
- **Trade journal:** record each buy and sell separately (partial exits, selling days later),
  see open positions and realised P&L (matched first in, first out), edit any entry, and
  convert an intraday buy to MTF. Upload a CSV of entries (runs in the background with a
  progress bar; only complete, valid rows are saved, the rest are listed with the reason
  and can be downloaded to fix and re-upload; re-uploading skips rows already saved)

## Setup

```bash
uv sync                      # create .venv and install deps (incl. dev tools)
uv run pre-commit install    # ruff + secret-file guard on every commit
```

Credentials are read at runtime from the `keys` file in this folder:

```
API-key: <your Groww API key>
API-secret: <your Groww API secret>
```

or from `GROWW_API_KEY` / `GROWW_API_SECRET` (env or `.env`). Both `keys` and `.env` are git-ignored
and blocked by a pre-commit hook. Approval-type keys must be approved daily in Groww's
Trading APIs settings; the app re-authenticates automatically when the daily token expires.

## Database (Postgres)

One-time install, using Homebrew:

```bash
brew install postgresql@17
```

```bash
brew services start postgresql@17
```

```bash
/usr/local/opt/postgresql@17/bin/createdb groww
```

The app creates its tables on first run.

### No Postgres? Use SQLite

Choose the database in `config.toml`:

```toml
[database]
backend = "auto"        # "postgres", "sqlite", or "auto"
postgres_url = "postgresql+psycopg://localhost/groww"
sqlite_path = "data/groww.db"
```

- `postgres`: Postgres only (shows an error if it isn't running)
- `sqlite`: a local file at `sqlite_path`, nothing to install
- `auto` (default): Postgres if it's reachable, otherwise SQLite

The side panel shows which database is in use. Postgres and SQLite are separate databases, so
watchlists and journal entries don't move between them when you switch. `DATABASE_URL` in the
environment overrides the file. `config.toml` also holds the port and the default data source.

### Downloading only missing candles

Candles are cached in the database per ticker. With `cache_mode = "incremental"` (default,
`[data]` in `config.toml`) the app only asks Groww for what it doesn't have:

- past days never downloaded, grouped into runs of consecutive missing days (days already
  stored are never re-requested, even if they sit between missing ones), up to
  `max_days_per_request` days (Groww's max is 30) per request;
- for today (or any day stored mid-session), only the candles after the last stored one,
  and no request at all if no new 5-minute candle has closed yet.

Set `cache_mode = "refresh"` to re-download the full range every time. The backtest summary
and the strategy page show how many Groww requests were made.

### Groww API rate limits

Groww limits each request *type* separately (shared by every API of that type). The app
enforces these before sending anything, on top of an overall cap of 8 requests/second:

| Type | Used for | Default (per second, per minute) |
|---|---|---|
| auth | daily access token (Groww also caps it at 150/day) | 5, 30 |
| live_data | LTP / quotes | 10, 300 |
| non_trading | profile, holdings, positions, margin | 20, 500 |
| historical | 5-minute candles (not documented by Groww, so a cautious guess) | 3, 100 |

If Groww still answers "rate limit breached", the request waits and retries (1s, 2s, 4s, 8s)
and other requests of that type pause too. All of this is in `config.toml` under `[groww]`
and `[groww.limits]`. Candles are fetched in 30-day blocks (Groww's maximum for 5-minute
data), so a backtest needs only one or two requests per ticker.

## Market data

Strategy pages and backtests need Groww's historical candle API. If your API key returns
"Access forbidden", enable market/historical data access for it on Groww. Until then, pick
**Sample (synthetic)** in the Data dropdown (or start with `DATA_SOURCE=sample`) to try
everything with generated candles. Sample and real candles are stored separately.

## Prediction agent

`/prediction-agent` (sidebar, Analysis). A Claude agent predicts each ticker's next opening
price, with a likely range, a confidence level and its reasoning. It starts from the
Next-day open models and their walk-forward records, and can search for news if you allow it.

The agent is a **separate, standalone package and process**: `packages/prediction-agent/`
(see its README for the contracts, config and auth). It never imports this app. This app
only builds its input (`src/groww_claude/prediction.py`: daily sessions and the last
session's 5-minute candles from the candle cache, every next-open model as a baseline, and
NIFTY as context) and sends it over HTTP.

```bash
uv run prediction-agent check    # once: confirms your Claude subscription login is used
uv run prediction-agent serve    # terminal 1: the agent, http://127.0.0.1:5051
uv run groww-claude              # terminal 2: the app, http://127.0.0.1:5050
```

- **LLM calls use your Claude subscription** (the Claude desktop app's account), never an
  API key. The agent drops `ANTHROPIC_API_KEY` and similar variables from its own process,
  loads no `~/.claude` settings, and stops before any model call unless Claude Code reports
  that no API key is in use. If `check` fails, run `claude`, then `/login` once.
- **Page**: watchlist or symbols, data source, training window / backtest sessions /
  tolerance (shared with Next-day open), an optional "search the web" box and notes. The
  page shows the agent's status, its summary and caveats, and per ticker: predicted open,
  change, likely range, confidence, which model it leaned on, and why. Recent runs can be
  reopened. A run takes roughly 20–60 s.
- **Config**: this app's `config.toml` `[prediction_agent]` has `url` (env
  `PREDICTION_AGENT_URL` wins), `context_symbols` and `intraday_bars`. The agent's own
  settings (model, effort, port, limits, logging, trace) live in
  `packages/prediction-agent/config.toml`. Debugging it: `PREDICTION_AGENT_TRACE=1 uv run
  prediction-agent serve` and `packages/prediction-agent/DEBUGGING.md`.
- API: `GET /api/prediction-agent/health`, `POST /api/prediction-agent/jobs`
  `{"watchlist" | "symbols", "source", "params", "web_search", "notes"}`,
  `GET /api/prediction-agent/jobs[/<id>]`. Read-only. This app saves nothing, and the agent
  logs its runs to `packages/prediction-agent/data/predictions.jsonl`.

## Start the server

From the project folder:

```bash
cd ~/stock-market/groww-claude
uv run groww-claude
```

Then open http://127.0.0.1:5050. The server only listens on your own machine.
To use another port, change `port` in `config.toml` (or run `FLASK_PORT=8000 uv run groww-claude`).

To run it in the background and keep your terminal free:

```bash
nohup uv run groww-claude > server.log 2>&1 &
```

## Stop the server

- **Started in the foreground:** press `Ctrl+C` in that terminal.
- **Running in the background (or you're not sure where):** stop whatever is listening on port 5050:

```bash
kill $(lsof -ti tcp:5050)
```

Check it's stopped (no output means nothing is running):

```bash
lsof -i tcp:5050
```

If it refuses to stop, force it with `kill -9 $(lsof -ti tcp:5050)`.

## Logging

Logs go to the terminal and to `logs/groww-claude.log` (rotated at ~5 MB, 5 old files
kept; `logs/` is git-ignored). Configure it in the `[logging]` section of `config.toml`:

- `level`: `INFO` (default) logs logins, candle downloads, scans, backtests, each `/api`
  request with timing, journal/watchlist/decision changes, and every error.
  `DEBUG` adds every Groww API call with its duration.
- `[logging.levels]`: per-module levels, e.g. `"groww_claude.broker" = "DEBUG"` to trace
  only Groww calls.
- `console`, `file` (`""` turns the file off), `max_bytes`, `backup_count`, `format`.

The Groww API key, secret and anything that looks like an access token are masked as
`***` before any line is written. In code, every module just uses
`log = logging.getLogger(__name__)`; `logging_setup.py` decides where it goes.

## Debugging and trace mode

```bash
GROWW_TRACE=1 uv run groww-claude                     # every stage of every request, timed
GROWW_TRACE=1 GROWW_TRACE_SQL=1 uv run groww-claude   # plus each SQL statement
```

Each request prints as an indented tree tagged `[req N]`: route, DB connect, cache status /
download / write / read, Groww login and API calls (with rate-limit wait), strategy compute,
signal labelling, alerts, template render, with durations. Also settable as `[debug] trace`
in `config.toml`; off by default. [DEBUGGING.md](DEBUGGING.md) walks through the whole flow
from startup to response with file:line references, and covers VS Code (`.vscode/launch.json`),
PyCharm and `breakpoint()` debugging. `python -m groww_claude` runs the server too.

## Dev

```bash
uv run pytest
uv run ruff check . && uv run ruff format .
```

## Architecture

The code is split so each kind of change touches one place:

```
src/groww_claude/
  strategies/        Strategy plug-ins. base.py = interface, __init__.py = registry
    sma_cross.py         watchlist-sma-cross
    sma_volume_cross.py  watchlist-sma-volume-cross (extends sma_cross via buy_filter())
    vwap_reins.py        vwap-reins (built from the intraday toolkit below)
    intraday/            reusable pieces: indicators (VWAP, EMA, opening range, relative
                         volume, turnover), entries (pluggable registry), exits (target /
                         stop / square-off walker), risk (per-trade sizing, per-stock caps)
  forecast/          Next-day open forecast (not a strategy, no signals): models registry
                     (__init__.py, base.py OpenModel), features.py (one row per session),
                     models.py (previous close, last-30-min VWAP, median gap, ridge),
                     walkforward.py (walk-forward backtest + hit-rate/error stats),
                     service.py (run over tickers), page.py (page settings)
  scanner/           News + volume scanner: nse.py (public NSE data), news.py (news source
                     registry, routine filter), calendar.py, volume.py, rules.py, store.py,
                     service.py (catch-up, background loop, page data)
  intraday_scan/     Terminal scanners (`intraday-scan`): nse_files.py (dated NSE files, AMFI),
                     actions.py (splits, bonuses), daily.py (daily candles), indicators.py,
                     filters.py, prepare.py, preopen.py, gap.py, radar.py, runner.py, cli.py
  portfolio.py       Rules across tickers (daily loss cap), used by backtests and live scans
  marketdata.py      Candle sources (registry) + database cache (incremental downloads)
  broker.py          Read-only Groww client: rate limits per request type, retries
  signals.py         Labels raw signals as BUY / SELL (exit) / SHORT, same for all strategies
  live.py            Ticker tiles, alerts and chart data for any strategy
  backtest.py        Backtester for any strategy (long, optional shorts)
  charges.py         Trading charges (rates from config.toml)
  journal.py         Trade journal: buy/sell entries, FIFO matching, MTF
  journal_import.py  Journal CSV upload: row-level validation, one transaction per row
  jobs.py            Background jobs with progress (used by the journal upload)
  decisions.py       Taken / Not taken records
  watchlist.py       Watchlists
  config.py, db.py, services.py   settings, tables, shared services
  logging_setup.py   logging from config.toml, secret redaction
  web/               One Flask blueprint per feature (pages, account, watchlists,
                     strategies, decisions, journal); web/common.py = shared helpers
  templates/         Pages. _controls.html, _params.html, _chart.html = shared pieces
```

Rules of thumb: strategies only turn candles into BUY/SELL signals; everything else
(labelling, sizing, alerts, charts, backtests, charges) is generic and works for every
strategy. Web code never mentions a specific strategy or data source.

### Adding a strategy

1. Create `src/groww_claude/strategies/my_strategy.py`:

```python
from . import register
from .base import BUY, NONE, SELL, Indicator, Param, Strategy


@register
class MyStrategy(Strategy):
    slug = "my-strategy"  # URL: /strategies/my-strategy
    name = "My strategy"  # side panel + dropdowns
    description = "One or two sentences shown on its page."
    params = [  # become form fields on its page and in Backtest
        Param("ema_length", "EMA length", 9, "int", 2, 200),
        Param("capital", "Capital per ticker (₹)", 300_000, "float", 1),
        Param("square_off_time", "Intraday square-off", "15:20", "time"),
    ]
    indicators = [Indicator("ema", "EMA", "#f5a623")]  # drawn on charts, shown on tiles

    def lookback_days(self) -> int:  # history needed to warm up indicators
        return 2

    def compute(self, bars):
        df = bars.copy()
        df["ema"] = df["close"].ewm(span=self.settings["ema_length"]).mean()
        df["signal"] = NONE
        df.loc[df["close"] > df["ema"], "signal"] = BUY  # your entry rule
        df.loc[df["close"] < df["ema"], "signal"] = SELL  # your exit rule
        df["side"] = df["signal"].where(df["signal"] != NONE).ffill().fillna(SELL).astype(int)
        return df
```

2. Restart the server. It appears in the side panel with its own live page (tiles,
   alerts, chart, Taken/Not taken, short-sell toggle, auto-refresh), in the Backtest
   dropdown with its params, and in the journal's strategy list. No other file changes.

Useful hooks on `Strategy`: `size(price)` (default: `capital` ÷ price),
`square_off()` (default: the `square_off_time` param or 15:20), `lookback_days()`,
`reference_symbols()` / `use_references()` (load e.g. an index for a market filter),
`daily_loss_cap()` (₹ across all tickers, applied by `portfolio.py`). `compute()` may also
return `quantity` (on BUY bars), `exit_price` and `exit_reason` (on SELL bars) to size
entries and price stop/target exits; backtests and live alerts use them when present.
Params can be `kind="choice"` (a dropdown), and `config.toml` `[strategies."<slug>"]`
sets default values for any strategy's params.
To build a variant of an existing strategy, subclass it, as `sma_volume_cross.py` does.

### Adding a data source

Implement `fetch(symbol, start, end) -> list[Bar]` with a stable `name` and
`max_days_per_request`, then register it in `marketdata.py` (or any imported module):

```python
register_source(SourceSpec("mysource", "My data", lambda broker: MySource()))
```

It shows up in every Data dropdown and is cached in the database like Groww data.

### Adding a feature/page

Add a template, then a module in `web/` with a `bp = Blueprint(...)`, and list it in
`web/__init__.py`. Put the logic in its own module next to `journal.py`/`decisions.py`
so it can be tested without Flask.

## watchlist-sma-cross rules

- SMA (default 20) of 5-minute closes, running continuously across days.
- **BUY alert:** green candle that crosses the SMA and closes above it.
- **SELL alert:** red candle that crosses the SMA and closes below it.
- No alerts from candles starting before 09:25 (configurable).
- Tile colour = side of the latest alert (before any alert: price vs SMA).
- Size = floor(₹3,00,000 ÷ price) per ticker.
- Backtest: enter at the BUY candle's close; exit at a SELL candle's close or the 15:20
  candle, whichever is first. Long only.

## Watchlist SMA-Volume cross

Same rules as watchlist-sma-cross, plus one filter on buys: the green candle's volume must
be greater than the combined volume of the previous 3 candles (configurable as
"Volume vs previous N candles"). Sell alerts are unchanged. It lives in
`strategies/sma_volume_cross.py` and reuses the SMA cross code through its `buy_filter()` hook.

## VWAP Reins

Long-only intraday (`strategies/vwap_reins.py`). Alerts only: you trade manually, intraday
only, never converted to delivery.

1. **Universe:** watchlist tickers with average daily turnover ≥ ₹25 crore (last 10 days)
   and relative volume ≥ 1.2x (today's volume so far vs the same time on the last 10 days).
   Set either threshold to 0 to switch it off.
2. **Market filter:** longs only while the index (`NSE_NIFTY` by default) is above its
   session VWAP or its 20-EMA on 5-minute bars (also: VWAP only, EMA only, both, off).
   Indices have no volume, so their "VWAP" is the running average of the typical price.
   No index data = no entries.
3. **Entry** (pick in the "Entry" dropdown, default from config.toml):
   - *VWAP pullback* (default): price was above a rising VWAP, a candle's low came within
     10 bp of VWAP (or below) in the last 3 candles without closing below it, then a green
     candle closes above VWAP and above the previous candle's high. Buy at that close.
   - *Opening-range break + volume*: first close above the first 15 minutes' high, on a
     green candle with volume ≥ 1.5x the average of the previous 10 candles.
   Entries only between 09:30 and 14:45.
4. **Exit:** target at 2x the stop distance (risk:reward 1:2; set "Target ÷ stop
   distance", or switch "Target" to a fixed bp target, 20 bp by default); stop at the pullback low (or VWAP, or the
   tighter of the two), moved up to at most 25 bp below the entry; forced square-off at
   15:15 (close of the 15:10 candle). If a candle hits both stop and target, the stop is
   assumed; a gap past a level fills at the open.
5. **Risk:** quantity = per-trade loss limit (₹1,000) ÷ (entry − stop), capped by the max
   position per stock (₹3,00,000); at most 2 entries per stock per day; no re-entry in a
   stock after a losing trade that day (optional); one position per stock, never added to;
   daily loss cap (₹3,000) across all tickers: after closed trades lose that much, later buy
   calls that day are suppressed (shown as a note on the live page, counted in backtests).

To add another entry: subclass `EntrySignal` in `strategies/intraday/entries.py` and
decorate it with `@register_entry`; it appears in the dropdown automatically.

## Next-day open

`/next-open` (sidebar, Analysis). For each ticker it predicts the **next session's opening
price** from 5-minute candles only, and backtests that prediction walk-forward.

- **Data**: the last `window_days` closed sessions (default 30) train each prediction.
  Today counts as closed only after 15:30 IST; before that, the forecast is for today's open
  and the actual open is shown next to it.
- **Models** (dropdown; all are scored side by side):
  *Previous close* (baseline: open = last price), *Last-30-min VWAP* (close to NSE's official
  close), *Close + median gap*, and *Ridge regression on gap* (default): the overnight gap
  fitted on end-of-day features (session return, last 30 minutes' return, close vs VWAP and
  vs last-30-min VWAP, close position in the day's range, the session's own opening gap),
  refitted each day with ridge shrinkage and clipped to gaps seen in training.
- **Backtest**: for each of the last `test_days` sessions (default 30), the model sees only
  the window before it, predicts, and is scored against the real open. Reported: hit rate
  within ±`tolerance_pct` (default **0.05%**) and at ±0.1/0.25/0.5/1%, mean / median / 80th
  percentile absolute error, bias, gap-direction accuracy, and how each model compares with
  the previous-close baseline. Per ticker, a "typical miss" band comes from its own errors.
- **Honesty**: overnight gaps come mostly from news and global markets after the close,
  which candles can't see, so expect ±0.05% (a few price ticks) to be hit rarely; the page
  says so in a verdict line. Picking the model that tops the comparison table is itself
  fitting; check it on another period. Sample data proves the logic, not the accuracy.
- **Defaults** in `config.toml` `[next_open]` (`model`, `window_days`, `test_days`,
  `tolerance_pct`, `ridge_lambda`). Adding a model: subclass `forecast.base.OpenModel`,
  implement `predict(train, today) -> price`, decorate with `@register_model` in any module
  of `forecast/`. It appears in the dropdown and the comparison automatically.
- API: `POST /api/next-open` `{"watchlist" | "symbols", "source", "params": {...}}`.
  Read-only: no orders, nothing saved.

## News + volume scanner

`/scanner` (sidebar, Analysis). Shortlists Nifty 500 stocks that have **fresh news and unusually
high volume**. Plain rules, no LLM; alerts only, no orders. Requirements and answers:
`docs/news-volume-scanner-requirement-gathering.md`.

- **Rules** (main list = all of them): a non-routine announcement since the previous close
  (15:30 IST); volume so far today at least 2x the 20-session average *by the same time of day*;
  market cap above ₹30,000 crore; price above the previous official close. Market cap, volume
  multiple and "only up" can be changed on the page (saved in the database).
- **Tabs**: *News + volume* (the main list; after the close also news that counts for the next
  session), *Unusual volume* (every stock at unusual volume, with or without news, showing volume
  today and usual volume by the same time; market cap and price filters apply) *Saved
  shortlists*, and *Stock lookup* (any NSE ticker: today's volume against each of the last 20
  sessions by the same time; works whatever is being scanned). "Show failing tickers" adds the stocks that miss a rule, with reasons.
- **Stocks to scan**: the Nifty 500, or only one of your watchlists (its stocks may be outside the
  Nifty 500; all are checked every 5 minutes). While a watchlist is chosen, other stocks aren't
  scanned or shortlisted. BSE-only entries are skipped and named on the page.
- **News**: NSE's corporate announcements, fetched every 5 minutes as JSON from the date-range
  search behind NSE's announcements page. It is public but not a documented API, so a failure is
  shown on the page and retried. Routine filings (trading window, newspaper copies, postal
  ballots, ...) are ignored; the lists are in `scanner/config.py`.
- **Restart**: the scanner runs while the server is up. After any downtime it fetches all news
  since its last successful sync (up to `catchup_days`), completes the last session's readings
  and downloads the history the next session needs.
- **Volume checks**: stocks with news every 5 minutes, other large companies every 15, the rest
  every 30, within `requests_per_minute`. The first run downloads history for all 500 stocks and
  takes about 10 minutes. If Groww refuses (e.g. the key isn't approved today) it pauses and
  retries with growing gaps; **Scan now** retries at once.
- **Notifications** need the page open in a browser tab, during market hours: one per stock per
  day, and another only when newer news arrives.
- **Messages and activity**: clicking the notifications button or **Scan now** shows a message on
  the page, and another when that scan finishes. Clicks, results and new shortlist entries go to
  the app log and to *Recent activity* on the page (last 50 since the server started).
- **Saved shortlists**: each stock as it looked when it first made the list, then the day's
  official close and the latest one.
- **Market caps and closes** come from NSE's daily file (previous trading day).
- Settings: `config.toml` `[scanner]`. A news site = a class with `fetch(start, end)` registered
  with `register_news_source` in `scanner/news.py`.

## Intraday scanners (terminal)

Gap scanner and volume radar for NSE intraday trading: they only find and alert, never order.
Request and plan: `new-specs/spec1.md`. **Built so far: steps 1 to 3 (daily data, filters, gap scan, volume radar).**
They run on their own: SignalDesk (the web app) doesn't need to be open.

```bash
uv run intraday-scan run                         # everything, at the right times, until Ctrl-C
uv run intraday-scan radar                       # one volume radar round, 9:20 to 15:15
uv run intraday-scan prepare                     # the next session (today until the close)
uv run intraday-scan prepare --date 2026-12-10   # a past session, with only earlier data
uv run intraday-scan gap                         # after 9:12 on a trading day
uv run intraday-scan shortlist PAYTM BOSCHLTD    # the 1 to 3 names you chose for the day
```

### Running by itself (`run`)

- Start it once, before 8:45 on a trading day or the evening before, and leave it. It skips weekends
  and NSE holidays and carries on the next session until you press Ctrl-C.
- **8:45** checks the Groww login and downloads missing past candles. **9:12** gap scan (saves the
  pre-open quantities). **9:20 to 15:15** volume radar every 5 minutes.
- **Every trading day** approve the API key on Groww. Once, put `GROWW_API_KEY` and
  `GROWW_API_SECRET` in `.env`. The gap scan needs neither.
- A failure is shown and tried again after 1, 2, 4... up to 15 minutes. The other scan carries on.
- The computer must stay awake and online: `caffeinate -i uv run intraday-scan run` stops it from
  sleeping while the lid is open. After a sleep it continues with the newest round.
- Started late, it runs the gap scan at once and joins the radar at the current time.

### Volume radar

- **Rules**: passes the common filters, volume since 9:15 at least `volradar_multiple` (2x) the average
  by the same time over the last 20 sessions, and at least `volradar_min_move_pct` (2%) up or down
  from NSE's previous close. Past volumes and prices are adjusted for splits and bonuses.
- **Data**: closed 5-minute Groww candles from the shared cache, at most `candle_requests_per_minute`
  (30) requests. If the key can read live prices, only stocks that have moved are checked. If not,
  all are, which takes 4 to 5 minutes a round. "Up to" is the end of the last candle counted.
- **Stops at 15:15**: until 6 Dec 2026 F&O stocks had an earlier closing auction, so later volumes
  aren't comparable.
- **Old or missing candles**: named under the table. If more than 10% of the stocks checked (and
  more than 2) can't be read, the round stops with an error.
- **Saved**: `radar.csv` (newest round) and `radar_all.csv` (every round of the day).

### Gap scan

- **When**: just after 9:12, once pre-open orders are matched. NSE keeps the result until about 9:00
  on the next trading day, so a later run still works. **It must run every trading day** (`run` does
  this): that is what saves the pre-open quantities. A missed day can't be recovered.
- **Rules**: passes the common filters and opens at least `gap_min_pct` (2%) away from the previous
  close, which is adjusted for a split or bonus effective that day.
- **`preopen_min`** is 0 (not chosen), so nothing is dropped for low pre-open quantity. Choose it
  after 2 to 3 weeks of saved sessions (table `preopen_snapshots`).
- **Ranking**: pre-open quantity as % of average daily volume, until 20 earlier sessions are saved.
  Then pre-open quantity against its own 20-session average.
- **CANDIDATE** = a non-routine NSE filing since the previous close. This uses `/scanner`'s list of
  routine filings, so an unimportant filing can still count: read the headline.
- **Columns**: Nifty and sector are opening changes. `n/a` = NSE hasn't updated them; `no index` =
  no matching sector index. Band `none` = no fixed circuit limit.
- **Saved**: every result in `data/scans/<session>/gap.csv`, your names in `shortlist.csv`.

A new scan = a `Scan` subclass with `@register` in its own `intraday_scan/` module (see `base.py`).
With `first_run` (and `every`, `last_run`) set, `run` includes it too.

### Daily data and filters (`prepare`)

The gap scan does this step itself; run it alone to see the filters.

- **When**: any time after NSE publishes the last session's files (in the evening) and before the
  session. If a file isn't out or looks wrong, the command stops with an error.
- **Output**: how many Nifty 500 stocks pass each filter, stocks that can't be judged, flags, and
  every stock with its reasons in `data/scans/<session>/stocks.csv`.
- **Filters** (`config.toml` `[intraday_scan]`): price ₹10 to 20,000, 20-session average volume above
  10 lakh, ATR(14) at least 2% of price, market cap at least ₹30,000 crore, not trade-to-trade. A
  missing market cap is flagged and doesn't drop the stock.
- **Flags**: ASM/GSM stage, splits and other corporate actions, missing data.
- **Splits and bonuses**: NSE's files aren't adjusted, so earlier prices and volumes are rescaled.
  For rights issues and demergers only the overnight jump is left out of the ATR.
- **Storage**: NSE's dated files in `data/nse` (downloaded once), daily candles in the `candles`
  table (source `nse`, interval `1day`). `preopen_snapshots` holds each day's pre-open results.
- **No Groww login**: this step uses NSE and AMFI only. The radar reads `GROWW_API_KEY` and
  `GROWW_API_SECRET` from environment variables or `.env`, never from the `keys` file.
- **Past dates** use today's Nifty 500 members, because NSE has no dated list.
- In SignalDesk: **Intraday scans** (`/intraday-scans`, under Analysis) shows the newest saved
  results, the shortlist, whether the scanner is running and its last messages, and earlier
  sessions. Tick the scanners you want at the top: each gets its own panel, and "In all ticked
  scanners" lists the tickers found by every one of them. It reads `<scan>.json` files in `data/scans/<date>/` and never starts a scan, so
  `intraday-scan run` must be running for new results; SignalDesk itself can be closed.
- Only one `intraday-scan run` can run at a time.
- Log: `logs/intraday-scan.log`.

## Backtest charges

Backtests subtract Groww's intraday equity charges by default (untick "Include Groww charges"
to see gross results): brokerage (0.1%, max ₹20, min ₹5 per order), STT (0.025% sell),
stamp duty (0.003% buy), exchange fee, SEBI fee, NSE IPFT and 18% GST. The results show
gross P&L, total charges with a breakdown, and net P&L. The rates are in the `[charges]`
section of `config.toml`, so you can update them if Groww changes its pricing.
