"""Trading days: weekdays minus exchange holidays."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta

from ..marketdata import MARKET_CLOSE, MARKET_OPEN

ONE_DAY = timedelta(days=1)


class TradingCalendar:
    def __init__(self, holidays: Iterable[date] = ()) -> None:
        self.holidays = frozenset(holidays)

    def is_trading_day(self, day: date) -> bool:
        return day.weekday() < 5 and day not in self.holidays

    def previous(self, day: date, n: int = 1) -> date:
        """The n-th trading day before `day`."""
        while n:
            day -= ONE_DAY
            n -= self.is_trading_day(day)
        return day

    def next(self, day: date) -> date:
        day += ONE_DAY
        while not self.is_trading_day(day):
            day += ONE_DAY
        return day

    def session(self, now: datetime) -> date:
        """The session in progress, else the last one that started."""
        if self.is_trading_day(now.date()) and now.time() >= MARKET_OPEN:
            return now.date()
        return self.previous(now.date())

    def is_open(self, now: datetime) -> bool:
        return self.is_trading_day(now.date()) and MARKET_OPEN <= now.time() < MARKET_CLOSE

    def news_window(self, session: date) -> tuple[datetime, datetime]:
        """News counts for a session from the previous close to its own close."""
        return (
            datetime.combine(self.previous(session), MARKET_CLOSE),
            datetime.combine(session, MARKET_CLOSE),
        )
