"""The agent as its own process: a small JSON API on 127.0.0.1 (standard library only).

  GET  /health                   AgentHealth
  POST /v1/predictions           body PredictionInput -> 202 PredictionJob (queued)
  GET  /v1/predictions/<id>      PredictionJob (poll until status is done/failed)
  GET  /v1/predictions?limit=N   recent PredictionJobs, newest first

Errors come back as ErrorReply {"error": "..."} with a 4xx/5xx status. Runs are queued
and executed by `workers` threads (one by default, to be gentle on subscription limits).
Jobs live in memory; finished ones are also appended to `log_file` (JSON lines).
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import anyio
from pydantic import BaseModel, ValidationError

from . import __version__, logs, trace
from .agent import PredictionAgent, PredictionError
from .auth import SubscriptionAuthError, has_oauth_token
from .config import AgentConfig
from .contract import AgentHealth, AuthInfo, ErrorReply, PredictionInput, PredictionJob, Status

log = logging.getLogger(__name__)
access = logging.getLogger("prediction_agent.access")

MAX_BODY = 8 * 1024 * 1024


class JobStore:
    def __init__(self, agent: PredictionAgent, config: AgentConfig) -> None:
        self.agent = agent
        self.config = config
        self._jobs: OrderedDict[str, PredictionJob] = OrderedDict()
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(config.workers, thread_name_prefix="predict")
        self.removed_env: list[str] = []

    def submit(self, data: PredictionInput) -> PredictionJob:
        job = PredictionJob(
            request_id=data.request_id, symbols=[i.symbol for i in data.instruments]
        )
        self._put(job)
        log.info("Job %s queued: %s", job.id, ", ".join(job.symbols))
        self._pool.submit(self._run, job.id, data)
        return job

    def get(self, job_id: str) -> PredictionJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def recent(self, limit: int = 20) -> list[PredictionJob]:
        with self._lock:
            return list(reversed(self._jobs.values()))[:limit]

    def counts(self) -> dict[str, int]:
        with self._lock:
            jobs = list(self._jobs.values())
        return {s: sum(j.status == s for j in jobs) for s in (Status.QUEUED, Status.RUNNING)}

    def _put(self, job: PredictionJob) -> None:
        with self._lock:
            self._jobs[job.id] = job
            while len(self._jobs) > self.config.keep_jobs:
                oldest = next(iter(self._jobs.values()))
                if not oldest.finished:
                    break
                self._jobs.popitem(last=False)

    def _update(self, job_id: str, **fields) -> PredictionJob:
        with self._lock:
            job = self._jobs[job_id].model_copy(update=fields)
            self._jobs[job_id] = job
            return job

    def _run(self, job_id: str, data: PredictionInput) -> None:
        logs.job_id.set(job_id)  # tags every log line of this run
        transcript = logs.Transcript(
            self.config.transcripts_dir if self.config.logging.transcripts else None,
            job_id,
            data.request_id,
        )
        logs.current.set(transcript)
        transcript.set(symbols=[i.symbol for i in data.instruments], options=data.options)
        self._update(job_id, status=Status.RUNNING)
        started = time.monotonic()
        waited = self._waited(job_id)
        log.info("Job running (waited %.1f s in queue)", waited)
        root = trace.Span("job", symbols=",".join(transcript.data["symbols"]), waited_s=waited)
        root.start(tag=f"job {job_id}")
        try:
            output = anyio.run(self.agent.predict, data)
            job = self._update(
                job_id, status=Status.DONE, output=output, finished_at=datetime.now(UTC)
            )
        except (PredictionError, SubscriptionAuthError) as exc:
            job = self._fail(job_id, str(exc))
        except Exception as exc:  # never kill the worker
            log.exception("Job crashed")
            job = self._fail(job_id, f"Agent error: {exc}")
        root.note["status"] = job.status.value
        root.end()
        secs = time.monotonic() - started
        transcript.set(status=job.status.value, error=job.error, seconds=round(secs, 2))
        transcript.set(output=job.output)
        path = transcript.save()
        log.info(
            "Job %s in %.1f s%s",
            job.status.value,
            secs,
            f" (transcript {path.name})" if path else "",
        )
        self._log(job)

    def _waited(self, job_id: str) -> float:
        job = self.get(job_id)
        return (datetime.now(UTC) - job.created_at).total_seconds() if job else 0.0

    def _fail(self, job_id: str, message: str) -> PredictionJob:
        log.warning("Job failed: %s", message)
        return self._update(
            job_id, status=Status.FAILED, error=message, finished_at=datetime.now(UTC)
        )

    def _log(self, job: PredictionJob) -> None:
        path = self.config.log_file
        if not path:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(job.model_dump_json() + "\n")
        except OSError as exc:
            log.warning("Couldn't write %s: %s", path, exc)

    def health(self) -> AgentHealth:
        backend = self.agent.backend
        c = self.counts()
        return AgentHealth(
            version=__version__,
            llm_model=self.config.model,
            web_search_default=self.config.web_search_default,
            auth=AuthInfo(
                removed_env=self.removed_env,
                oauth_token_env=has_oauth_token(),
                cli=self.config.cli_path or "bundled",
                last_api_key_source=getattr(backend, "last_api_key_source", None),
            ),
            queued=c[Status.QUEUED],
            running=c[Status.RUNNING],
        )


def make_handler(store: JobStore) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = f"prediction-agent/{__version__}"

        def log_message(self, fmt, *args):  # route to logging instead of stderr
            log.debug("%s %s", self.address_string(), fmt % args)

        def handle_one_request(self):
            self._t0 = time.monotonic()
            self._span = None
            super().handle_one_request()
            if self._span is not None:  # one trace root per request: [req N]
                self._span.end()
                self._span = None

        def parse_request(self):
            ok = super().parse_request()
            if ok and trace.enabled():
                self._span = trace.Span(f"{self.command} {self.path}").start(
                    tag=trace.next_request_tag()
                )
            return ok

        def send_response(self, code, message=None):
            if getattr(self, "_span", None) is not None:
                self._span.note["status"] = code
            super().send_response(code, message)

        def log_request(self, code="-", size="-"):
            ms = (time.monotonic() - getattr(self, "_t0", time.monotonic())) * 1000
            code = int(code) if str(code).isdigit() else 0
            quiet = self.command == "GET" and code < 400  # polling is chatty
            access.log(
                logging.DEBUG if quiet else (logging.WARNING if code >= 400 else logging.INFO),
                "%s %s -> %s in %.0f ms",
                self.command,
                self.path,
                code,
                ms,
            )

        def _send(self, status: int, body: BaseModel | list[BaseModel]) -> None:
            if isinstance(body, list):
                raw = ("[" + ",".join(b.model_dump_json() for b in body) + "]").encode()
            else:
                raw = body.model_dump_json().encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _error(self, status: int, message: str) -> None:
            self._send(status, ErrorReply(error=message))

        def do_GET(self):  # noqa: N802
            url = urlparse(self.path)
            parts = [p for p in url.path.split("/") if p]
            if parts == ["health"]:
                return self._send(200, store.health())
            if parts == ["v1", "predictions"]:
                try:
                    limit = int(parse_qs(url.query).get("limit", ["20"])[0])
                except ValueError:
                    return self._error(400, "limit must be a number")
                return self._send(200, store.recent(max(1, min(limit, 100))))
            if len(parts) == 3 and parts[:2] == ["v1", "predictions"]:
                job = store.get(parts[2])
                return self._send(200, job) if job else self._error(404, "No such prediction job")
            return self._error(404, "Not found")

        def do_POST(self):  # noqa: N802
            if urlparse(self.path).path.rstrip("/") != "/v1/predictions":
                return self._error(404, "Not found")
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_BODY:
                return self._error(413 if length else 400, "Body must be 1 byte to 8 MB of JSON")
            try:
                data = PredictionInput.model_validate_json(self.rfile.read(length))
            except ValidationError as exc:
                log.warning("Rejected input: %s", _short(exc))
                return self._error(422, _short(exc))
            return self._send(HTTPStatus.ACCEPTED, store.submit(data))

    return Handler


def _short(exc: ValidationError, limit: int = 8) -> str:
    parts = []
    for e in exc.errors()[:limit]:
        where = ".".join(str(p) for p in e["loc"]) or "body"
        parts.append(f"{where}: {e['msg']}")
    more = len(exc.errors()) - limit
    return "Invalid input: " + "; ".join(parts) + (f" (+{more} more)" if more > 0 else "")


def serve(store: JobStore, config: AgentConfig) -> None:
    httpd = ThreadingHTTPServer((config.host, config.port), make_handler(store))
    log.info("Prediction agent %s listening on %s", __version__, config.url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("Stopping")
    finally:
        httpd.server_close()
