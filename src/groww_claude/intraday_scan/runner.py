"""`intraday-scan run`: waits for the right times by itself, on trading days only.

It knows nothing about single scans: each `Scan` says when it wants to run. A failure is
shown and tried again later, and never stops the other scans.
"""

from __future__ import annotations

import logging
import time as _time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from ..scanner.calendar import TradingCalendar
from .base import Scan, ScanContext, ScanReport

log = logging.getLogger(__name__)

WARM_UP = time(8, 45)
ONE_MINUTE = timedelta(minutes=1)
FIRST_RETRY, LONGEST_RETRY = timedelta(minutes=1), timedelta(minutes=15)
NAP = 20.0  # seconds; short, so that a computer waking from sleep catches up at once


@dataclass
class Job:
    name: str
    due: datetime
    until: datetime  # not started after this
    work: Callable[[], None]
    every: timedelta | None = None
    failures: int = 0

    def __post_init__(self) -> None:
        self.first = self.due


def next_round(job: Job, started: datetime, now: datetime) -> datetime:
    """The round after the one that started at `started`. If a slow round missed several,
    only the newest of them. Retries don't move the later rounds."""
    done = (started - job.first) // job.every
    return job.first + max(done + 1, (now - job.first) // job.every) * job.every


def retry_after(failures: int) -> timedelta:
    return min(FIRST_RETRY * 2 ** min(failures - 1, 10), LONGEST_RETRY)


class Runner:
    def __init__(
        self,
        scans: Iterable[type[Scan]],
        calendar: Callable[[date], TradingCalendar],
        context: Callable[[date, TradingCalendar], ScanContext],
        publish: Callable[[Scan, ScanReport], None],
        clock: Callable[[], datetime],
        say: Callable[[str], None],
        sleep: Callable[[float], None] = _time.sleep,
    ) -> None:
        self.scans = [s for s in scans if s.first_run]
        self.calendar, self.context, self.publish = calendar, context, publish
        self.clock, self.say, self.sleep = clock, say, sleep

    def run(self, days: int | None = None) -> None:
        """Until stopped, or for this many sessions."""
        day = self.clock().date()
        while days is None or days > 0:
            self._wait(datetime.combine(day, WARM_UP))
            day = max(day, self.clock().date())  # the computer may have slept for days
            cal = self._until_it_works("Trading calendar", lambda d=day: self.calendar(d))
            if cal.is_trading_day(day):
                ctx = self._until_it_works("Setup", lambda d=day, c=cal: self.context(d, c))
                self.say(f"Session {day:%a %d %b %Y}")
                self.run_jobs(self.jobs(ctx))
                if days is not None:
                    days -= 1
            day = cal.next(day)
            if days is None or days > 0:
                self.say(f"Next session {day:%a %d %b %Y}. Waiting until {WARM_UP:%H:%M}")

    def jobs(self, ctx: ScanContext) -> list[Job]:
        def at(t: time) -> datetime:
            return datetime.combine(ctx.session, t)

        out = []
        for cls in self.scans:
            scan = cls()
            if cls.warm_up is not Scan.warm_up:
                out.append(
                    Job(
                        f"{cls.name} preparation",
                        at(WARM_UP),
                        at(cls.first_run) - ONE_MINUTE,
                        lambda s=scan: s.warm_up(ctx),
                    )
                )
            out.append(
                Job(
                    cls.name,
                    at(cls.first_run),
                    at(cls.last_run),
                    lambda s=scan: self.publish(s, s.run(ctx)),
                    cls.every,
                )
            )
        return out

    def run_jobs(self, jobs: list[Job]) -> None:
        while jobs:
            job = min(jobs, key=lambda j: j.due)
            self._wait(job.due)
            if self.clock() > job.until + ONE_MINUTE:
                if job.failures or job.due == job.first:
                    log.warning("%s: too late for today", job.name)
                    self.say(f"{job.name}: too late for today")
                jobs.remove(job)
                continue
            started = self.clock()
            try:
                job.work()
            except Exception as exc:  # noqa: BLE001 - one bad round must not end the day
                job.failures += 1
                log.exception("%s failed", job.name)
                job.due = self.clock() + retry_after(job.failures)
                again = job.due <= job.until
                self.say(
                    f"{job.name} FAILED: {exc}\n"
                    + (f"Trying again at {job.due:%H:%M}" if again else "Giving up for today")
                )
                if not again:
                    jobs.remove(job)
                continue
            job.failures = 0
            if job.every is None:
                jobs.remove(job)
                continue
            job.due = next_round(job, started, self.clock())
            if job.due > job.until:
                jobs.remove(job)

    def _until_it_works(self, name: str, make: Callable):
        failures = 0
        while True:
            try:
                return make()
            except Exception as exc:  # noqa: BLE001 - e.g. no internet after waking up
                failures += 1
                log.exception("%s failed", name)
                wait = retry_after(failures)
                self.say(f"{name} FAILED: {exc}\nTrying again at {self.clock() + wait:%H:%M}")
                self._wait(self.clock() + wait)

    def _wait(self, until: datetime) -> None:
        while (left := (until - self.clock()).total_seconds()) > 0:
            self.sleep(min(left, NAP))
