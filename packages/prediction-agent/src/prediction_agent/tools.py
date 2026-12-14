"""Read-only tools the model can call. They work only on the PredictionInput the caller
sent (no network, no files, no database), so the agent stays independent of where the
data came from. Plain functions here; llm.py wraps them as in-process MCP tools.

Add a tool: write `fn(data: PredictionInput, **args) -> dict` and list it in TOOLS.
"""

from __future__ import annotations

import statistics
from collections.abc import Callable

from .contract import Instrument, PredictionInput

MAX_ROWS = 250


class ToolError(ValueError):
    """A bad tool call; the message goes back to the model so it can correct itself."""


def find(data: PredictionInput, symbol: str) -> Instrument:
    sym = (symbol or "").strip().upper()
    for inst in [*data.instruments, *data.context]:
        if inst.symbol == sym:
            return inst
    known = ", ".join(i.symbol for i in [*data.instruments, *data.context])
    raise ToolError(f"{symbol!r} is not in the input. Use one of: {known}")


def _r(x: float | None, d: int = 3) -> float | None:
    return None if x is None else round(x, d)


def gaps_pct(inst: Instrument) -> list[float]:
    """Overnight gaps in %: each session's open vs the previous session's close."""
    s = inst.sessions
    return [(s[i].open / s[i - 1].close - 1) * 100 for i in range(1, len(s))]


def gap_stats(data: PredictionInput, symbol: str, sessions: int = 30) -> dict:
    """Distribution of recent overnight gaps (%)."""
    inst = find(data, symbol)
    g = gaps_pct(inst)[-max(1, min(int(sessions), MAX_ROWS)) :]
    if not g:
        return {"symbol": inst.symbol, "gaps": 0}
    a = sorted(abs(x) for x in g)
    return {
        "symbol": inst.symbol,
        "gaps": len(g),
        "mean_pct": _r(statistics.fmean(g)),
        "median_pct": _r(statistics.median(g)),
        "mean_abs_pct": _r(statistics.fmean(a)),
        "p80_abs_pct": _r(a[min(len(a) - 1, int(0.8 * len(a)))]),
        "max_up_pct": _r(max(g)),
        "max_down_pct": _r(min(g)),
        "up_share_pct": _r(100 * sum(x > 0 for x in g) / len(g), 1),
        "last_5_pct": [_r(x) for x in g[-5:]],
    }


def sessions(data: PredictionInput, symbol: str, count: int = 10) -> dict:
    """The last N daily sessions with the gap into each."""
    inst = find(data, symbol)
    n = max(1, min(int(count), MAX_ROWS))
    rows, g = [], [None, *gaps_pct(inst)]
    for s, gap in list(zip(inst.sessions, g, strict=True))[-n:]:
        rows.append(
            {
                "date": s.date.isoformat(),
                "open": s.open,
                "high": s.high,
                "low": s.low,
                "close": s.close,
                "vwap": s.vwap,
                "volume": s.volume,
                "day_return_pct": _r((s.close / s.open - 1) * 100),
                "gap_in_pct": _r(gap),
            }
        )
    return {"symbol": inst.symbol, "sessions": rows}


def intraday(data: PredictionInput, symbol: str, count: int = 12) -> dict:
    """The last N intraday candles of the latest session (closing momentum)."""
    inst = find(data, symbol)
    n = max(1, min(int(count), 400))
    if not inst.intraday:
        return {"symbol": inst.symbol, "candles": [], "note": "No intraday candles supplied"}
    return {
        "symbol": inst.symbol,
        "candles": [
            {
                "time": c.ts.strftime("%Y-%m-%d %H:%M"),
                "open": c.open,
                "high": c.high,
                "low": c.low,
                "close": c.close,
                "volume": c.volume,
            }
            for c in inst.intraday[-n:]
        ],
    }


def baselines(data: PredictionInput, symbol: str) -> dict:
    """The caller's baseline forecasts for one instrument, with their track records."""
    inst = find(data, symbol)
    close = inst.last.close
    return {
        "symbol": inst.symbol,
        "last_close": close,
        "baselines": [
            {**b.model_dump(), "predicted_change_pct": _r((b.predicted / close - 1) * 100)}
            for b in inst.baselines
        ],
    }


# name -> (function, description, {param: (type, description, required)})
TOOLS: dict[str, tuple[Callable[..., dict], str, dict[str, tuple[type, str, bool]]]] = {
    "baselines": (
        baselines,
        "The caller's baseline forecasts for one instrument (e.g. statistical models), each "
        "with its backtest record: hit rate, mean/median/p80 absolute error, bias.",
        {"symbol": (str, "Symbol exactly as given", True)},
    ),
    "gap_stats": (
        gap_stats,
        "Distribution of the instrument's recent overnight gaps (open vs previous close): "
        "mean, median, mean/p80 absolute, extremes, share of up gaps, last 5.",
        {
            "symbol": (str, "Symbol exactly as given", True),
            "sessions": (int, "How many recent gaps (default 30)", False),
        },
    ),
    "sessions": (
        sessions,
        "Daily OHLC, VWAP, volume, day return and opening gap for the last N sessions.",
        {
            "symbol": (str, "Symbol exactly as given", True),
            "count": (int, "How many sessions (default 10)", False),
        },
    ),
    "intraday": (
        intraday,
        "The last N intraday candles of the latest session, to judge closing momentum.",
        {
            "symbol": (str, "Symbol exactly as given", True),
            "count": (int, "How many candles (default 12)", False),
        },
    ),
}


def call(data: PredictionInput, name: str, args: dict) -> dict:
    if name not in TOOLS:
        raise ToolError(f"Unknown tool {name!r}")
    fn, _, params = TOOLS[name]
    unknown = set(args) - set(params)
    if unknown:
        raise ToolError(f"Unknown argument(s): {', '.join(sorted(unknown))}")
    return fn(data, **args)
