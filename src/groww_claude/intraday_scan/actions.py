"""Splits, bonuses and other corporate actions.

NSE's daily files are not adjusted: a 1:1 bonus looks like a 50% fall. Splits and bonuses
have an exact ratio, so earlier prices and volumes are rescaled. Rights issues and demergers
have none; for those only the overnight jump is left out of the ATR and the stock is flagged.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime

import pandas as pd

from ..scanner.nse import NseError

PRICE_CHANGING = re.compile(
    r"bonus|split|sub-?division|consolidation|rights|demerger|scheme of arrangement", re.I
)
BONUS = re.compile(r"\bbonus\s+(\d+)\s*:\s*(\d+)", re.I)
FACE_VALUE = re.compile(r"from\s+r[se]\.?\s*([\d.]+)\D.*?\bto\s+r[se]\.?\s*([\d.]+)", re.I)


@dataclass(frozen=True)
class Action:
    symbol: str
    ex_date: date
    subject: str
    factor: float | None  # multiply earlier prices by this; None = no exact ratio

    @property
    def label(self) -> str:
        return f"{self.subject} ({self.ex_date:%d %b})"


def price_factor(subject: str) -> float | None:
    factor, found = 1.0, False
    if m := BONUS.search(subject):
        new, held = int(m[1]), int(m[2])
        if new and held:
            factor, found = factor * held / (new + held), True
    if re.search(r"split|sub-?division|consolidation", subject, re.I):
        m = FACE_VALUE.search(subject)
        old, new = (float(m[1].rstrip(".")), float(m[2].rstrip("."))) if m else (0, 0)
        if not (old and new):
            return None
        factor, found = factor * new / old, True
    return factor if found else None


def parse(raw: list[dict]) -> dict[str, list[Action]]:
    """{ticker: price-changing actions, oldest first}"""
    found: set[Action] = set()
    try:
        for r in raw:
            subject = r["subject"].strip()
            if PRICE_CHANGING.search(subject) and r["exDate"] != "-":
                ex_date = datetime.strptime(r["exDate"], "%d-%b-%Y").date()
                found.add(Action(r["symbol"], ex_date, subject, price_factor(subject)))
    except (KeyError, TypeError, AttributeError, ValueError):
        raise NseError("NSE's corporate actions have an unexpected format") from None
    out: dict[str, list[Action]] = {}
    for a in sorted(found, key=lambda a: (a.ex_date, a.subject)):
        out.setdefault(a.symbol, []).append(a)
    return out


def share_units(actions: Iterable[Action], day: date, session: date) -> float:
    """Multiply a share count from `day` by this to compare it with `session`."""
    units = 1.0
    for a in actions:
        if a.factor is not None and day < a.ex_date <= session:
            units /= a.factor
    return units


def adjust(bars: pd.DataFrame, actions: list[Action], session: date) -> pd.DataFrame:
    """Bars restated in the share units of `session`. Ignores actions after it."""
    bars = bars.copy()
    for a in actions:
        if a.factor is None or a.ex_date > session:
            continue
        before = bars.index.date < a.ex_date
        bars.loc[before, ["open", "high", "low", "close"]] *= a.factor
        bars.loc[before, "volume"] /= a.factor
    return bars
