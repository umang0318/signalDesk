---
name: add-groww-strategy
description: Add a new trading strategy to Umang's SignalDesk Groww app (groww-claude): spec, pluggable code, backtest/live/chart wiring, tests and docs.
---

# Add a strategy to SignalDesk (groww-claude)

Self-contained guide: everything needed to add a strategy is below. Do **not** open other
strategy modules for reference. Open only the toolkit/base file you are about to extend, and
only if the interface below isn't enough.

App: Python 3.12, Flask, uv, growwapi. Folder: `/Users/umangvarshney/stock-market/groww-claude`.
Package: `src/groww_claude/`. The UI is "SignalDesk".

## Hard rules

- **Alerts only, read-only broker.** Never add code that places, modifies or cancels orders.
  "Paper / dry-run" means alerts plus backtests. Never convert intraday to delivery.
- **Never open, print, log or commit `keys` or `.env`.** Don't touch `data/` or `logs/`.
- **Longs only.** Umang does not short sell. Never make a strategy depend on shorts.
- **Modular.** Strategy-specific code lives only in `strategies/`. Generic modules
  (`live.py`, `backtest.py`, `signals.py`, `portfolio.py`, `web/`, `templates/`) never
  name a strategy. Extend them with hooks or optional columns, never `if slug == ...`.
- **Must run without live prices.** Live quotes may return "Access forbidden", so work from
  5-minute historical candles and the `sample` data source.
- Server binds to 127.0.0.1. Ask before anything irreversible or outward-facing.
- Don't commit unless Umang asks.

## 1. Turn the prompt into a spec

Umang describes a strategy in five parts. Map each one before coding:

| Part | Implement as |
|---|---|
| Universe (watchlist, liquidity, relative volume…) | boolean per-bar columns in `compute()`. Tickers come from the app's local watchlists (Groww has no watchlist API) |
| Filter (index/market condition) | `reference_symbols()` + `self.references` and `indicators.align()`. **No reference data means no entries.** |
| Entry ("pick one first") | an `EntrySignal` registered in `strategies/intraday/entries.py`. The first one is the default; the others are selectable through a `choice` Param + config |
| Exit (target / stop / time) | `intraday.exits.walk()` with a `Bracket`. Exits are priced inside the candle |
| Risk (per-trade loss, per-stock cap, daily cap, no averaging down) | `intraday.risk.RiskLimits` + the `daily_loss_cap()` hook |

When something is ambiguous, implement the most likely reading and state it in the reply.
Every threshold becomes a Param with a sensible default, expressed in bp, ₹, candles or HH:MM.

## 2. Interfaces (as implemented in the repo)

### `strategies/base.py`

```python
BUY, SELL, NONE = 1, -1, 0

@dataclass(frozen=True)
class Param:  # becomes a form field on the live page and in Backtest
    name: str; label: str; default: Any
    kind: str = "int"          # int | float | time ("HH:MM") | str | choice
    min: float | None = None; max: float | None = None
    help: str = ""             # tooltip
    choices: tuple[tuple[str, str], ...] = ()  # kind="choice": (value, label) -> dropdown

@dataclass(frozen=True)
class Indicator:  # a compute() column drawn as a chart line and shown on tiles
    column: str; label: str; color: str = "#2962ff"

class Strategy(ABC):
    slug: ClassVar[str]; name: ClassVar[str]; description: ClassVar[str]
    params: ClassVar[list[Param]]; indicators: ClassVar[list[Indicator]] = []
    settings: dict  # coerced param values (form > config.toml > Param.default)

    def compute(self, bars: pd.DataFrame) -> pd.DataFrame: ...  # abstract
    def lookback_days(self) -> int            # trading days of warm-up history (default 3)
    def square_off(self) -> time              # candle START whose close is the exit time
    def size(self, price: float) -> int      # default: settings["capital"] // price
    def reference_symbols(self) -> list[str]  # e.g. ["NSE_NIFTY"]; loaded for the same dates
    def use_references(self, frames)          # default stores them in self.references
    def daily_loss_cap(self) -> float | None  # ₹ across all tickers per day; None = off
```

`bars` is a DataFrame of 5-minute OHLCV (`open high low close volume`). Its index is a naive
IST DatetimeIndex of bar start times and spans several days, including warm-up days.

### What `compute()` must return

A copy of `bars` with these columns:

- `signal`, required: BUY on the entry candle (fills at its close), SELL on the exit candle,
  otherwise NONE. A SELL only follows a BUY from the same day. One position per ticker.
- `side`, required: BUY or SELL per bar, the tile colour before or between calls. Use SELL
  when the stock fails the universe or filter, because SELL-side tiles are hidden by default.
- Optional columns that generic code uses automatically:
  - `quantity` on BUY bars: shares to buy, instead of `size()`
  - `exit_price` and `exit_reason` on SELL bars: the fill (stop or target level) and its
    reason, shown in backtests, the alert table and chart labels
  - `stop` and `target` on BUY bars: drawn on the chart as red and green dashed lines, with
    "Sell: stop" and "Sell: target" price lines and tile text for open trades
  - every `Indicator.column`

### Square-off timing

Exiting at HH:MM means the square-off candle is the one starting 5 minutes earlier (an exit
at 15:15 is the 15:10 candle). Expose it as Param `square_off_time` ("HH:MM", the exit time)
and override `square_off()` to return `exit − 5 min`.

### Toolkit: `strategies/intraday/` (reuse first, extend if missing)

```python
# indicators.py (per-day logic groups by df.index.date)
session_vwap(df) -> Series             # restarts daily; zero-volume (index) -> running avg of typical price
ema(series, length) -> Series          # continuous across days
opening_range(df, minutes) -> DataFrame[or_high, or_low, or_done]  # NaN until the range ends
avg_turnover_before(df, days) -> Series  # ₹ close*volume per day, previous N days, today excluded
relative_volume(df, days) -> Series    # today's cum volume / avg cum volume at the same time of day
align(reference_df, index) -> DataFrame  # reference bars on the stock's bar times, ffill within the day

# entries.py
@dataclass
class EntryResult: trigger: Series[bool]; stop_ref: Series[float]  # stop_ref = swing low for the stop
class EntrySignal(ABC):
    key: ClassVar[str]; label: ClassVar[str]; params: ClassVar[list[Param]] = []
    def evaluate(self, df, settings) -> EntryResult: ...
@register_entry                      # adds to ENTRIES
entry_choices() -> ((key, label), ...)  # for Param(kind="choice")
entry_params() -> list[Param]           # every registered entry's params (names must be unique)
get_entry(key) -> EntrySignal

# risk.py
@dataclass(frozen=True)
class RiskLimits:
    max_loss_per_trade: float; capital_per_stock: float; max_entries_per_stock: int
    daily_loss_cap: float; reenter_after_loss: bool
    @classmethod
    def from_settings(cls, s)   # reads max_loss_per_trade, capital, max_entries_per_stock,
                                # daily_loss_cap, reenter_after_loss ("yes"/"no")
    def quantity(self, entry, stop) -> int  # min(loss_limit // (entry-stop), capital // entry)

# exits.py
@dataclass(frozen=True)
class Bracket:
    target_bp: float; stop_cap_bp: float; first_entry: time; last_entry: time
    square_off_bar: time; square_off_label: str
stop_price(entry, stop_ref, cap_bp) -> float  # at stop_ref, but within cap_bp and >= 5 bp below entry
walk(df, eligible: Series[bool], stop_ref: Series, bracket, risk) -> DataFrame
    # adds signal, quantity, stop, target, exit_price, exit_reason, in_trade.
    # Exits are checked from the next candle in this order: stop (gap -> open), target
    # (gap -> open), square-off. If one candle hits both, the stop is taken. It holds one
    # position at a time and never adds to it, applies the per-day entries cap and the
    # re-entry-after-loss rule, and resets every day.
```

Generic `portfolio.py` (`cap_daily_loss_trades` / `cap_daily_loss_events`) already applies
`daily_loss_cap()` in backtests and live scans. Don't re-implement it.

## 3. Recipe

1. **Spec**: map the five parts as in section 1, listing Params and their defaults.
2. **Toolkit gaps**: add any missing indicator, entry or risk rule to `strategies/intraday/`
   as a generic, reusable piece with its own docstring. A new entry gets `@register_entry`,
   a unique `key`, and Param names prefixed to stay unique.
3. **Strategy module** `strategies/<snake_name>.py`:

```python
from datetime import datetime, time, timedelta
import pandas as pd
from . import register
from .base import BUY, SELL, Indicator, Param, Strategy, _hhmm
from .intraday import indicators as ind
from .intraday.entries import entry_choices, entry_params, get_entry
from .intraday.exits import Bracket, walk
from .intraday.risk import RiskLimits

@register
class MyStrategy(Strategy):
    slug = "my-strategy"                     # kebab-case; URL /strategies/my-strategy
    name = "My Strategy"
    description = "Plain-English rules in 2-4 sentences. Alerts only."
    indicators = [Indicator("vwap", "VWAP", "#f5a623")]
    params = [
        Param("entry", "Entry", "<default key>", "choice", choices=entry_choices()),
        *entry_params(),
        Param("target_bp", "Target (bp)", 20.0, "float", 5, 100),
        Param("stop_cap_bp", "Max stop distance (bp)", 25.0, "float", 5, 200),
        Param("first_entry_time", "First entry candle", "09:30", "time"),
        Param("last_entry_time", "Last entry candle", "14:45", "time"),
        Param("square_off_time", "Forced square-off", "15:15", "time"),
        Param("max_loss_per_trade", "Per-trade loss limit (₹)", 1000.0, "float", 1),
        Param("capital", "Max position per stock (₹)", 300000.0, "float", 1),
        Param("max_entries_per_stock", "Max entries per stock per day", 2, "int", 1, 20),
        Param("daily_loss_cap", "Daily loss cap (₹, 0 = off)", 3000.0, "float", 0),
        Param("reenter_after_loss", "Re-enter a stock after a loss", "no", "choice",
              choices=(("no", "No"), ("yes", "Yes"))),
    ]

    def lookback_days(self): return 2          # enough for every rolling window
    def square_off(self):
        t = datetime.combine(datetime.min, _hhmm(self.settings["square_off_time"]))
        return (t - timedelta(minutes=5)).time()
    def daily_loss_cap(self):
        cap = float(self.settings["daily_loss_cap"]); return cap if cap > 0 else None
    def size(self, price):                     # tile estimate before any entry
        return RiskLimits.from_settings(self.settings).quantity(
            price, price * (1 - float(self.settings["stop_cap_bp"]) / 10_000))

    def compute(self, bars):
        s, df = self.settings, bars.copy()
        df["vwap"] = ind.session_vwap(df)
        # ...universe / filter columns (a threshold of 0 = filter off)...
        res = get_entry(s["entry"]).evaluate(df, s)
        eligible = res.trigger  # & df["liquid"] & df["index_ok"] ...
        br = Bracket(float(s["target_bp"]), float(s["stop_cap_bp"]),
                     _hhmm(s["first_entry_time"]), _hhmm(s["last_entry_time"]),
                     self.square_off(), f"square-off {s['square_off_time']}")
        df = walk(df, eligible, res.stop_ref, br, RiskLimits.from_settings(s))
        df["side"] = SELL
        df.loc[(df["close"] > df["vwap"]) | df["in_trade"] | (df["signal"] == BUY), "side"] = BUY
        df["side"] = df["side"].astype(int)
        return df
```

   Modules in `strategies/` are auto-discovered. With `@register`, the strategy appears in the
   side panel, gets its own live page (tiles, alerts, Taken/Not taken, auto-refresh, chart),
   appears in the Backtest dropdown, and joins the journal's strategy list. No web or
   template edits are needed.
4. **Config**: add defaults to `config.toml` (they become the form's starting values):

```toml
[strategies."my-strategy"]
# entry options: <key1> (default), <key2>
entry = "<key1>"
```

5. **Generic needs**: if the strategy needs something the hooks don't cover, add a generic
   hook or optional column. Document it in `base.py` and honour it in `backtest.simulate`,
   `live.scan` / `live.chart_data` and `portfolio.py`, so every strategy benefits.

## 4. Output design the UI gives you (just supply the columns)

- **Chart**: BUY/SELL arrows labelled with price and exit reason, e.g.
  "SELL ₹102.00 (target)". Each trade gets a blue line at the buy price, a green dashed
  target line and a red dashed stop line. An open trade also gets "Bought", "Sell: target"
  and "Sell: stop" price lines, and the text under the chart says where to buy and sell.
- **Tiles**: green BUY or red SELL (exit), stop and target for an open buy, and notes such as
  a daily-cap skip.
- **Backtest**: net of Groww charges by default, an exit reason per trade, and the count of
  trades skipped by the daily cap.
- **Copy**: plain English, ₹ with Indian grouping, IST times.

## 5. Tests: `tests/test_<snake_name>.py`

```python
import pandas as pd, pytest
from datetime import date, datetime
from test_app import make_broker
from groww_claude.app import create_app
from groww_claude.backtest import simulate
from groww_claude.strategies import BUY, SELL, get_strategy

def frame(rows, start="2026-11-20 09:15", volume=1000.0):
    idx = pd.date_range(start, periods=len(rows), freq="5min")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx).assign(volume=volume)

def strat(**kw):  # switch off unrelated filters so each test checks one rule
    return get_strategy("my-strategy")({"first_entry_time": "09:15", **kw})

@pytest.fixture
def client(tmp_path):
    app = create_app(make_broker(), f"sqlite:///{tmp_path / 't.db'}", tmp_path / "none.json")
    app.extensions["services"].clock = lambda: datetime(2026, 11, 20, 15, 45)
    return app.test_client()
```

Cover at least these cases:

- each entry fires on its setup and not without it
- target, stop, stop cap, gap through the stop, square-off time and label
  (`simulate(...)` exit_time is the square-off candle)
- sizing from the loss limit and the capital cap
- entries per stock per day, no re-entry after a loss, never adding to an open position
- each universe filter and the reference filter (above, below, and missing data -> no entries)
- daily loss cap, when used
- API on `source=sample`:
  - `GET /strategies/<slug>` renders, with its dropdowns
  - `POST /api/backtest` (`{"strategy","symbols","start","end","source":"sample","params"}`)
    returns only LONG trades, with exits no later than the square-off
  - `GET /api/strategies/<slug>/scan?watchlist=<id>&source=sample` works
  - `GET /api/strategies/<slug>/chart?symbol=X&source=sample` returns `lines`, `markers`
    and `trades`, with stop < entry < target
  - a bad choice returns 400 ("must be one of")
  - a config default is used (`monkeypatch.setenv("GROWW_CONFIG", tmp_toml)`)

Default sample watchlist: `client.get("/api/watchlists").json["data"][0]["id"]`. Every JSON
API returns `{"data": ..., "error": ...}`.

## 6. Verify, document, deliver

1. Run `uv run pytest -q` (every test must pass), then `uv run ruff check .` and
   `uv run ruff format .` (line length 100; rules E, F, I, B, UP, SIM).
2. Backtest a few tickers on sample data and sanity-check the trade count, exit reasons,
   that no exit comes after square-off, and that losses stay near the loss limit. Say that
   sample data shows the logic works, not that the strategy is profitable.
3. Optional: screenshot the chart from a throwaway instance (`DATABASE_URL=sqlite:///tmp.db
   FLASK_PORT=5099 DATA_SOURCE=sample uv run groww-claude`). Never use the real DB.
4. Update the docs:
   - README: architecture tree, a rules section for the strategy, and any new hooks
   - CLAUDE.md: file map, strategy behaviour, config table
   - `prompts`: append Umang's request verbatim, under `=== N. YYYY-MM-DD HH:MM ===`
5. Copy only the changed files into the folder, checking mtimes so Umang's edits aren't
   overwritten.
6. Reply with:
   - the defaults for each part (universe, filter, entry, exit, risk)
   - how to switch options (dropdown or `config.toml`)
   - the test count
   - anything unverified against live Groww, such as reference symbol names
