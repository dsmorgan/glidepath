"""A small in-process scheduler for Glidepath's recurring jobs.

Each job runs once a day at a configured TIME_ZONE time, optionally only inside a
window of dates. Jobs run one at a time on the loop thread, and each runs
isolated: an exception is logged and reported, then the loop carries on.
A job that is due while the scheduler is down is not caught up on restart.
"""
import logging
import os
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime
from io import StringIO
from typing import Callable, Optional

from django.core.management import call_command
from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

logger = logging.getLogger("glidepath.scheduler")

PUSH_TIMEOUT_SECONDS = 5


@dataclass
class Job:
    name: str                 # also the env suffix, e.g. BACKUP_DB
    command: str
    at: Optional[dtime]       # None disables the job
    args: tuple = ()
    window: Optional[Callable[[date], bool]] = None
    last_run: Optional[date] = field(default=None, repr=False)

    def active_on(self, day: date) -> bool:
        return self.window is None or self.window(day)


def local_now() -> datetime:
    """Naive current time in Django's TIME_ZONE (works with USE_TZ on or off).

    Django sets the process TZ from settings.TIME_ZONE at startup, so
    ``datetime.now()`` is already in that zone when USE_TZ is False.
    """
    if settings.USE_TZ:
        return timezone.localtime().replace(tzinfo=None)
    return datetime.now()


def parse_time(raw: str) -> dtime:
    try:
        return datetime.strptime(raw.strip(), "%H:%M").time()
    except ValueError:
        raise ValueError(f"expected HH:MM (24-hour), got {raw!r}")


def _january_window(day: date) -> bool:
    # capture_year_end_values never overwrites, so daily runs Jan 2-15 are safe
    # and give a retry if the first run fails.
    return day.month == 1 and 2 <= day.day <= 15


JOB_DEFAULTS = [
    # name, command, default time, args, window
    ("BACKUP_DB", "backup_db", "02:30", (), None),
    ("CLEARSESSIONS", "clearsessions", "03:00", (), None),
    ("CAPTURE_YEAR_END_VALUES", "capture_year_end_values", "03:00", (), _january_window),
    ("REFRESH_FUND_PRICES", "refresh_fund_prices", "03:00", (), None),
]


def build_jobs(environ=None) -> list:
    """Build the job list from ``GLIDEPATH_SCHEDULE_<NAME>`` variables.

    A value is ``HH:MM`` in the container's TIME_ZONE time, ``off`` to disable the
    job, or empty for the default.
    """
    environ = os.environ if environ is None else environ
    jobs = []
    for name, command, default, args, window in JOB_DEFAULTS:
        var = f"GLIDEPATH_SCHEDULE_{name}"
        raw = environ.get(var, "").strip() or default
        if raw.lower() in ("off", "disabled", "false"):
            at = None
        else:
            try:
                at = parse_time(raw)
            except ValueError as exc:
                raise ValueError(f"{var}: {exc}")
        jobs.append(Job(name, command, at, args, window))
    return jobs


def push_status(job_name: str, ok: bool, message: str, environ=None, opener=None) -> None:
    """Report the outcome to ``GLIDEPATH_JOB_PUSH_URL_<NAME>`` if it is set.

    Never raises: a failed push is logged and ignored.
    """
    environ = os.environ if environ is None else environ
    url = environ.get(f"GLIDEPATH_JOB_PUSH_URL_{job_name}", "").strip()
    if not url:
        return
    params = urllib.parse.urlencode(
        {"status": "up" if ok else "down", "msg": message[:200] or "OK"})
    sep = "&" if "?" in url else "?"
    opener = opener or urllib.request.urlopen
    try:
        with opener(f"{url}{sep}{params}", timeout=PUSH_TIMEOUT_SECONDS) as resp:
            resp.read(1)
    except Exception as exc:  # network, DNS, HTTP error, bad URL: all non-fatal
        # Do not log the URL: Kuma push URLs carry a secret token.
        logger.warning("Push for job %s failed: %s", job_name, type(exc).__name__)


def run_job(job: Job, environ=None, push=push_status) -> bool:
    """Run one job in isolation; return True on success."""
    logger.info("Job %s started", job.name)
    started = time.monotonic()
    out = StringIO()
    ok, message = True, "OK"
    try:
        call_command(job.command, *job.args, stdout=out, stderr=out)
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt,)):
            raise
        ok = False
        message = f"{type(exc).__name__}: {exc}"
        logger.exception("Job %s failed", job.name)
    finally:
        close_old_connections()
    elapsed = time.monotonic() - started
    output = out.getvalue().strip()
    if output:
        logger.info("Job %s output:\n%s", job.name, output)
    if ok:
        logger.info("Job %s succeeded in %.1fs", job.name, elapsed)
    else:
        logger.error("Job %s failed after %.1fs: %s", job.name, elapsed, message)
    push(job.name, ok, message, environ)
    return ok


def due_jobs(jobs, now: datetime) -> list:
    today = now.date()
    return [j for j in jobs
            if j.at is not None and j.active_on(today)
            and j.last_run != today and now.time() >= j.at]


def mark_missed(jobs, now: datetime) -> None:
    """At startup, skip today's runs whose time has already passed."""
    for job in jobs:
        if job.at is not None and now.time() >= job.at:
            job.last_run = now.date()


def run_loop(jobs, stop: threading.Event, tick: float = 15.0,
             clock=local_now, runner=run_job) -> None:
    mark_missed(jobs, clock())
    while not stop.is_set():
        now = clock()
        for job in due_jobs(jobs, now):
            if stop.is_set():
                return
            job.last_run = now.date()
            try:
                runner(job)
            except Exception:  # runner already isolates; belt and braces
                logger.exception("Scheduler error around job %s", job.name)
        stop.wait(tick)
