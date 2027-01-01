"""Settings: config.toml [intraday_scan]."""

from __future__ import annotations

import math
from dataclasses import dataclass, fields


@dataclass(frozen=True)
class ScanConfig:
    price_min: float = 10.0
    price_max: float = 20_000.0
    avg_volume_min: float = 1_000_000.0  # shares a day (10 lakh)
    avg_volume_sessions: int = 20
    atr_sessions: int = 14
    atr_min_pct: float = 2.0  # ATR as % of price
    mcap_min_cr: float = 30_000.0
    gap_min_pct: float = 2.0
    preopen_min: float = 0.0  # shares; 0 = not chosen yet, nothing is dropped
    volradar_multiple: float = 2.0  # volume so far against the usual volume by that time
    volradar_min_move_pct: float = 2.0  # up or down from the previous close
    candle_requests_per_minute: int = 30  # the radar's share of the Groww limit
    near_circuit_pct: float = 1.0  # within this % of a price limit
    sector_move_min: int = 3  # results in one sector
    top: int = 10  # results shown per scan
    history_sessions: int = 40  # daily candles kept ready; ATR settles over more than 14

    def __post_init__(self) -> None:
        for f in fields(self):
            value = getattr(self, f.name)
            if not math.isfinite(value) or value < 0 or (value == 0 and f.name != "preopen_min"):
                raise ValueError(f"config.toml: intraday_scan.{f.name} must be greater than 0")
        if self.price_min > self.price_max:
            raise ValueError("config.toml: intraday_scan.price_min is above price_max")
        if self.history_sessions <= max(self.avg_volume_sessions, self.atr_sessions):
            raise ValueError(
                "config.toml: intraday_scan.history_sessions must be more than "
                "avg_volume_sessions and atr_sessions"
            )

    @classmethod
    def from_dict(cls, raw: dict) -> ScanConfig:
        kinds = {f.name: type(f.default) for f in fields(cls)}
        if unknown := sorted(set(raw) - set(kinds)):
            raise ValueError(f"config.toml: unknown [intraday_scan] settings {unknown}")
        return cls(**{name: kinds[name](value) for name, value in raw.items()})
