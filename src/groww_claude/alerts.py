"""Persistent strategy alerts (table `alerts`). Alerts are only ever inserted or updated,
never deleted, so anything raised during the day stays on record.

Each scan computes alert rows (live.pair_alerts) and `sync` stores them:
  * a new buy          -> new LONG alert (status open)
  * its sell (exit)    -> the same alert is updated to closed, with P&L and charges
  * a short-sell call  -> its own SHORT alert, only when short-sell calls are shown
"""

from __future__ import annotations

import logging
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .charges import ChargeRates, round_trip
from .db import Alert

log = logging.getLogger(__name__)


def _hhmm(stamp: str | None) -> str | None:
    return stamp[11:16] if stamp else None


def sync(
    s: Session,
    *,
    strategy: str,
    source: str,
    day: date,
    computed: list[dict],
    include_shorts: bool,
    now: datetime,
) -> None:
    """Insert new alerts and close open ones that now have an exit. Never deletes."""
    existing = {
        (a.symbol, a.kind, a.open_time): a
        for a in s.scalars(
            select(Alert).where(
                Alert.strategy == strategy, Alert.source == source, Alert.trade_date == day
            )
        )
    }
    for row in computed:
        kind = "SHORT" if row["signal"] == "SHORT" else "LONG"
        if kind == "SHORT" and not include_shorts:
            continue
        open_stamp = row["time"] if kind == "SHORT" else row["buy_time"]
        if open_stamp[:10] != day.isoformat():
            continue
        key = (row["symbol"], kind, _hhmm(open_stamp))
        alert = existing.get(key)
        if alert is None:
            alert = Alert(
                strategy=strategy,
                source=source,
                symbol=row["symbol"],
                trade_date=day,
                kind=kind,
                open_time=key[2],
                open_price=row["price"] if kind == "SHORT" else row["buy_price"],
                quantity=row["quantity"],
                status="info" if kind == "SHORT" else "open",
                created_at=now,
                updated_at=now,
            )
            s.add(alert)
            existing[key] = alert
            log.info(
                "Alert raised: %s %s %s %s @ %s",
                strategy,
                row["symbol"],
                kind,
                alert.open_time,
                alert.open_price,
            )
        if kind == "LONG" and row["status"] == "closed" and alert.status == "open":
            alert.status = "closed"
            alert.exit_time = _hhmm(row["exit_time"])
            alert.exit_price = row["exit_price"]
            alert.gross_pnl = row["gross_pnl"]
            alert.charges = row["charges"]
            alert.net_pnl = row["net_pnl"]
            alert.updated_at = now
            log.info(
                "Alert closed: %s %s bought %s, exited %s, net %.2f",
                strategy,
                row["symbol"],
                alert.open_time,
                alert.exit_time,
                alert.net_pnl,
            )


def _value_open(a: Alert, last: float, rates: ChargeRates | None) -> dict:
    gross = round((last - a.open_price) * a.quantity, 2)
    charges = (
        round(round_trip(rates, a.symbol, a.quantity, a.open_price, last)["total"], 2)
        if rates
        else 0.0
    )
    return {
        "last_price": last,
        "gross_pnl": gross,
        "charges": charges,
        "net_pnl": round(gross - charges, 2),
    }


def for_day(
    s: Session,
    *,
    strategy: str,
    source: str,
    day: date,
    include_shorts: bool,
    last_prices: dict[str, float],
    rates: ChargeRates | None,
) -> list[dict]:
    """Stored alerts for the page, newest first. Open buys are valued at the last price."""
    q = select(Alert).where(
        Alert.strategy == strategy, Alert.source == source, Alert.trade_date == day
    )
    if not include_shorts:
        q = q.where(Alert.kind == "LONG")
    d = day.isoformat()
    out = []
    for a in s.scalars(q):
        row = {
            "id": str(a.id),  # for reference only; the page never displays it
            "symbol": a.symbol,
            "status": a.status,
            "quantity": a.quantity,
            "price": a.exit_price if a.status == "closed" else a.open_price,
        }
        if a.kind == "SHORT":
            row.update(signal="SHORT", time=f"{d} {a.open_time}")
        else:
            row.update(
                signal="EXIT" if a.status == "closed" else "BUY",
                time=f"{d} {a.exit_time or a.open_time}",
                buy_time=f"{d} {a.open_time}",
                buy_price=a.open_price,
                exit_time=f"{d} {a.exit_time}" if a.exit_time else None,
                exit_price=a.exit_price,
                gross_pnl=a.gross_pnl,
                charges=a.charges,
                net_pnl=a.net_pnl,
            )
            if a.status == "open" and a.symbol in last_prices:
                row.update(_value_open(a, last_prices[a.symbol], rates))
        out.append(row)
    out.sort(key=lambda r: r["time"], reverse=True)
    return out


def symbols_with_long_alerts(
    s: Session, *, strategy: str, source: str, day: date
) -> dict[str, str]:
    """symbol -> status ('open'/'closed') of its latest buy alert that day."""
    rows = s.execute(
        select(Alert.symbol, Alert.status)
        .where(
            Alert.strategy == strategy,
            Alert.source == source,
            Alert.trade_date == day,
            Alert.kind == "LONG",
        )
        .order_by(Alert.open_time)
    ).all()
    return dict(rows)
