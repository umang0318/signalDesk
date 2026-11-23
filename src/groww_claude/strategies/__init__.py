"""Strategy registry. Modules in this package are imported automatically."""

from __future__ import annotations

import importlib
import pkgutil

from .base import BUY, NONE, SELL, Indicator, Param, Strategy

_REGISTRY: dict[str, type[Strategy]] = {}


def register(cls: type[Strategy]) -> type[Strategy]:
    _REGISTRY[cls.slug] = cls
    return cls


def all_strategies() -> list[type[Strategy]]:
    _discover()
    return sorted(_REGISTRY.values(), key=lambda c: c.name)


def get_strategy(slug: str) -> type[Strategy] | None:
    _discover()
    return _REGISTRY.get(slug)


_discovered = False


def _discover() -> None:
    global _discovered
    if _discovered:
        return
    for mod in pkgutil.iter_modules(__path__):
        if mod.name != "base":
            importlib.import_module(f"{__name__}.{mod.name}")
    _discovered = True


__all__ = [
    "BUY",
    "NONE",
    "SELL",
    "Indicator",
    "Param",
    "Strategy",
    "all_strategies",
    "get_strategy",
    "register",
]
