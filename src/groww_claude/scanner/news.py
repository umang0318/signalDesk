"""News sources (a registry, like candle sources) and the routine-filing filter.

To add a news site: write a class with `name` and `fetch(start, end) -> list[NewsRecord]`,
register a factory with `register_news_source`, and list it in config.toml
[scanner] news_sources. Sources must tie each item to a ticker themselves.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Protocol

from .config import ScannerConfig
from .nse import NseClient, NseError

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class NewsRecord:
    external_id: str  # unique within the source
    symbol: str  # bare ticker, e.g. INFY
    published_at: datetime  # IST, naive
    category: str
    headline: str
    url: str = ""


class NewsSource(Protocol):
    name: str

    def fetch(self, start: date, end: date) -> list[NewsRecord]:
        """Every item published on the days start..end (inclusive)."""
        ...


NEWS_SOURCES: dict[str, Callable[[NseClient], NewsSource]] = {}


def register_news_source(name: str, factory: Callable[[NseClient], NewsSource]) -> None:
    NEWS_SOURCES[name] = factory


class NseAnnouncements:
    name = "nse"
    days_per_request = 3

    def __init__(self, client: NseClient) -> None:
        self.client = client

    def fetch(self, start: date, end: date) -> list[NewsRecord]:
        raw: list[dict] = []
        day = start
        while day <= end:
            last = min(end, day + timedelta(days=self.days_per_request - 1))
            raw += self.client.announcements(day, last)
            day = last + timedelta(days=1)
        records = [r for item in raw if (r := self._record(item))]
        if raw and not records:
            raise NseError("NSE's announcements have an unexpected format")
        if len(records) < len(raw):
            log.warning("Skipped %d unreadable NSE announcements", len(raw) - len(records))
        return records

    @staticmethod
    def _record(item: dict) -> NewsRecord | None:
        try:
            stamp = item.get("exchdisstime") or item["an_dt"]  # when it became public
            url = item.get("attchmntFile") or ""
            return NewsRecord(
                external_id=str(item["seq_id"]),
                symbol=str(item["symbol"]).strip().upper(),
                published_at=datetime.strptime(stamp, "%d-%b-%Y %H:%M:%S"),
                category=str(item.get("desc") or "").strip(),
                headline=str(item.get("attchmntText") or item.get("desc") or "").strip(),
                url=url if url.startswith("https://") else "",
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            return None


register_news_source("nse", NseAnnouncements)


def is_routine(category: str, headline: str, cfg: ScannerConfig) -> bool:
    cat, text = category.lower(), headline.lower()
    return any(cat.startswith(c.lower()) for c in cfg.routine_categories) or any(
        t.lower() in text for t in cfg.routine_text
    )
