"""Trade journal: independent buy/sell entries, matched FIFO into positions and P&L."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import JournalLeg, JournalTrade
from .watchlist import normalise

PRODUCTS = ("INTRADAY", "MTF", "DELIVERY")
SIDES = ("BUY", "SELL")


def leg_from(body: dict[str, Any], leg: JournalLeg | None = None) -> JournalLeg:
    """Validate a form body into a (new or existing) leg."""
    side = str(body.get("side", "")).upper()
    if side not in SIDES:
        raise ValueError("Side must be BUY or SELL")
    product = str(body.get("product") or "INTRADAY").upper()
    if product not in PRODUCTS:
        raise ValueError(f"Product must be one of {', '.join(PRODUCTS)}")
    try:
        qty = int(float(body.get("quantity") or 0))
        price = float(body.get("price") or 0)
    except (TypeError, ValueError):
        raise ValueError("Quantity and price must be numbers") from None
    if qty <= 0 or price <= 0:
        raise ValueError("Quantity and price must be positive")
    raw_date = body.get("trade_date")
    try:
        day = datetime.strptime(str(raw_date), "%Y-%m-%d").date() if raw_date else date.today()
    except ValueError:
        raise ValueError("Date must be YYYY-MM-DD") from None
    raw_time = body.get("trade_time") or None
    if raw_time:
        try:
            datetime.strptime(str(raw_time)[:5], "%H:%M")
        except ValueError:
            raise ValueError("Time must be HH:MM") from None
    leg = leg or JournalLeg()
    leg.trade_date = day
    leg.trade_time = str(raw_time)[:5] if raw_time else None
    leg.symbol = normalise(body.get("symbol", ""))
    leg.side = side
    leg.quantity = qty
    leg.price = price
    leg.product = product
    leg.strategy = body.get("strategy") or None
    leg.notes = (body.get("notes") or "").strip()[:2000] or None
    return leg


def leg_json(leg: JournalLeg) -> dict:
    return {
        "id": leg.id,
        "trade_date": leg.trade_date.isoformat(),
        "trade_time": leg.trade_time,
        "symbol": leg.symbol,
        "side": leg.side,
        "quantity": leg.quantity,
        "price": leg.price,
        "value": round(leg.quantity * leg.price, 2),
        "product": leg.product,
        "strategy": leg.strategy,
        "notes": leg.notes,
    }


@dataclass
class _Lot:
    leg: JournalLeg
    remaining: int


def _sort_key(leg: JournalLeg):
    return (leg.trade_date, leg.trade_time or "99:99", leg.id or 0)


def summarise(legs: list[JournalLeg]) -> dict:
    """Match legs per symbol, first in first out. A SELL closes the oldest open BUY;
    with nothing to close it opens a short (and a later BUY covers it)."""
    open_lots: dict[str, deque[_Lot]] = defaultdict(deque)
    closed: list[dict] = []
    for leg in sorted(legs, key=_sort_key):
        book = open_lots[leg.symbol]
        qty = leg.quantity
        while qty and book and book[0].leg.side != leg.side:
            lot = book[0]
            n = min(qty, lot.remaining)
            opener = lot.leg
            sign = 1 if opener.side == "BUY" else -1
            closed.append(
                {
                    "symbol": leg.symbol,
                    "direction": "LONG" if sign > 0 else "SHORT",
                    "quantity": n,
                    "open_id": opener.id,
                    "close_id": leg.id,
                    "open_date": opener.trade_date.isoformat(),
                    "open_time": opener.trade_time,
                    "open_price": opener.price,
                    "close_date": leg.trade_date.isoformat(),
                    "close_time": leg.trade_time,
                    "close_price": leg.price,
                    "product": opener.product,
                    "days_held": (leg.trade_date - opener.trade_date).days,
                    "pnl": round(sign * (leg.price - opener.price) * n, 2),
                    "strategy": opener.strategy or leg.strategy,
                }
            )
            lot.remaining -= n
            qty -= n
            if lot.remaining == 0:
                book.popleft()
        if qty:
            book.append(_Lot(leg, qty))

    positions = []
    for symbol, book in open_lots.items():
        if not book:
            continue
        qty = sum(lot.remaining for lot in book)
        cost = sum(lot.remaining * lot.leg.price for lot in book)
        positions.append(
            {
                "symbol": symbol,
                "direction": "LONG" if book[0].leg.side == "BUY" else "SHORT",
                "quantity": qty,
                "avg_price": round(cost / qty, 2),
                "value": round(cost, 2),
                "products": sorted({lot.leg.product for lot in book}),
                "since": min(lot.leg.trade_date for lot in book).isoformat(),
                "lots": [
                    {
                        "id": lot.leg.id,
                        "remaining": lot.remaining,
                        "product": lot.leg.product,
                        "date": lot.leg.trade_date.isoformat(),
                        "price": lot.leg.price,
                    }
                    for lot in book
                ],
            }
        )
    positions.sort(key=lambda p: p["symbol"])
    closed.sort(key=lambda c: (c["close_date"], c["close_time"] or ""), reverse=True)
    pnl = [c["pnl"] for c in closed]
    by_product: dict[str, float] = defaultdict(float)
    for c in closed:
        by_product[c["product"]] += c["pnl"]
    return {
        "open": positions,
        "closed": closed,
        "summary": {
            "realised_pnl": round(sum(pnl), 2),
            "closed_trades": len(closed),
            "wins": sum(p > 0 for p in pnl),
            "open_positions": len(positions),
            "by_product": {k: round(v, 2) for k, v in by_product.items()},
        },
    }


def migrate_old_trades(s: Session) -> None:
    """Turn entries from the old one-row-per-round-trip journal into buy/sell legs, once."""
    if s.scalar(select(JournalLeg.id).limit(1)) is not None:
        return
    for t in s.scalars(select(JournalTrade)):
        close_side = "SELL" if t.side == "BUY" else "BUY"
        s.add(
            JournalLeg(
                trade_date=t.trade_date,
                trade_time=t.entry_time,
                symbol=t.symbol,
                side=t.side,
                quantity=t.quantity,
                price=t.entry_price,
                product="INTRADAY",
                strategy=t.strategy,
                notes=t.notes,
            )
        )
        if t.exit_price is not None:
            s.add(
                JournalLeg(
                    trade_date=t.trade_date,
                    trade_time=t.exit_time,
                    symbol=t.symbol,
                    side=close_side,
                    quantity=t.quantity,
                    price=t.exit_price,
                    product="INTRADAY",
                    strategy=t.strategy,
                )
            )


def is_open_buy(legs: list[JournalLeg], leg: JournalLeg) -> bool:
    """True if `leg` is a buy with quantity not yet matched by sells."""
    if leg.side != "BUY":
        return False
    state = summarise(legs)
    return any(lot["id"] == leg.id for p in state["open"] for lot in p["lots"])
