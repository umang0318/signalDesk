"""vwap-reins: long-only intraday scalps around VWAP, with a market filter and hard
risk limits. Built from the reusable pieces in `strategies/intraday/`.

1. Universe   watchlist tickers that are liquid (average daily turnover) and in play
              (relative volume).
2. Filter     longs only while the index is above its VWAP or its 20-EMA.
3. Entry      pluggable (`intraday.entries`): VWAP pullback (default) or
              opening-range break with volume.
4. Exit       target at 2x the stop distance (risk:reward 1:2; or a fixed bp target);
              stop at the pullback low or VWAP, never more than
              ~25 bp away; forced square-off at 15:15. Intraday only, never carried
              to delivery.
5. Risk       per-trade loss limit (sizes the trade), per-stock fill cap (entries per
              day and capital per stock), daily loss cap across tickers, one position
              per stock and never added to (no averaging down), and by default no
              re-entry in a stock after a losing trade that day.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta

import pandas as pd

from ..watchlist import normalise
from . import register
from .base import BUY, SELL, Indicator, Param, Strategy, _hhmm
from .intraday import indicators as ind
from .intraday.entries import entry_choices, entry_params, get_entry
from .intraday.exits import Bracket, walk
from .intraday.risk import RiskLimits

BAR = timedelta(minutes=5)

INDEX_RULES = (
    ("vwap_or_ema", "Above VWAP or 20-EMA"),
    ("vwap", "Above VWAP"),
    ("ema", "Above 20-EMA"),
    ("both", "Above VWAP and 20-EMA"),
    ("off", "Off (no index filter)"),
)
STOP_BASES = (
    ("pullback_low", "Pullback low"),
    ("vwap", "VWAP"),
    ("tighter", "Tighter of the two"),
)


@register
class VwapReins(Strategy):
    slug = "vwap-reins"
    name = "VWAP Reins"
    description = (
        "Long-only intraday. Trades liquid watchlist stocks with high relative volume, only "
        "while the index is above its VWAP or 20-EMA. Entry: a VWAP pullback (or, if "
        "chosen, an opening-range break with volume). Exit at a target 2x the stop distance "
        "(1:2), a stop at the pullback low or VWAP capped at ~25 bp, or the 15:15 square-off. "
        "Each trade is "
        "sized to the per-trade loss limit; per-stock and daily loss caps apply. Alerts only."
    )
    indicators = [
        Indicator("vwap", "VWAP", "#f5a623"),
        Indicator("or_high", "OR high", "#8e44ad"),
    ]
    params = [
        Param(
            "entry",
            "Entry",
            "vwap_pullback",
            "choice",
            choices=entry_choices(),
            help="Which entry signal to trade. Set the default in config.toml under "
            '[strategies."vwap-reins"].',
        ),
        # Universe
        Param(
            "min_turnover_cr",
            "Min avg daily turnover (₹ crore)",
            25.0,
            "float",
            0,
            help="Liquidity filter: average close x volume per day over the look-back.",
        ),
        Param("liquidity_days", "Turnover look-back (days)", 10, "int", 1, 60),
        Param(
            "min_rvol",
            "Min relative volume (x)",
            1.2,
            "float",
            0,
            50,
            help="Today's volume so far vs the average volume by the same time of day.",
        ),
        Param("rvol_days", "Relative volume look-back (days)", 10, "int", 1, 60),
        # Market filter
        Param(
            "index_symbol",
            "Index",
            "NSE_NIFTY",
            "str",
            help="Index (or index ETF) used for the market filter, e.g. NSE_NIFTY.",
        ),
        Param("index_rule", "Index filter", "vwap_or_ema", "choice", choices=INDEX_RULES),
        Param("index_ema", "Index EMA length (candles)", 20, "int", 2, 400),
        # Entry (shared)
        Param("first_entry_time", "First entry candle", "09:30", "time"),
        Param("last_entry_time", "Last entry candle", "14:45", "time"),
        *entry_params(),
        # Exit
        Param(
            "target_mode",
            "Target",
            "rr",
            "choice",
            choices=(("rr", "Multiple of stop distance"), ("bp", "Fixed bp")),
        ),
        Param(
            "target_rr",
            "Target ÷ stop distance (x)",
            2.0,
            "float",
            0.5,
            10,
            help="With 'Multiple of stop distance': target = entry + this x (entry − stop). "
            "2 = risk:reward 1:2.",
        ),
        Param("target_bp", "Target (bp)", 20.0, "float", 5, 100, help="Used with 'Fixed bp'."),
        Param("stop_basis", "Stop at", "pullback_low", "choice", choices=STOP_BASES),
        Param(
            "stop_cap_bp",
            "Max stop distance (bp)",
            25.0,
            "float",
            5,
            200,
            help="The stop is moved up to this distance below the entry if the pullback "
            "low or VWAP is further away.",
        ),
        Param(
            "square_off_time",
            "Forced square-off",
            "15:15",
            "time",
            help="Open trades are closed at this time (the close of the candle ending then).",
        ),
        # Risk
        Param(
            "max_loss_per_trade",
            "Per-trade loss limit (₹)",
            1_000.0,
            "float",
            1,
            help="Quantity = this ÷ (entry − stop), so a stop-out loses about this much.",
        ),
        Param(
            "capital",
            "Max position per stock (₹)",
            300_000.0,
            "float",
            1,
            help="Fill cap: the position in one stock is never worth more than this.",
        ),
        Param("max_entries_per_stock", "Max entries per stock per day", 2, "int", 1, 20),
        Param(
            "daily_loss_cap",
            "Daily loss cap (₹, 0 = off)",
            3_000.0,
            "float",
            0,
            help="Once the day's closed trades lose this much across all tickers, no new "
            "entries that day.",
        ),
        Param(
            "reenter_after_loss",
            "Re-enter a stock after a loss",
            "no",
            "choice",
            choices=(("no", "No"), ("yes", "Yes")),
        ),
    ]

    # ---------------------------------------------------------------- hooks
    def lookback_days(self) -> int:
        return max(int(self.settings["liquidity_days"]), int(self.settings["rvol_days"])) + 2

    def square_off(self) -> time:
        """The candle whose close is the square-off time (15:15 -> the 15:10 candle)."""
        exit_by = _hhmm(self.settings["square_off_time"])
        return (datetime.combine(datetime.min, exit_by) - BAR).time()

    def reference_symbols(self) -> list[str]:
        if self.settings["index_rule"] == "off":
            return []
        return [self.index_symbol]

    def daily_loss_cap(self) -> float | None:
        cap = float(self.settings["daily_loss_cap"])
        return cap if cap > 0 else None

    def size(self, price: float) -> int:
        """Quantity for a stop at the maximum distance (used for tiles before an entry)."""
        stop = price * (1 - float(self.settings["stop_cap_bp"]) / 10_000)
        return self.risk.quantity(price, stop)

    # ---------------------------------------------------------------- helpers
    @property
    def index_symbol(self) -> str:
        return normalise(str(self.settings["index_symbol"]))

    @property
    def risk(self) -> RiskLimits:
        return RiskLimits.from_settings(self.settings)

    def _bracket(self) -> Bracket:
        exit_by = self.settings["square_off_time"]
        return Bracket(
            target_bp=float(self.settings["target_bp"]),
            target_rr=(
                float(self.settings["target_rr"]) if self.settings["target_mode"] == "rr" else 0.0
            ),
            stop_cap_bp=float(self.settings["stop_cap_bp"]),
            first_entry=_hhmm(self.settings["first_entry_time"]),
            last_entry=_hhmm(self.settings["last_entry_time"]),
            square_off_bar=self.square_off(),
            square_off_label=f"square-off {exit_by}",
        )

    def _index_ok(self, index: pd.DatetimeIndex) -> pd.Series:
        rule = self.settings["index_rule"]
        if rule == "off":
            return pd.Series(True, index=index)
        ref = getattr(self, "references", {}).get(self.index_symbol)
        if ref is None or ref.empty:
            return pd.Series(False, index=index)  # no index data: stay out
        bars = ref.copy()
        bars["vwap"] = ind.session_vwap(bars)
        bars["ema"] = ind.ema(bars["close"], int(self.settings["index_ema"]))
        a = ind.align(bars[["close", "vwap", "ema"]], index)
        above_vwap = a["close"] > a["vwap"]
        above_ema = a["close"] > a["ema"]
        ok = {
            "vwap_or_ema": above_vwap | above_ema,
            "vwap": above_vwap,
            "ema": above_ema,
            "both": above_vwap & above_ema,
        }[rule]
        return ok.fillna(False).astype(bool)

    # ---------------------------------------------------------------- compute
    def compute(self, bars: pd.DataFrame) -> pd.DataFrame:
        s = self.settings
        df = bars.copy()
        df["vwap"] = ind.session_vwap(df)
        orng = ind.opening_range(df, int(s["or_minutes"]))
        df[["or_high", "or_low", "or_done"]] = orng
        df["turnover_avg"] = ind.avg_turnover_before(df, int(s["liquidity_days"]))
        df["rvol"] = ind.relative_volume(df, int(s["rvol_days"]))
        # A threshold of 0 switches that filter off (no history needed).
        min_turnover, min_rvol = float(s["min_turnover_cr"]) * 1e7, float(s["min_rvol"])
        df["liquid"] = (df["turnover_avg"] >= min_turnover).fillna(False) | (min_turnover <= 0)
        df["in_play"] = (df["rvol"] >= min_rvol).fillna(False) | (min_rvol <= 0)
        df["index_ok"] = self._index_ok(df.index)

        result = get_entry(s["entry"]).evaluate(df, s)
        stop_ref = {
            "pullback_low": result.stop_ref,
            "vwap": df["vwap"],
            "tighter": pd.concat([result.stop_ref, df["vwap"]], axis=1).max(axis=1),
        }[s["stop_basis"]]
        df["trigger"] = result.trigger
        eligible = df["trigger"] & df["liquid"] & df["in_play"] & df["index_ok"]
        df = walk(df, eligible, stop_ref, self._bracket(), self.risk)

        # Side for tiles: long while in a trade; otherwise BUY-side only when the stock
        # passes the universe filter and trades above VWAP.
        watch = df["liquid"] & (df["close"] > df["vwap"])
        df["side"] = SELL
        df.loc[watch | df["in_trade"] | (df["signal"] == BUY), "side"] = BUY
        df["side"] = df["side"].astype(int)
        return df
