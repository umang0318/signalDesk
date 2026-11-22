"""Local watchlist stored as JSON. Groww's Trade API does not expose app watchlists."""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path

_SYMBOL_RE = re.compile(r"^(NSE|BSE)_[A-Z0-9&\-]{1,30}$")


class Watchlist:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def items(self) -> list[str]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text())
        except json.JSONDecodeError:
            return []
        return [s for s in data.get("symbols", []) if isinstance(s, str)]

    def _save(self, symbols: list[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"symbols": symbols}, indent=2))

    @staticmethod
    def normalise(raw: str) -> str:
        sym = raw.strip().upper().replace(" ", "")
        if "_" not in sym:
            sym = f"NSE_{sym}"
        if not _SYMBOL_RE.match(sym):
            raise ValueError("Use a symbol like RELIANCE, NSE_INFY or BSE_TCS")
        return sym

    def add(self, raw: str) -> str:
        sym = self.normalise(raw)
        with self._lock:
            items = self.items()
            if sym not in items:
                items.append(sym)
                self._save(items)
        return sym

    def remove(self, raw: str) -> None:
        sym = self.normalise(raw)
        with self._lock:
            self._save([s for s in self.items() if s != sym])
