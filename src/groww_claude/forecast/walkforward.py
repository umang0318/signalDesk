"""Walk-forward backtest: for each test session, train on the previous N sessions only,
predict the next open, then compare with the real open. Nothing is fitted on the
sessions being scored."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from .base import OpenModel

LADDER = (0.05, 0.1, 0.25, 0.5, 1.0)  # % bands always reported next to the chosen one


def error_pct(predicted: float, actual: float) -> float:
    return (predicted / actual - 1) * 100


def walk_forward(
    table: pd.DataFrame, model: OpenModel, window: int, test_days: int, tolerance_pct: float
) -> list[dict]:
    """Score the last `test_days` sessions whose next open is known. Each prediction uses
    only the `window` sessions before it (their gaps were known by then)."""
    known = table.dropna(subset=["next_open"])
    rows = []
    positions = [table.index.get_loc(d) for d in known.index]
    for pos in positions[-test_days:] if test_days > 0 else []:
        if pos < 1:
            continue
        train = table.iloc[max(0, pos - window) : pos].dropna(subset=["gap"])
        if train.empty:
            continue
        today = table.iloc[pos]
        pred = model.predict(train, today)
        actual = float(today["next_open"])
        err = error_pct(pred, actual)
        rows.append(
            {
                "date": table.index[pos].isoformat(),
                "target_date": today["next_date"].isoformat(),
                "close": round(float(today["close"]), 2),
                "predicted": round(pred, 2),
                "actual": round(actual, 2),
                "error_pct": round(err, 4),
                "actual_gap_pct": round(float(today["gap"]) * 100, 4),
                "predicted_gap_pct": round((pred / float(today["close"]) - 1) * 100, 4),
                "hit": abs(err) <= tolerance_pct + 1e-12,
                "train_days": len(train),
            }
        )
    return rows


def summarize(rows: list[dict], tolerance_pct: float) -> dict:
    """Hit rates at the chosen band and the ladder, plus error statistics (all in %)."""
    n = len(rows)
    bands = sorted({*LADDER, tolerance_pct})
    if not n:
        return {"days": 0, "hit_rate": None, "hits": 0, "ladder": {str(b): None for b in bands}}
    err = np.array([r["error_pct"] for r in rows])
    abs_err = np.abs(err)
    pg = np.array([r["predicted_gap_pct"] for r in rows])
    ag = np.array([r["actual_gap_pct"] for r in rows])
    moved = (np.sign(pg) != 0) & (np.sign(ag) != 0)
    hits = int((abs_err <= tolerance_pct + 1e-12).sum())
    return {
        "days": n,
        "hits": hits,
        "hit_rate": round(hits / n * 100, 1),
        "ladder": {str(b): round(float((abs_err <= b + 1e-12).mean()) * 100, 1) for b in bands},
        "mae_pct": round(float(abs_err.mean()), 4),
        "median_ae_pct": round(float(np.median(abs_err)), 4),
        "rmse_pct": round(math.sqrt(float((err**2).mean())), 4),
        "bias_pct": round(float(err.mean()), 4),
        "p80_ae_pct": round(float(np.quantile(abs_err, 0.8)), 4),
        "avg_abs_gap_pct": round(float(np.abs(ag).mean()), 4),
        "direction_rate": round(float((np.sign(pg[moved]) == np.sign(ag[moved])).mean()) * 100, 1)
        if moved.any()
        else None,
    }
