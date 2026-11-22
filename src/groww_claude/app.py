"""Flask app: a local, read-only dashboard for a Groww account."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request

from .broker import BrokerError, ReadOnlyGroww
from .config import PROJECT_ROOT, CredentialsError, load_credentials
from .watchlist import Watchlist


def create_app(broker: ReadOnlyGroww | None = None, watchlist_path: Path | None = None) -> Flask:
    app = Flask(__name__)
    broker = broker or ReadOnlyGroww(load_credentials)
    watchlist = Watchlist(watchlist_path or PROJECT_ROOT / "data" / "watchlist.json")

    def safe(fn) -> tuple[Any, str | None]:
        try:
            return fn(), None
        except (BrokerError, CredentialsError) as exc:
            return None, str(exc)

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/profile")
    def profile():
        return _respond(*safe(broker.profile))

    @app.get("/api/funds")
    def funds():
        return _respond(*safe(broker.margins))

    @app.get("/api/holdings")
    def holdings():
        return _respond(*safe(broker.holdings))

    @app.get("/api/positions")
    def positions():
        return _respond(*safe(broker.positions))

    @app.get("/api/watchlist")
    def get_watchlist():
        symbols = watchlist.items()
        quotes, err = safe(lambda: broker.ltp(symbols)) if symbols else ({}, None)
        rows = [{"symbol": s, "ltp": (quotes or {}).get(s)} for s in symbols]
        return jsonify({"data": rows, "error": err})

    @app.post("/api/watchlist")
    def add_watchlist():
        try:
            sym = watchlist.add((request.get_json(silent=True) or {}).get("symbol", ""))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"data": sym, "error": None})

    @app.delete("/api/watchlist/<symbol>")
    def remove_watchlist(symbol: str):
        try:
            watchlist.remove(symbol)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"data": symbol, "error": None})

    @app.post("/api/reconnect")
    def reconnect():
        broker.reset()
        return jsonify({"data": "ok", "error": None})

    return app


def _respond(data: Any, error: str | None):
    return jsonify({"data": data, "error": error}), (200 if error is None else 502)


def main() -> None:
    port = int(os.getenv("FLASK_PORT", "5050"))
    # Bind to localhost only: this page shows private account data.
    create_app().run(host="127.0.0.1", port=port, debug=False)
