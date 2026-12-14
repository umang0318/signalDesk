"""Prediction agent API: builds the agent's input from our data and talks to the separate
agent process over HTTP. Nothing is saved here (the agent keeps its own job log)."""

from __future__ import annotations

import os

from flask import Blueprint, request
from prediction_agent.client import AgentClient, AgentUnavailable
from pydantic import ValidationError

from .. import watchlist as wl
from ..forecast.page import PAGE_PARAMS
from ..prediction import DEFAULT_URL, build_input
from .common import (
    KNOWN_ERRORS,
    fail,
    flag,
    ok,
    source_from,
    split_symbols,
    svc,
    symbols_for_watchlist,
)

bp = Blueprint("prediction", __name__, url_prefix="/api/prediction-agent")


def agent_settings() -> dict:
    return svc().settings.prediction_agent


def client() -> AgentClient:
    url = os.getenv("PREDICTION_AGENT_URL") or agent_settings().get("url") or DEFAULT_URL
    return AgentClient(url, timeout=10)


def _job(job) -> dict:
    return job.model_dump(mode="json")


@bp.get("/health")
def health():
    try:
        return ok(client().health().model_dump(mode="json"))
    except AgentUnavailable as exc:
        return fail(str(exc), 503)


@bp.post("/jobs")
def submit():
    services = svc()
    body = request.get_json(silent=True) or {}
    params = body.get("params") or {}
    defaults = services.settings.next_open_defaults
    cfg = agent_settings()
    try:
        page = {
            p.name: p.coerce(
                defaults.get(p.name) if params.get(p.name) in (None, "") else params[p.name]
            )
            for p in PAGE_PARAMS
        }
        symbols = split_symbols(body.get("symbols")) or symbols_for_watchlist(body.get("watchlist"))
        symbols = list(dict.fromkeys(wl.normalise(s) for s in symbols))
        data, skipped = build_input(
            services.store(source_from(body.get("source"))),
            symbols,
            now=services.clock(),
            window=page["window_days"],
            test_days=page["test_days"],
            tolerance_pct=page["tolerance_pct"],
            model_defaults=defaults,
            context_symbols=[str(s).upper() for s in cfg.get("context_symbols", [])],
            intraday_bars=int(cfg.get("intraday_bars", 24)),
            web_search=flag(body.get("web_search")),
            notes=(body.get("notes") or "").strip()[:2000] or None,
        )
        if data is None:
            return fail(
                "No ticker had enough candle data: "
                + "; ".join(f"{k}: {v}" for k, v in skipped.items())
            )
        job = client().submit(data)
    except AgentUnavailable as exc:
        return fail(str(exc), 503)
    except ValidationError as exc:
        return fail(f"Couldn't build the agent input: {exc.errors()[0]['msg']}")
    except KNOWN_ERRORS as exc:
        return fail(str(exc))
    return ok({"job": _job(job), "skipped": skipped})


@bp.get("/jobs/<job_id>")
def get_job(job_id: str):
    try:
        return ok(_job(client().get(job_id)))
    except AgentUnavailable as exc:
        return fail(str(exc), 404 if "No such" in str(exc) else 503)


@bp.get("/jobs")
def recent():
    try:
        return ok([_job(j) for j in client().recent(int(request.args.get("limit", 10)))])
    except AgentUnavailable as exc:
        return fail(str(exc), 503)
