"""Built-in next-open models, from naive baselines to a small regularised regression.

The naive "previous close" model is the yardstick: a model that can't beat it on mean
absolute error has learned nothing useful from the candles."""

from __future__ import annotations

import numpy as np
import pandas as pd

from ..strategies.base import Param
from . import register_model
from .base import OpenModel
from .features import FEATURES


@register_model
class PrevClose(OpenModel):
    slug = "prev_close"
    name = "Previous close (baseline)"
    description = "Next open = last traded price of the session. The yardstick to beat."
    order = 10

    def predict(self, train: pd.DataFrame, today: pd.Series) -> float:
        return float(today["close"])


@register_model
class Vwap30(OpenModel):
    slug = "vwap30"
    name = "Last-30-min VWAP"
    description = (
        "Next open = volume-weighted price of the last 30 minutes, close to how NSE sets "
        "the official closing price."
    )
    order = 20

    def predict(self, train: pd.DataFrame, today: pd.Series) -> float:
        return float(today["vwap30"])


@register_model
class MedianGap(OpenModel):
    slug = "median_gap"
    name = "Close + median gap"
    description = "Next open = close x (1 + median overnight gap of the training window)."
    order = 30

    def predict(self, train: pd.DataFrame, today: pd.Series) -> float:
        gap = float(train["gap"].median()) if len(train) else 0.0
        return float(today["close"]) * (1 + gap)


@register_model
class RidgeGap(OpenModel):
    slug = "ridge_gap"
    name = "Ridge regression on gap"
    description = (
        "Fits the overnight gap on end-of-day features (session and last-30-min returns, "
        "close vs VWAP, close in range, own opening gap) with ridge shrinkage, refitted "
        "every day on the training window only. Predicted gaps are clipped to the range "
        "seen in training."
    )
    order = 40
    params = [
        Param(
            "ridge_lambda",
            "Ridge shrinkage",
            10.0,
            "float",
            0,
            1000,
            help="Higher = trust the features less (0 = plain least squares, which overfits).",
        ),
    ]
    min_train = 10  # fewer rows than this: fall back to the median gap

    def predict(self, train: pd.DataFrame, today: pd.Series) -> float:
        close = float(today["close"])
        if len(train) < self.min_train:
            return MedianGap().predict(train, today)
        cols = list(FEATURES)
        x = train[cols].to_numpy(float)
        y = train["gap"].to_numpy(float)
        mu, sd = x.mean(axis=0), x.std(axis=0)
        sd[sd == 0] = 1.0
        z = (x - mu) / sd
        lam = float(self.settings["ridge_lambda"])
        beta = np.linalg.solve(
            z.T @ z + lam * np.eye(len(cols)) + 1e-9 * np.eye(len(cols)), z.T @ (y - y.mean())
        )
        zt = (today[cols].to_numpy(float) - mu) / sd
        gap = float(y.mean() + zt @ beta)
        gap = min(max(gap, float(y.min())), float(y.max()))
        return close * (1 + gap)
