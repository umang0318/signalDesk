"""Background jobs: run slow work (e.g. a journal upload) on a worker thread and let the UI
poll its progress. Generic, so any feature can submit a job.

A job function receives its `Job` and reports through it (`job.progress(...)`,
`job.add_issue(...)`) and should check `job.cancelled` between units of work. Jobs live
in memory only: they are status reports, not data. Whatever a job writes to the database
must already be safe on its own if the job stops halfway.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import trace

log = logging.getLogger(__name__)

QUEUED, RUNNING, DONE, FAILED, CANCELLED = "queued", "running", "done", "failed", "cancelled"
FINISHED = (DONE, FAILED, CANCELLED)


@dataclass
class Job:
    kind: str
    label: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = QUEUED
    total: int | None = None  # units of work, once known
    processed: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    issues: list[dict] = field(default_factory=list)  # first `max_issues` problems
    issue_count: int = 0
    max_issues: int = 1000
    message: str = ""
    result: Any = None
    created_at: datetime = field(default_factory=datetime.now)
    finished_at: datetime | None = None
    _cancel: threading.Event = field(default_factory=threading.Event, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # --- called by the worker
    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def progress(self, processed: int | None = None, **counts: int) -> None:
        with self._lock:
            if processed is not None:
                self.processed = processed
            for k, v in counts.items():
                self.counts[k] = self.counts.get(k, 0) + v

    def add_issue(self, **issue: Any) -> None:
        with self._lock:
            self.issue_count += 1
            if len(self.issues) < self.max_issues:
                self.issues.append(issue)

    # --- called by anyone
    def cancel(self) -> None:
        self._cancel.set()

    def to_json(self, issues: bool = True) -> dict:
        with self._lock:
            pct = None
            if self.total:
                pct = round(100 * self.processed / self.total, 1)
            elif self.status == DONE:
                pct = 100.0
            out = {
                "id": self.id,
                "kind": self.kind,
                "label": self.label,
                "status": self.status,
                "finished": self.status in FINISHED,
                "total": self.total,
                "processed": self.processed,
                "percent": pct,
                "counts": dict(self.counts),
                "issue_count": self.issue_count,
                "message": self.message,
                "created_at": self.created_at.isoformat(timespec="seconds"),
                "finished_at": self.finished_at.isoformat(timespec="seconds")
                if self.finished_at
                else None,
            }
            if issues:
                out["issues"] = list(self.issues)
                out["issues_truncated"] = self.issue_count > len(self.issues)
            return out


class JobRunner:
    """Runs each job on its own daemon thread; keeps the most recent `keep` jobs."""

    def __init__(self, keep: int = 50, synchronous: bool = False) -> None:
        self._jobs: OrderedDict[str, Job] = OrderedDict()
        self._lock = threading.Lock()
        self._keep = keep
        self.synchronous = synchronous  # tests: run inline instead of on a thread

    def submit(self, kind: str, fn: Callable[[Job], Any], label: str = "") -> Job:
        job = Job(kind=kind, label=label)
        with self._lock:
            self._jobs[job.id] = job
            while len(self._jobs) > self._keep:
                oldest = next(iter(self._jobs.values()))
                if oldest.status not in FINISHED:
                    break
                self._jobs.popitem(last=False)
        if self.synchronous:
            self._run(job, fn)
        else:
            threading.Thread(
                target=self._run, args=(job, fn), name=f"job-{job.id}", daemon=True
            ).start()
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def recent(self, kind: str | None = None) -> list[Job]:
        with self._lock:
            jobs = [j for j in self._jobs.values() if kind is None or j.kind == kind]
        return list(reversed(jobs))

    @staticmethod
    def _run(job: Job, fn: Callable[[Job], Any]) -> None:
        job.status = RUNNING
        log.info("Job %s (%s) started: %s", job.id, job.kind, job.label)
        try:
            # Its own thread, so its own root in the trace: lines are tagged [job <id>].
            with trace.span("job", tag=f"job {job.id}", kind=job.kind, label=job.label):
                job.result = fn(job)
            job.status = CANCELLED if job.cancelled else DONE
        except Exception as exc:  # report, never crash the server
            log.exception("Job %s (%s) failed", job.id, job.kind)
            job.status = FAILED
            job.message = job.message or f"Stopped by an error: {exc}"
        finally:
            job.finished_at = datetime.now()
        log.info("Job %s (%s) %s: %s %s", job.id, job.kind, job.status, job.counts, job.message)
