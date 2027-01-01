"""Daily candles from NSE's files, stored in the shared `candles` table.

Rows use source "nse" and interval "1day", so they never mix with Groww's 5-minute bars.
`fetch_log` records each stock and day, so only what is missing is ever written.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date, datetime, time

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from ..db import Candle, FetchLog
from ..marketdata import COLUMNS
from .nse_files import DayBar

SOURCE, INTERVAL = "nse", "1day"


class DailyStore:
    def __init__(self, session_factory: sessionmaker) -> None:
        self.Session = session_factory

    def sync(
        self,
        symbols: Iterable[str],
        days: list[date],
        fetch: Callable[[date], dict[str, DayBar]],
    ) -> int:
        """Add missing stock-days, one transaction per day. Returns candles added."""
        wanted = {f"NSE_{s}" for s in symbols}
        with self.Session() as s:
            logged = s.execute(
                select(FetchLog.day, FetchLog.symbol).where(
                    FetchLog.source == SOURCE,
                    FetchLog.interval == INTERVAL,
                    FetchLog.day.in_(days),
                )
            )
            known = {(day, symbol) for day, symbol in logged}
        added = 0
        for day in days:
            missing = sorted(sym for sym in wanted if (day, sym) not in known)
            if not missing:
                continue
            bars = fetch(day)
            key = {"source": SOURCE, "interval": INTERVAL}
            rows = [
                Candle(
                    **key,
                    symbol=sym,
                    ts=datetime.combine(day, time.min),
                    **{c: getattr(b, c) for c in COLUMNS},
                )
                for sym in missing
                if (b := bars.get(sym.removeprefix("NSE_")))
            ]
            with self.Session.begin() as s:
                s.add_all(rows)
                s.add_all(FetchLog(**key, symbol=sym, day=day, complete=True) for sym in missing)
            added += len(rows)
        return added

    def frames(self, symbols: Iterable[str], start: date, end: date) -> dict[str, pd.DataFrame]:
        """{ticker: daily bars, oldest first}"""
        wanted = set(symbols)
        with self.Session() as s:
            rows = s.execute(
                select(Candle.symbol, Candle.ts, *(getattr(Candle, c) for c in COLUMNS))
                .where(
                    Candle.source == SOURCE,
                    Candle.interval == INTERVAL,
                    Candle.ts >= datetime.combine(start, time.min),
                    Candle.ts <= datetime.combine(end, time.min),
                )
                .order_by(Candle.ts)
            ).all()
        table = pd.DataFrame(rows, columns=["symbol", "ts", *COLUMNS])
        return {
            sym: g.drop(columns="symbol").set_index("ts")
            for key, g in table.groupby("symbol")
            if (sym := key.removeprefix("NSE_")) in wanted
        }
