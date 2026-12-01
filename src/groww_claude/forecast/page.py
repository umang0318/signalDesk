"""Page-level settings of the next-open forecast (shared by the page and the API)."""

from __future__ import annotations

from ..strategies.base import Param
from . import all_models

PAGE_PARAMS = [
    Param(
        "window_days",
        "Training window (sessions)",
        30,
        "int",
        5,
        120,
        help="Each prediction learns only from this many sessions before it.",
    ),
    Param(
        "test_days",
        "Backtest sessions",
        30,
        "int",
        1,
        120,
        help="How many past sessions to score walk-forward (each with its own window).",
    ),
    Param(
        "tolerance_pct",
        "Tolerance (±%)",
        0.05,
        "float",
        0.001,
        5,
        help="A prediction counts as a hit if it is within this % of the actual open.",
    ),
]


def model_param():
    choices = tuple((m.slug, m.name) for m in all_models())
    return Param("model", "Model", "ridge_gap", "choice", choices=choices)
