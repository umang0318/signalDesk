"""Scanner database access."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from datetime import date, datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import sessionmaker

from ..db import NewsItem, ScannerDaily, ScannerPick, ScannerState, ScannerVolume
from .news import NewsRecord


class ScannerStore:
    def __init__(self, session_factory: Callable[[], sessionmaker], source: str) -> None:
        self._factory = session_factory  # called late, so the database stays lazy
        self.source = source  # candle source: sample readings never mix with real ones

    @property
    def Session(self) -> sessionmaker:  # noqa: N802 - reads like a class
        return self._factory()

    # --- small remembered values
    def get(self, key: str, default: Any = None) -> Any:
        with self.Session() as s:
            row = s.get(ScannerState, key)
            return default if row is None else json.loads(row.value)

    def put(self, key: str, value: Any) -> None:
        with self.Session.begin() as s:
            s.merge(ScannerState(key=key, value=json.dumps(value)))

    # --- news
    def add_news(self, source: str, records: Iterable[NewsRecord]) -> int:
        unique = {r.external_id: r for r in records}
        if not unique:
            return 0
        oldest = min(r.published_at for r in unique.values())
        with self.Session.begin() as s:
            known = set(
                s.scalars(
                    select(NewsItem.external_id).where(
                        NewsItem.source == source, NewsItem.published_at >= oldest
                    )
                )
            )
            fresh = [r for r in unique.values() if r.external_id not in known]
            s.add_all(NewsItem(source=source, **vars(r)) for r in fresh)
        return len(fresh)

    def news(
        self, after: datetime, until: datetime, sources: Iterable[str]
    ) -> dict[str, list[NewsItem]]:
        """{ticker: items, newest first} for after < published <= until."""
        out: dict[str, list[NewsItem]] = {}
        with self.Session() as s:
            for n in s.scalars(
                select(NewsItem)
                .where(
                    NewsItem.published_at > after,
                    NewsItem.published_at <= until,
                    NewsItem.source.in_(list(sources)),
                )
                .order_by(NewsItem.published_at.desc(), NewsItem.id.desc())
            ):
                out.setdefault(n.symbol, []).append(n)
        return out

    # --- official closes and market caps
    def save_daily(self, day: date, rows: dict[str, tuple[float, float]]) -> None:
        with self.Session.begin() as s:
            s.execute(delete(ScannerDaily).where(ScannerDaily.day == day))
            s.add_all(
                ScannerDaily(day=day, symbol=sym, close=close, market_cap=cap)
                for sym, (close, cap) in rows.items()
            )

    def daily(self, day: date) -> dict[str, ScannerDaily]:
        with self.Session() as s:
            rows = s.scalars(select(ScannerDaily).where(ScannerDaily.day == day))
            return {r.symbol: r for r in rows}

    def latest_daily(self, until: date) -> date | None:
        with self.Session() as s:
            return s.scalar(select(func.max(ScannerDaily.day)).where(ScannerDaily.day <= until))

    # --- volume readings
    def save_volume(self, row: ScannerVolume) -> None:
        with self.Session.begin() as s:
            s.merge(row)

    def volumes(self, day: date) -> dict[str, ScannerVolume]:
        with self.Session() as s:
            rows = s.scalars(
                select(ScannerVolume).where(
                    ScannerVolume.day == day, ScannerVolume.source == self.source
                )
            )
            return {r.symbol: r for r in rows}

    # --- saved shortlist
    def add_picks(self, day: date, rows: Iterable[dict]) -> list[str]:
        """Save stocks that newly made the main list; earlier picks stay as they were."""
        added = []
        with self.Session.begin() as s:
            known = set(
                s.scalars(
                    select(ScannerPick.symbol).where(
                        ScannerPick.day == day, ScannerPick.source == self.source
                    )
                )
            )
            for r in rows:
                if r["symbol"] not in known:
                    s.add(ScannerPick(day=day, source=self.source, **r))
                    added.append(r["symbol"])
        return added

    def picks(self, limit_days: int = 60) -> list[ScannerPick]:
        with self.Session() as s:
            days = list(
                s.scalars(
                    select(ScannerPick.day)
                    .where(ScannerPick.source == self.source)
                    .distinct()
                    .order_by(ScannerPick.day.desc())
                    .limit(limit_days)
                )
            )
            return list(
                s.scalars(
                    select(ScannerPick)
                    .where(ScannerPick.source == self.source, ScannerPick.day.in_(days))
                    .order_by(ScannerPick.day.desc(), ScannerPick.picked_at)
                )
            )
