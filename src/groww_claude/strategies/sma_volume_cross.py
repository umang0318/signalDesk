"""watchlist-sma-volume-cross: the SMA cross, but a BUY also needs a volume surge."""

from __future__ import annotations

import pandas as pd

from . import register
from .base import Param
from .sma_cross import WatchlistSmaCross


@register
class WatchlistSmaVolumeCross(WatchlistSmaCross):
    slug = "watchlist-sma-volume-cross"
    name = "Watchlist SMA-Volume cross"
    description = (
        "Same as Watchlist SMA cross, but a buy alert also needs the green candle's volume "
        "to be greater than the combined volume of the previous 3 candles. Sell alerts are "
        "unchanged: a red candle that crosses and closes below the SMA. Alerts only."
    )
    params = [
        *WatchlistSmaCross.params[:2],
        Param(
            "volume_lookback",
            "Volume vs previous N candles",
            3,
            "int",
            1,
            50,
            help="Buy candle volume must beat the sum of this many previous candles.",
        ),
        *WatchlistSmaCross.params[2:],
    ]

    def buy_filter(self, df: pd.DataFrame) -> pd.Series:
        n = int(self.settings["volume_lookback"])
        # Previous candles run on across days, like the SMA.
        prev_sum = df["volume"].shift(1).rolling(n, min_periods=n).sum()
        df["vol_prev_sum"] = prev_sum
        return (df["volume"] > prev_sum).fillna(False)
