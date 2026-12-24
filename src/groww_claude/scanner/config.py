"""Scanner settings (config.toml [scanner]) and the filters the user can change on the page."""

from __future__ import annotations

import math
from dataclasses import dataclass, fields

ROUTINE_CATEGORIES = (
    "trading window",
    "copy of newspaper publication",
    "loss of share certificate",
    "loss/duplicate",
    "duplicate share certificate",
    "esop/esos/esps",
    "declaration of nav",
    "shareholders meeting",
    "notice of shareholders meeting",
    "analysts/institutional investor meet",
    "analyst/investor meet",
    "confirmation of redemption",
    "certificate under sebi",
    "daily buy-back",
    "trading plan under pit",
)
# Companies also file routine notices under catch-all categories such as "General Updates".
ROUTINE_TEXT = (
    "closure of trading window",
    "trading window closure",
    "newspaper publication",
    "newspaper advertisement",
    "postal ballot",
    "loss of share certificate",
    "duplicate share certificate",
    "commercial paper",
    "investor meet",
    "analyst meet",
)


@dataclass(frozen=True)
class Filters:
    """The adjustable rules. Changed on the page, saved in the database."""

    min_market_cap_cr: float = 30_000.0
    volume_multiple: float = 2.0
    only_up: bool = True

    def with_changes(self, raw: dict) -> Filters:
        def number(name: str, low: float, high: float) -> float:
            value = raw.get(name)
            if value in (None, ""):
                return getattr(self, name)
            try:
                out = float(value)
            except (TypeError, ValueError):
                raise ValueError(f"{name.replace('_', ' ')} must be a number") from None
            if not math.isfinite(out) or not low <= out <= high:
                raise ValueError(f"{name.replace('_', ' ')} must be between {low:g} and {high:g}")
            return out

        only_up = raw.get("only_up", self.only_up)
        if isinstance(only_up, str):
            only_up = only_up.lower() in ("1", "true", "on", "yes")
        return Filters(
            number("min_market_cap_cr", 0, 10_000_000),
            number("volume_multiple", 0.1, 100),
            bool(only_up),
        )

    def as_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}


@dataclass(frozen=True)
class ScannerConfig:
    enabled: bool = True  # run the background loop while the server is up
    news_sources: tuple[str, ...] = ("nse",)
    news_minutes: float = 5  # how often to look for new announcements
    volume_minutes_news: float = 5  # stocks with fresh news
    volume_minutes_large: float = 15  # other stocks above the market-cap filter
    volume_minutes_rest: float = 30  # the rest of the universe
    lookback_sessions: int = 20
    min_sessions: int = 10  # fewer past sessions than this = no baseline
    requests_per_minute: float = 60  # scanner's share of the Groww candle budget
    catchup_days: int = 30  # furthest back a restart looks for missed news
    routine_categories: tuple[str, ...] = ROUTINE_CATEGORIES
    routine_text: tuple[str, ...] = ROUTINE_TEXT
    filters: Filters = Filters()

    @classmethod
    def from_dict(cls, raw: dict) -> ScannerConfig:
        kw: dict = {}
        for f in fields(cls):
            if f.name == "filters" or f.name not in raw:
                continue
            value = raw[f.name]
            if isinstance(f.default, tuple):
                kw[f.name] = tuple(str(v) for v in value)
            elif isinstance(f.default, bool):
                kw[f.name] = bool(value)
            else:
                kw[f.name] = type(f.default)(value)
                if kw[f.name] <= 0:
                    raise ValueError(f"config.toml: scanner.{f.name} must be greater than 0")
        return cls(**kw, filters=Filters().with_changes(raw))
