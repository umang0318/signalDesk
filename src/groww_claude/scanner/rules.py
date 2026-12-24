"""The rules: which ones a stock passes, and which list that puts it in."""

from __future__ import annotations

from .config import Filters

MAIN, VOLUME_ONLY, FAILING, QUIET = "main", "volume_only", "failing", "quiet"


def evaluate(
    has_news: bool,
    ratio: float | None,
    market_cap: float | None,
    change_pct: float | None,
    f: Filters,
) -> dict[str, bool | None]:
    """{rule: passed}; None = not known yet."""
    return {
        "news": has_news,
        "volume": None if ratio is None else ratio >= f.volume_multiple,
        "market_cap": None if market_cap is None else market_cap > f.min_market_cap_cr,
        "up": True if not f.only_up else None if change_pct is None else change_pct > 0,
    }


def classify(rules: dict[str, bool | None]) -> str:
    """main: every rule passes. volume_only: everything but the news. failing: has news or
    unusual volume but misses another rule. quiet: neither, so not worth showing."""
    if rules["volume"] and rules["market_cap"] and rules["up"]:
        return MAIN if rules["news"] else VOLUME_ONLY
    return FAILING if rules["news"] or rules["volume"] else QUIET
