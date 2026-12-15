"""A small scheduler for Glidepath's recurring jobs.

Each job runs once a day at a configured TIME_ZONE time, optionally only inside a
window of dates. Jobs run one at a time, each as its own
``python manage.py <command>`` child process with a time limit: a job that
fails, hangs (for example on a stuck NFS mount), or crashes is logged and
reported, and the loop carries on with the next job.
A job that is due while the scheduler is down is not caught up on restart.
"""
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Callable, Optional

from django.conf import settings
from django.utils import timezone

from glidepath_app.management.commands import capture_year_end_values

# Under glidepath_app, so the LOGGING setting's console handler prints it once.
logger = logging.getLogger(__name__)

PUSH_TIMEOUT_SECONDS = 5
# After SIGTERM, how long the scheduler waits for a running job to finish
# before it kills the job. Keep it below the container's stop timeout
# (stop_grace_period: 60s).
STOP_GRACE_SECONDS = 45
# How long to wait for a killed job to exit before giving up on it.
KILL_WAIT_SECONDS = 10
POLL_SECONDS = 1.0


@dataclass
class Job:
    name: str                 # also the env suffix, e.g. BACKUP_DB
    command: str
    at: Optional[dtime]       # None disables the job
    args: tuple = ()
    window: Optional[Callable[[date], bool]] = None
    timeout: float = 3600     # seconds before the job is killed
    last_run: Optional[date] = field(default=None, repr=False)

    def active_on(self, day: date) -> bool:
        return self.window is None or self.window(day)

    def argv(self) -> list:
        return [sys.executable, str(Path(settings.BASE_DIR) / "manage.py"),
                self.command, *self.args]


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


def _year_end_window(day: date) -> bool:
    # capture_year_end_values records the upload closest to midnight on
    # January 1 and never overwrites. Starting on January 8 gives
    # early-January uploads a week to arrive. Until the last day it waits for
    # an upload within 7 days of the year end; on January 21 it records the
    # best one it has.
    return (day.month == 1
            and capture_year_end_values.WINDOW_FIRST_DAY <= day.day
            <= capture_year_end_values.WINDOW_LAST_DAY)


JOB_DEFAULTS = [
    # name, command, default time, args, window, default timeout (seconds)
    ("BACKUP_DB", "backup_db", "02:30", (), None, 1800),
    ("CLEARSESSIONS", "clearsessions", "03:00", (), None, 600),
    ("CAPTURE_YEAR_END_VALUES", "capture_year_end_values", "03:00", (), _year_end_window, 600),
    ("REFRESH_FUND_PRICES", "refresh_fund_prices", "03:00", (), None, 900),
]


def parse_timeout(raw: str) -> float:
    try:
        value = int(raw.strip())
    except ValueError:
        raise ValueError(f"expected a whole number of seconds, got {raw!r}")
    if value < 1:
        raise ValueError(f"must be at least 1 second, got {value}")
    return value


def build_jobs(environ=None) -> list:
    """Build the job list from ``GLIDEPATH_SCHEDULE_<NAME>`` and
    ``GLIDEPATH_JOB_TIMEOUT_<NAME>`` variables.

    A schedule value is ``HH:MM`` in Django's TIME_ZONE, ``off`` to disable the
    job, or empty for the default. A timeout is whole seconds, or empty for the
    default.
    """
    environ = os.environ if environ is None else environ
    jobs = []
    for name, command, default, args, window, default_timeout in JOB_DEFAULTS:
        var = f"GLIDEPATH_SCHEDULE_{name}"
        raw = environ.get(var, "").strip() or default
        if raw.lower() in ("off", "disabled", "false"):
            at = None
        else:
            try:
                at = parse_time(raw)
            except ValueError as exc:
                raise ValueError(f"{var}: {exc}")
        timeout_var = f"GLIDEPATH_JOB_TIMEOUT_{name}"
        raw_timeout = environ.get(timeout_var, "").strip()
        try:
            timeout = parse_timeout(raw_timeout) if raw_timeout else default_timeout
        except ValueError as exc:
            raise ValueError(f"{timeout_var}: {exc}")
        jobs.append(Job(name, command, at, args, window, timeout))
    return jobs


def push_url(url: str, ok: bool, message: str) -> str:
    """``url`` with its ``status`` and ``msg`` query parameters set.

    Uptime Kuma shows push URLs as ``.../api/push/TOKEN?status=up&msg=OK&ping=``.
    Appending a second ``status`` would reach Kuma as a list and read as down,
    so existing ``status``/``msg`` values are replaced in place (duplicates
    dropped) and other parameters such as ``ping`` are kept.
    """
    parts = urllib.parse.urlsplit(url)
    wanted = {"status": "up" if ok else "down", "msg": message[:200] or "OK"}
    query, seen = [], set()
    for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
        if key in wanted:
            if key in seen:
                continue
            seen.add(key)
            value = wanted[key]
        query.append((key, value))
    query += [(key, value) for key, value in wanted.items() if key not in seen]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def push_status(job_name: str, ok: bool, message: str, environ=None, opener=None) -> None:
    """Report the outcome to ``GLIDEPATH_JOB_PUSH_URL_<NAME>`` if it is set.

    Never raises: a failed push is logged and ignored.
    """
    environ = os.environ if environ is None else environ
    url = environ.get(f"GLIDEPATH_JOB_PUSH_URL_{job_name}", "").strip()
    if not url:
        return
    opener = opener or urllib.request.urlopen
    try:
        with opener(push_url(url, ok, message), timeout=PUSH_TIMEOUT_SECONDS) as resp:
            resp.read(1)
    except Exception as exc:  # network, DNS, HTTP error, bad URL: all non-fatal
        # Do not log the URL: Kuma push URLs carry a secret token.
        logger.warning("Push for job %s failed: %s", job_name, type(exc).__name__)


# A traceback's last line: a dotted class name, then ":" or the end of the line.
_EXCEPTION_LINE = re.compile(
    r"^((?:[A-Za-z_][A-Za-z0-9_]*\.)*[A-Za-z0-9_]*?"
    r"(?:Error|Exception|Exit|Interrupt|DoesNotExist|MultipleObjectsReturned"
    r"|InvalidOperation|InvalidToken|TimeoutExpired))(?::|$)")


def _exception_class(output: str) -> str:
    """The exception class name on the last line of ``output``, or "".

    Only the class name is returned: exception text can carry user data, and
    the result goes to the push monitor.
    """
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    match = _EXCEPTION_LINE.match(lines[-1]) if lines else None
    return match.group(1).rsplit(".", 1)[-1] if match else ""


def _kill(proc) -> bool:
    """SIGKILL ``proc``; return False if it still hasn't exited after
    KILL_WAIT_SECONDS (for example, stuck in uninterruptible NFS I/O)."""
    proc.kill()
    try:
        proc.wait(timeout=KILL_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        return False
    return True


def run_job(job: Job, environ=None, push=push_status, stop: threading.Event = None,
            grace: float = None) -> bool:
    """Run one job as a child process; return True on success.

    The job fails if it exits non-zero, can't start, or runs past
    ``job.timeout`` (it is then killed). When ``stop`` is set while the job
    runs, the child is not signaled: Django management commands have no
    SIGTERM handler, so SIGTERM would end a backup at once. The job gets up to
    ``grace`` seconds to finish on its own and is killed after that.
    """
    grace = STOP_GRACE_SECONDS if grace is None else grace
    logger.info("Job %s started", job.name)
    started = time.monotonic()
    outs, errs = [], []
    # ``message`` goes to the push monitor: a fixed category plus at most an
    # exception class name, never exception text or job output. ``detail``
    # adds numbers (seconds, exit codes) for the container log only.
    ok, message, detail = False, "", ""
    try:
        proc = subprocess.Popen(
            job.argv(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, cwd=str(settings.BASE_DIR), text=True,
            errors="replace")
    except OSError as exc:
        message = f"start failed ({type(exc).__name__})"
        detail = message
    else:
        deadline = started + job.timeout
        stop_seen_at = None
        while True:
            try:
                out, err = proc.communicate(timeout=POLL_SECONDS)
                outs.append(out or "")
                errs.append(err or "")
                break
            except subprocess.TimeoutExpired:
                pass
            now = time.monotonic()
            if stop is not None and stop.is_set() and stop_seen_at is None:
                logger.info("Job %s: stop requested; waiting up to %ds for it "
                            "to finish.", job.name, grace)
                stop_seen_at = now
            reason = category = None
            if now >= deadline:
                reason, category = f"timed out after {job.timeout:.0f}s", "timeout"
            elif stop_seen_at is not None and now - stop_seen_at >= grace:
                reason = f"still running {grace:.0f}s after the stop request"
                category = "stopped"
            if reason:
                message = category
                detail = f"{reason}; killed"
                if not _kill(proc):
                    detail += " (did not exit; abandoned)"
                    logger.error("Job %s did not exit after SIGKILL; moving on.", job.name)
                else:
                    try:
                        out, err = proc.communicate(timeout=KILL_WAIT_SECONDS)
                        outs.append(out or "")
                        errs.append(err or "")
                    except subprocess.TimeoutExpired:
                        pass
                break
        if not message:
            if proc.returncode == 0:
                ok, message = True, "OK"
            elif proc.returncode < 0:
                message = "signal"
                detail = f"ended by signal {-proc.returncode}"
            else:
                # Take only the exception class name from the last line of
                # stderr, never its text or stdout: they can hold user data
                # that must not reach the push monitor.
                name = _exception_class("".join(errs))
                message = "failed" + (f" ({name})" if name else "")
                detail = f"exit code {proc.returncode}"
    elapsed = time.monotonic() - started
    for label, parts in (("output", outs), ("error output", errs)):
        text = "".join(parts).strip()
        if text:
            logger.info("Job %s %s:\n%s", job.name, label, text)
    if ok:
        logger.info("Job %s succeeded in %.1fs", job.name, elapsed)
    else:
        logger.error("Job %s failed after %.1fs: %s", job.name, elapsed,
                     detail or message)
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
             clock=local_now, runner=None) -> None:
    if runner is None:
        def runner(job):
            return run_job(job, stop=stop)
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
