"""The filters every intraday scan shares."""

from __future__ import annotations

from dataclasses import dataclass

from .config import ScanConfig

PASS, FAIL, MISSING = "pass", "fail", "missing data"
RULES = {
    "tradable": "Trade-to-trade",
    "price": "Price",
    "volume": "Average volume",
    "atr": "ATR",
    "market_cap": "Market cap",
}


@dataclass(frozen=True)
class Verdict:
    rules: dict[str, bool | None]  # None = the data is missing

    @property
    def status(self) -> str:
        """A missing market cap is flagged, never a reason to drop or silently pass a stock.
        Without any other value the stock can't be judged."""
        if False in self.rules.values():
            return FAIL
        others = (ok for rule, ok in self.rules.items() if rule != "market_cap")
        return MISSING if None in others else PASS


def judge(
    trade_to_trade: bool | None,
    price: float | None,
    avg_volume: float | None,
    atr_pct: float | None,
    market_cap: float | None,
    cfg: ScanConfig,
) -> Verdict:
    return Verdict(
        {
            "tradable": None if trade_to_trade is None else not trade_to_trade,
            "price": None if price is None else cfg.price_min <= price <= cfg.price_max,
            "volume": None if avg_volume is None else avg_volume > cfg.avg_volume_min,
            "atr": None if atr_pct is None else atr_pct >= cfg.atr_min_pct,
            "market_cap": None if market_cap is None else market_cap >= cfg.mcap_min_cr,
        }
    )
