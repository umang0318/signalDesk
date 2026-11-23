"""Intraday equity trading charges, Groww-style. Rates live in config.toml [charges].

Defaults follow groww.in/pricing (checked 2026-11-22) for intraday equity:
  brokerage  0.1% per executed order, max ₹20, min ₹5
  STT        0.025% on the sell side
  stamp duty 0.003% on the buy side
  exchange   NSE 0.00307% / BSE 0.00375% of turnover, both sides
  SEBI fee   0.0001% of turnover, both sides
  IPFT       NSE 0.0001% of turnover, both sides
  GST        18% on brokerage + exchange + SEBI + IPFT
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields


@dataclass(frozen=True)
class ChargeRates:
    brokerage_pct: float = 0.1
    brokerage_max: float = 20.0
    brokerage_min: float = 5.0
    stt_sell_pct: float = 0.025
    stamp_buy_pct: float = 0.003
    exchange_nse_pct: float = 0.00307
    exchange_bse_pct: float = 0.00375
    sebi_pct: float = 0.0001
    ipft_nse_pct: float = 0.0001
    gst_pct: float = 18.0

    @classmethod
    def from_dict(cls, raw: dict) -> ChargeRates:
        known = {f.name for f in fields(cls)}
        unknown = set(raw) - known
        if unknown:
            raise ValueError(f"config.toml [charges]: unknown setting(s) {sorted(unknown)}")
        vals = {k: float(v) for k, v in raw.items()}
        if any(v < 0 for v in vals.values()):
            raise ValueError("config.toml [charges]: rates can't be negative")
        return cls(**vals)

    def as_dict(self) -> dict:
        return asdict(self)


def order_charges(rates: ChargeRates, value: float, side: str, exchange: str = "NSE") -> dict:
    """Charges for one executed order of `value` rupees. side is BUY or SELL."""
    bse = exchange.upper() == "BSE"
    brokerage = min(rates.brokerage_max, value * rates.brokerage_pct / 100)
    brokerage = max(brokerage, min(rates.brokerage_min, value)) if value > 0 else 0.0
    stt = value * rates.stt_sell_pct / 100 if side == "SELL" else 0.0
    stamp = value * rates.stamp_buy_pct / 100 if side == "BUY" else 0.0
    exch = value * (rates.exchange_bse_pct if bse else rates.exchange_nse_pct) / 100
    sebi = value * rates.sebi_pct / 100
    ipft = 0.0 if bse else value * rates.ipft_nse_pct / 100
    gst = (brokerage + exch + sebi + ipft) * rates.gst_pct / 100
    parts = {
        "brokerage": brokerage,
        "stt": stt,
        "stamp_duty": stamp,
        "exchange": exch,
        "sebi": sebi,
        "ipft": ipft,
        "gst": gst,
    }
    parts["total"] = sum(parts.values())
    return parts


def round_trip(
    rates: ChargeRates, symbol: str, qty: int, buy_price: float, sell_price: float
) -> dict:
    """Charges for an intraday buy + sell of `qty` shares, split by type."""
    exchange = symbol.split("_", 1)[0] if "_" in symbol else "NSE"
    buy = order_charges(rates, qty * buy_price, "BUY", exchange)
    sell = order_charges(rates, qty * sell_price, "SELL", exchange)
    return {k: round(buy[k] + sell[k], 2) for k in buy}
