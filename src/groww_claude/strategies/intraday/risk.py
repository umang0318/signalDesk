"""Per-trade and per-stock risk limits for long intraday trades."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RiskLimits:
    max_loss_per_trade: float  # rupees lost if the stop is hit
    capital_per_stock: float  # rupees: the most one position may be worth (fill cap)
    max_entries_per_stock: int  # entries per stock per day (fill cap)
    daily_loss_cap: float  # rupees, across all tickers; 0 = off
    reenter_after_loss: bool  # False: a losing trade ends that stock for the day

    @classmethod
    def from_settings(cls, s: dict[str, Any]) -> RiskLimits:
        return cls(
            max_loss_per_trade=float(s["max_loss_per_trade"]),
            capital_per_stock=float(s["capital"]),
            max_entries_per_stock=int(s["max_entries_per_stock"]),
            daily_loss_cap=float(s["daily_loss_cap"]),
            reenter_after_loss=str(s["reenter_after_loss"]) == "yes",
        )

    def quantity(self, entry: float, stop: float) -> int:
        """Shares so that hitting the stop loses at most `max_loss_per_trade`, and the
        position is worth at most `capital_per_stock`."""
        if entry <= 0 or stop >= entry:
            return 0
        by_risk = int(self.max_loss_per_trade // (entry - stop))
        by_capital = int(self.capital_per_stock // entry)
        return max(0, min(by_risk, by_capital))
