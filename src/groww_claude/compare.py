"""Compare strategies: which tickers each one reports, their union, intersection and
the tickers only one strategy reports.

Strategy-agnostic: works with any registered Strategy (and several copies of the same
strategy with different params). Two ways to decide what a strategy "reports":

  session  tickers with a buy call (or a short-sell call, if included) on the latest
           session, from the live scan. Nothing is saved to the alerts table.
  range    tickers the strategy traded at least once in a date range (backtest).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

from . import trace
from .backtest import run_backtest
from .charges import ChargeRates
from .live import scan
from .marketdata import CandleStore
from .strategies import Strategy

log = logging.getLogger(__name__)

MODES = ("session", "range")


@dataclass
class Run:
    """One strategy with its params, as picked on the compare page."""

    key: str  # unique within a comparison, e.g. "vwap-reins" or "vwap-reins#2"
    label: str  # shown in the UI, e.g. "VWAP Reins (2)"
    strategy: Strategy


def make_runs(strategies: list[Strategy]) -> list[Run]:
    """Give each strategy a unique key/label; copies of one strategy get (2), (3), ..."""
    seen: dict[str, int] = {}
    runs = []
    for strat in strategies:
        n = seen[strat.slug] = seen.get(strat.slug, 0) + 1
        key = strat.slug if n == 1 else f"{strat.slug}#{n}"
        label = strat.name if n == 1 else f"{strat.name} ({n})"
        runs.append(Run(key, label, strat))
    return runs


def compare_reports(reports: Mapping[str, Mapping[str, dict]]) -> dict:
    """Pure set logic. `reports` maps run key -> {symbol: details} (insertion order kept).

    Returns the union (sorted), the intersection, per-run "only in" lists and what each
    run is missing, plus a ticker x run matrix sorted by how many runs report the ticker."""
    keys = list(reports)
    sets = {k: set(v) for k, v in reports.items()}
    union = sorted(set().union(*sets.values())) if sets else []
    common = sorted(set.intersection(*sets.values())) if sets else []
    only = {k: sorted(s - set().union(*(sets[o] for o in keys if o != k))) for k, s in sets.items()}
    missing = {k: sorted(set(union) - s) for k, s in sets.items()}
    matrix = [
        {
            "symbol": sym,
            "count": sum(sym in sets[k] for k in keys),
            "by": {k: reports[k].get(sym) for k in keys if sym in sets[k]},
        }
        for sym in union
    ]
    matrix.sort(key=lambda r: (-r["count"], r["symbol"]))
    overlap = {
        a: {b: len(sets[a] & sets[b]) for b in keys} for a in keys
    }  # pairwise shared tickers (diagonal = run's own count)
    return {
        "union": union,
        "intersection": common,
        "only": only,
        "missing": missing,
        "matrix": matrix,
        "overlap": overlap,
        "counts": {k: len(s) for k, s in sets.items()},
    }


def _session_report(store, strategy, symbols, include_shorts, rates) -> tuple[dict, dict, dict]:
    data = scan(store, strategy, symbols, include_shorts, rates=rates)
    found: dict[str, dict] = {}
    # Alerts are newest first; walk oldest first so "first" is the first call of the day.
    for a in sorted(data["alerts"], key=lambda a: a["time"]):
        if a["signal"] == "SHORT" and not include_shorts:
            continue
        row = found.setdefault(
            a["symbol"], {"first_time": a["time"][11:], "signal": a["signal"], "calls": 0}
        )
        row["calls"] += 1
        row["signal"] = a["signal"]  # latest: BUY (open), EXIT (closed) or SHORT
        if a.get("net_pnl") is not None:
            row["net_pnl"] = round(row.get("net_pnl", 0.0) + a["net_pnl"], 2)
    meta = {"as_of": data["as_of"], "notes": data["notes"]}
    return found, data["errors"], meta


def _range_report(store, strategy, symbols, start, end, include_shorts, rates):
    data = run_backtest(store, strategy, symbols, start, end, rates, include_shorts)
    found = {
        row["symbol"]: {
            "trades": row["trades"],
            "net_pnl": row["net_pnl"],
            "win_rate": row["win_rate"],
        }
        for row in data["per_symbol"]
        if row["trades"]
    }
    s = data["summary"]
    meta = {"trades": s["trades"], "net_pnl": s["net_pnl"], "win_rate": s["win_rate"]}
    return found, data["errors"], meta


def run_compare(
    store: CandleStore,
    strategies: list[Strategy],
    symbols: list[str],
    mode: str = "session",
    start: date | None = None,
    end: date | None = None,
    include_shorts: bool = False,
    rates: ChargeRates | None = None,
) -> dict:
    """Run every strategy over the same tickers and compare what each reports."""
    if not strategies:
        raise ValueError("Pick at least one strategy to compare")
    if mode not in MODES:
        raise ValueError(f"Mode must be one of: {', '.join(MODES)}")
    if mode == "range" and (not start or not end or start > end):
        raise ValueError("Pick a valid date range")
    runs = make_runs(strategies)
    reports: dict[str, dict] = {}
    out_runs = []
    for run in runs:
        with trace.span("compare.run", _key=run.key, mode=mode, symbols=len(symbols)):
            if mode == "session":
                found, errors, meta = _session_report(
                    store, run.strategy, symbols, include_shorts, rates
                )
            else:
                found, errors, meta = _range_report(
                    store, run.strategy, symbols, start, end, include_shorts, rates
                )
        reports[run.key] = found
        out_runs.append(
            {
                "key": run.key,
                "label": run.label,
                "slug": run.strategy.slug,
                "settings": run.strategy.settings,
                "errors": errors,
                **meta,
            }
        )
    result = compare_reports(reports)
    log.info(
        "Compare %s (%s): %d tickers, union %d, common %d",
        ", ".join(r.key for r in runs),
        mode,
        len(symbols),
        len(result["union"]),
        len(result["intersection"]),
    )
    return {
        "mode": mode,
        "runs": out_runs,
        "symbols_scanned": len(symbols),
        "shorts_included": include_shorts,
        "data_stats": store.stats.as_dict(),
        **result,
    }
