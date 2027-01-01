"""HTML pages. Each strategy page is generated from the strategy registry."""

from __future__ import annotations

from datetime import date

from flask import Blueprint, abort, render_template

from ..forecast import all_models
from ..forecast.page import PAGE_PARAMS, model_param
from ..strategies import all_strategies, get_strategy
from .common import svc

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


@bp.get("/next-open")
def next_open():
    return render_template(
        "next_open.html",
        page="next-open",
        models=all_models(),
        page_params=[model_param(), *PAGE_PARAMS],
        defaults=svc().settings.next_open_defaults,
    )


@bp.get("/prediction-agent")
def prediction_agent():
    return render_template(
        "prediction.html",
        page="prediction-agent",
        page_params=PAGE_PARAMS,
        defaults=svc().settings.next_open_defaults,
    )


@bp.get("/scanner")
def scanner():
    return render_template("scanner.html", page="scanner")


@bp.get("/intraday-scans")
def intraday_scans():
    return render_template("intraday_scans.html", page="intraday-scans")


@bp.get("/backtest")
def backtest():
    return render_template("backtest.html", page="backtest", strategies=all_strategies())


@bp.get("/journal")
def journal():
    return render_template("journal.html", page="journal", today=date.today().isoformat())
