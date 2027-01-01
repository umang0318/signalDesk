"""Company filings since the previous close, using the /scanner page's reader and its
list of routine filings. Nothing is saved, so that page's own progress is untouched."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from ..scanner.config import ScannerConfig
from ..scanner.news import NewsRecord, NseAnnouncements, is_routine
from ..scanner.nse import NseClient, NseError

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class NewsStatus:
    text: str
    items: tuple[NewsRecord, ...] = ()  # non-routine, newest first

    @property
    def confirmed(self) -> bool:
        return bool(self.items)


NOT_CHECKED = NewsStatus("news not checked")


class NewsCheck:
    """`error` is set when NSE couldn't be read; every stock is then "news not checked"."""

    def __init__(
        self, client: NseClient, after: datetime, until: datetime, cfg: ScannerConfig
    ) -> None:
        self.error: str | None = None
        self._records: dict[str, list[NewsRecord]] = {}
        self._cfg = cfg
        try:
            found = NseAnnouncements(client).fetch(after.date(), until.date())
        except NseError as exc:
            self.error = str(exc)
            log.warning("News not checked: %s", exc)
            return
        for r in sorted(found, key=lambda r: r.published_at, reverse=True):
            if after < r.published_at <= until:
                self._records.setdefault(r.symbol, []).append(r)

    def status(self, symbol: str) -> NewsStatus:
        if self.error:
            return NOT_CHECKED
        records = self._records.get(symbol, [])
        fresh = tuple(r for r in records if not is_routine(r.category, r.headline, self._cfg))
        if fresh:
            return NewsStatus("news confirmed", fresh)
        return NewsStatus("routine filings only" if records else "no news found")
