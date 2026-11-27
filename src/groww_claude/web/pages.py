"""HTML pages. Each strategy page is generated from the strategy registry."""

from __future__ import annotations

from datetime import date

from flask import Blueprint, abort, render_template

from ..strategies import all_strategies, get_strategy

bp = Blueprint("pages", __name__)


@bp.get("/")
def dashboard():
    return render_template("dashboard.html", page="dashboard")


@bp.get("/watchlists")
def watchlists():
    return render_template("watchlists.html", page="watchlists")


@bp.get("/strategies/<slug>")
def strategy(slug: str):
    cls = get_strategy(slug) or abort(404)
    return render_template("strategy.html", page=slug, strategy=cls)


@bp.get("/compare")
def compare():
    return render_template("compare.html", page="compare", strategies=all_strategies())


@bp.get("/backtest")
def backtest():
    return render_template("backtest.html", page="backtest", strategies=all_strategies())


@bp.get("/journal")
def journal():
    return render_template("journal.html", page="journal", today=date.today().isoformat())
