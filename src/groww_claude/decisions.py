"""Taken / Not taken records for strategy signals (table `trade_decisions`)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import TradeDecision

SIGNALS = (None, "BUY", "SELL", "SHORT")


def as_json(d: TradeDecision) -> dict:
    return {
        "id": d.id,
        "strategy": d.strategy,
        "symbol": d.symbol,
        "trade_date": d.trade_date.isoformat(),
        "signal_time": d.signal_time or None,
        "signal": d.signal,
        "price": d.price,
        "taken": d.taken,
        "decided_at": d.decided_at.isoformat(sep=" ", timespec="seconds"),
    }


def listing(s: Session, strategy: str | None = None, day: date | None = None) -> list[dict]:
    q = select(TradeDecision).order_by(TradeDecision.decided_at.desc())
    if strategy:
        q = q.where(TradeDecision.strategy == strategy)
    if day:
        q = q.where(TradeDecision.trade_date == day)
    return [as_json(d) for d in s.scalars(q)]


def record(
    s: Session,
    *,
    strategy: str,
    symbol: str,
    day: date,
    signal_time: str,
    signal: str | None,
    price: float | None,
    taken: bool | None,
    now: datetime,
) -> dict | None:
    """Upsert one decision; `taken=None` clears it."""
    if signal not in SIGNALS:
        raise ValueError("Unknown signal")
    if taken not in (True, False, None):
        raise ValueError("taken must be true, false or null")
    row = s.scalar(
        select(TradeDecision).where(
            TradeDecision.strategy == strategy,
            TradeDecision.symbol == symbol,
            TradeDecision.trade_date == day,
            TradeDecision.signal_time == signal_time,
        )
    )
    if taken is None:
        if row:
            s.delete(row)
        return None
    row = row or TradeDecision(
        strategy=strategy, symbol=symbol, trade_date=day, signal_time=signal_time
    )
    row.signal, row.price, row.taken, row.decided_at = signal, price, taken, now
    s.add(row)
    s.flush()
    return as_json(row)


def attach_to_tiles(s: Session, strategy: str, scan_result: dict[str, Any]) -> None:
    """Give each scan tile the key its Taken/Not taken buttons save under, plus the
    saved choice (if any)."""
    if not scan_result.get("as_of"):
        return
    day = date.fromisoformat(scan_result["as_of"])
    rows = s.scalars(
        select(TradeDecision).where(
            TradeDecision.strategy == strategy, TradeDecision.trade_date == day
        )
    ).all()
    saved = {(r.symbol, r.signal_time): r.taken for r in rows}
    for t in scan_result["tiles"]:
        sig = t["last_signal"]
        t["decision_key"] = {
            "trade_date": sig["time"][:10] if sig else scan_result["as_of"],
            "signal_time": sig["time"][11:16] if sig else "",
            "signal": sig["signal"] if sig else None,
            "price": sig["price"] if sig else t["close"],
        }
        t["taken"] = saved.get((t["symbol"], t["decision_key"]["signal_time"]))
