"""The contract every next-open model implements."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar

import pandas as pd

from ..strategies.base import Param


@dataclass
class OpenModel(ABC):
    """Predicts the next session's opening price from one ticker's daily feature table.

    `predict(train, today)`:
      train  rows for the previous sessions (oldest first), each with its features and
             the `gap` that followed it (next open / that close - 1). Only sessions
             whose next open was already known at `today`'s close are included, so a
             model can never see the answer it is predicting.
      today  the feature row of the session just closed (see features.FEATURES).
    Returns the predicted opening price of the next session (rupees).
    """

    slug: ClassVar[str]
    name: ClassVar[str]
    description: ClassVar[str]
    params: ClassVar[list[Param]] = []
    order: ClassVar[int] = 50  # position in dropdowns / comparison table

    settings: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for p in self.params:
            self.settings.setdefault(p.name, p.default)

    @classmethod
    def from_form(cls, form: dict[str, Any], defaults: dict[str, Any] | None = None) -> OpenModel:
        defaults = defaults or {}
        values = {}
        for p in cls.params:
            raw = form.get(p.name)
            values[p.name] = p.coerce(defaults.get(p.name) if raw in (None, "") else raw)
        return cls(values)

    @abstractmethod
    def predict(self, train: pd.DataFrame, today: pd.Series) -> float: ...
