"""Next-day opening price forecasts: pluggable models + an honest walk-forward backtest.

Not a trading strategy: nothing here emits buy/sell calls or touches orders. Each model
looks only at 5-minute candles up to a session's close and predicts the next session's
opening price. Modules in this package that define an `OpenModel` subclass decorated with
`@register_model` are picked up automatically (dropdown on the page, row in the
model comparison).
"""

from __future__ import annotations

import importlib
import pkgutil

from .base import OpenModel

_MODELS: dict[str, type[OpenModel]] = {}
_NOT_MODELS = {"base", "features", "walkforward", "service", "page"}


def register_model(cls: type[OpenModel]) -> type[OpenModel]:
    _MODELS[cls.slug] = cls
    return cls


def all_models() -> list[type[OpenModel]]:
    _discover()
    return sorted(_MODELS.values(), key=lambda c: (c.order, c.name))


def get_model(slug: str) -> type[OpenModel] | None:
    _discover()
    return _MODELS.get(slug)


_discovered = False


def _discover() -> None:
    global _discovered
    if _discovered:
        return
    for mod in pkgutil.iter_modules(__path__):
        if mod.name not in _NOT_MODELS:
            importlib.import_module(f"{__name__}.{mod.name}")
    _discovered = True


__all__ = ["OpenModel", "all_models", "get_model", "register_model"]
