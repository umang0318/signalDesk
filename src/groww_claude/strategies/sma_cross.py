"""watchlist-sma-cross: alert when a 5-minute candle crosses the SMA with conviction."""

from __future__ import annotations

from datetime import time

import pandas as pd

from . import register
from .base import BUY, NONE, SELL, Indicator, Param, Strategy


@register
class WatchlistSmaCross(Strategy):
    slug = "watchlist-sma-cross"
    name = "Watchlist SMA cross"
    description = (
        "Buy alert when a green 5-minute candle crosses and closes above the SMA; "
        "sell alert when a red candle crosses and closes below it. The SMA runs "
        "continuously across days (it carries over from the previous session). Alerts only."
    )
    params = [
        Param("sma_length", "SMA length (candles)", 20, "int", 2, 400),
        Param(
            "first_signal_time",
            "First signal candle",
            "09:25",
            "time",
            help="Candles starting before this time never fire an alert.",
        ),
        Param("capital", "Capital per ticker (₹)", 300_000, "float", 1),
        Param(
            "square_off_time",
            "Intraday square-off (backtest)",
            "15:20",
            "time",
            help="Open backtest trades are closed at the close of this candle.",
        ),
    ]
    indicators = [Indicator("sma", "SMA", "#f5a623")]

    def lookback_days(self) -> int:
        # ~75 five-minute bars per session; add a spare day for holidays.
        return int(self.settings["sma_length"]) // 75 + 2

    def buy_filter(self, df: pd.DataFrame) -> pd.Series:
        """Extra condition a BUY candle must meet. Variants override this."""
        return pd.Series(True, index=df.index)

    def compute(self, bars: pd.DataFrame) -> pd.DataFrame:
        n = int(self.settings["sma_length"])
        hh, mm = map(int, self.settings["first_signal_time"].split(":"))
        first = time(hh, mm)

        df = bars.copy()
        df["sma"] = df["close"].rolling(n, min_periods=n).mean()
        prev_close = df["close"].shift(1)
        prev_sma = df["sma"].shift(1)

        green = df["close"] > df["open"]
        red = df["close"] < df["open"]
        # "Crosses": the candle body straddles the SMA, or price gapped across it
        # since the previous close.
        crossed_up = (df["open"] <= df["sma"]) | (prev_close <= prev_sma)
        crossed_down = (df["open"] >= df["sma"]) | (prev_close >= prev_sma)
        buy = green & (df["close"] > df["sma"]) & crossed_up & self.buy_filter(df)
        sell = red & (df["close"] < df["sma"]) & crossed_down

        eligible = df["sma"].notna() & (df.index.time >= first)
        df["signal"] = NONE
        df.loc[buy & eligible, "signal"] = BUY
        df.loc[sell & eligible, "signal"] = SELL

        # Side = direction of the latest alert *that day* (trading is intraday); before the
        # day's first alert, where price sits vs the SMA.
        fallback = (df["close"] >= df["sma"]).astype(int) * 2 - 1  # BUY=1 / SELL=-1
        last_signal = df["signal"].where(df["signal"] != NONE).groupby(df.index.date).ffill()
        df["side"] = last_signal.fillna(fallback).astype(int)
        return df
