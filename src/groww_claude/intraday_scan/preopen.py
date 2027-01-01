"""Saved pre-open snapshots. NSE only shows the latest session, so each day is kept."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from ..db import PreopenSnapshot


class PreopenStore:
    def __init__(self, session_factory: sessionmaker) -> None:
        self.Session = session_factory

    def save(self, rows: Iterable[PreopenSnapshot]) -> None:
        """One row per stock and day; saving a day again replaces its values."""
        with self.Session.begin() as s:
            for row in rows:
                s.merge(row)

    def day(self, day: date) -> dict[str, PreopenSnapshot]:
        with self.Session() as s:
            rows = s.scalars(select(PreopenSnapshot).where(PreopenSnapshot.day == day))
            return {r.symbol: r for r in rows}

    def quantities(self, symbol: str, days: Iterable[date]) -> dict[date, float]:
        with self.Session() as s:
            rows = s.execute(
                select(PreopenSnapshot.day, PreopenSnapshot.quantity).where(
                    PreopenSnapshot.symbol == symbol, PreopenSnapshot.day.in_(list(days))
                )
            )
            return {day: quantity for day, quantity in rows}

    def days_saved(self, until: date) -> int:
        with self.Session() as s:
            days = func.count(PreopenSnapshot.day.distinct())
            return s.scalar(select(days).where(PreopenSnapshot.day <= until)) or 0
