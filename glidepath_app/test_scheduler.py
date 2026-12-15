import logging
import signal
import sys
import threading
import urllib.parse
from datetime import date, datetime, time
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from glidepath_app import scheduler
from glidepath_app.scheduler import Job


def at(h, m=0, day=(2026, 12, 14)):
    return datetime(*day, h, m)


class BuildJobsTests(SimpleTestCase):
    def test_defaults_and_overrides(self):
        jobs = {j.name: j for j in scheduler.build_jobs({
            "GLIDEPATH_SCHEDULE_BACKUP_DB": "01:15",
            "GLIDEPATH_SCHEDULE_CLEARSESSIONS": "off",
        })}
        self.assertEqual(jobs["BACKUP_DB"].at, time(1, 15))
        self.assertIsNone(jobs["CLEARSESSIONS"].at)
        self.assertEqual(jobs["REFRESH_FUND_PRICES"].at, time(3, 0))
        self.assertEqual(len(jobs), 4)

    def test_bad_time_names_variable(self):
        with self.assertRaisesMessage(ValueError, "GLIDEPATH_SCHEDULE_BACKUP_DB"):
            scheduler.build_jobs({"GLIDEPATH_SCHEDULE_BACKUP_DB": "25:99"})

    def test_year_end_window_is_feb_1_to_14(self):
        # The capture counts uploads through January 31 and never overwrites,
        # so it must not run before January is over.
        job = {j.name: j for j in scheduler.build_jobs({})}["CAPTURE_YEAR_END_VALUES"]
        self.assertTrue(job.active_on(date(2027, 2, 1)))
        self.assertTrue(job.active_on(date(2027, 2, 14)))
        self.assertFalse(job.active_on(date(2027, 1, 2)))
        self.assertFalse(job.active_on(date(2027, 1, 31)))
        self.assertFalse(job.active_on(date(2027, 2, 15)))
        self.assertFalse(job.active_on(date(2026, 12, 20)))

    def test_timeouts_default_and_override(self):
        jobs = {j.name: j for j in scheduler.build_jobs({
            "GLIDEPATH_JOB_TIMEOUT_BACKUP_DB": "120"})}
        self.assertEqual(jobs["BACKUP_DB"].timeout, 120)
        self.assertEqual(jobs["REFRESH_FUND_PRICES"].timeout, 900)

    def test_bad_timeout_names_variable(self):
        for raw in ("abc", "0", "-5"):
            with self.assertRaisesMessage(ValueError, "GLIDEPATH_JOB_TIMEOUT_CLEARSESSIONS"):
                scheduler.build_jobs({"GLIDEPATH_JOB_TIMEOUT_CLEARSESSIONS": raw})


class DueTests(SimpleTestCase):
    def test_due_once_per_day_after_time(self):
        job = Job("X", "x", time(2, 30))
        self.assertEqual(scheduler.due_jobs([job], at(2, 29)), [])
        self.assertEqual(scheduler.due_jobs([job], at(2, 30)), [job])
        job.last_run = date(2026, 12, 14)
        self.assertEqual(scheduler.due_jobs([job], at(23, 0)), [])
        self.assertEqual(scheduler.due_jobs([job], at(3, 0, (2026, 12, 15))), [job])

    def test_disabled_job_never_due(self):
        self.assertEqual(scheduler.due_jobs([Job("X", "x", None)], at(12)), [])

    def test_startup_skips_runs_already_past(self):
        past, future = Job("A", "a", time(2, 0)), Job("B", "b", time(23, 0))
        scheduler.mark_missed([past, future], at(10))
        self.assertEqual(scheduler.due_jobs([past, future], at(10)), [])
        self.assertEqual(scheduler.due_jobs([past, future], at(23, 1)), [future])


class LoopTests(SimpleTestCase):
    def test_failing_job_does_not_stop_others_or_loop(self):
        a, b = Job("A", "a", time(2, 0)), Job("B", "b", time(2, 0))
        clock_values = iter([at(1), at(2, 5), at(2, 6), at(2, 7)])
        stop = threading.Event()
        ran = []

        def runner(job):
            ran.append(job.name)
            if job.name == "A":
                raise RuntimeError("boom")

        calls = {"n": 0}

        def clock():
            calls["n"] += 1
            if calls["n"] > 3:
                stop.set()
            return next(clock_values)

        with self.assertLogs("glidepath_app.scheduler", level=logging.ERROR):
            scheduler.run_loop([a, b], stop, tick=0, clock=clock, runner=runner)
        self.assertEqual(ran, ["A", "B"])  # each ran exactly once that day


class ScriptJob(Job):
    """A job whose child process runs a Python snippet instead of manage.py."""

    def __init__(self, code, timeout=30):
        super().__init__("BACKUP_DB", "backup_db", time(2), timeout=timeout)
        self.code = code

    def argv(self):
        return [sys.executable, "-c", self.code]


class RunJobTests(SimpleTestCase):
    def test_success_pushes_up(self):
        push = mock.Mock()
        with self.assertLogs("glidepath_app.scheduler", level=logging.INFO) as logs:
            self.assertTrue(scheduler.run_job(ScriptJob("print('hello')"), push=push))
        push.assert_called_once_with("BACKUP_DB", True, "OK", None)
        self.assertIn("hello", "\n".join(logs.output))

    def test_failure_is_contained_and_pushes_down_with_last_line(self):
        push = mock.Mock()
        code = "import sys; print('working'); sys.stderr.write('CommandError: disk full\\n'); sys.exit(1)"
        with self.assertLogs("glidepath_app.scheduler", level=logging.ERROR):
            self.assertFalse(scheduler.run_job(ScriptJob(code), push=push))
        name, ok, message, _ = push.call_args.args
        self.assertFalse(ok)
        self.assertEqual(message, "exit code 1: CommandError: disk full")

    def test_hung_job_is_killed_at_timeout_and_reported(self):
        push = mock.Mock()
        with self.assertLogs("glidepath_app.scheduler", level=logging.ERROR):
            ok = scheduler.run_job(ScriptJob("import time; time.sleep(60)", timeout=1), push=push)
        self.assertFalse(ok)
        _, ok, message, _ = push.call_args.args
        self.assertFalse(ok)
        self.assertIn("timed out after 1s", message)

    def test_job_that_cannot_start_is_a_failure(self):
        job = ScriptJob("")
        job.argv = lambda: ["/nonexistent/python"]
        push = mock.Mock()
        with self.assertLogs("glidepath_app.scheduler", level=logging.ERROR):
            self.assertFalse(scheduler.run_job(job, push=push))
        self.assertIn("could not start", push.call_args.args[2])

    def test_stop_forwards_sigterm_to_running_job(self):
        stop = threading.Event()
        stop.set()  # as if SIGTERM arrived while the job runs
        code = ("import signal, sys, time\n"
                "signal.signal(signal.SIGTERM, lambda *a: (print('got term'), sys.exit(0)))\n"
                "print('ready', flush=True)\n"
                "time.sleep(60)\n")
        push = mock.Mock()
        with self.assertLogs("glidepath_app.scheduler", level=logging.INFO) as logs:
            ok = scheduler.run_job(ScriptJob(code), push=push, stop=stop, grace=10)
        self.assertTrue(ok)  # the job handled SIGTERM and exited cleanly
        self.assertIn("got term", "\n".join(logs.output))

    def test_job_ignoring_sigterm_is_killed_after_grace(self):
        stop = threading.Event()
        stop.set()
        code = ("import signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "time.sleep(60)\n")
        push = mock.Mock()
        with self.assertLogs("glidepath_app.scheduler", level=logging.ERROR):
            ok = scheduler.run_job(ScriptJob(code), push=push, stop=stop, grace=1)
        self.assertFalse(ok)
        self.assertIn("after SIGTERM; killed", push.call_args.args[2])

    def test_real_manage_py_command_runs(self):
        push = mock.Mock()
        with self.assertLogs("glidepath_app.scheduler", level=logging.INFO):
            ok = scheduler.run_job(Job("CHECK", "check", time(2), timeout=120), push=push)
        self.assertTrue(ok, push.call_args)


class RunSchedulerCommandTests(SimpleTestCase):
    def test_logs_once_through_settings_logging(self):
        root = logging.getLogger()
        before = list(root.handlers)
        old_term, old_int = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
        self.addCleanup(signal.signal, signal.SIGTERM, old_term)
        self.addCleanup(signal.signal, signal.SIGINT, old_int)
        with mock.patch.object(scheduler, "run_loop"), \
                self.assertLogs("glidepath_app.scheduler", level=logging.INFO):
            call_command("run_scheduler", stdout=StringIO())
        # No root handler added, so glidepath_app lines print once.
        self.assertEqual(root.handlers, before)
        self.assertTrue(scheduler.logger.name.startswith("glidepath_app."))


class RefreshFundPricesExitTests(SimpleTestCase):
    def result(self, updated, not_updated):
        return {"updated": updated, "updated_funds": [], "unmatched_scraped": [],
                "not_updated": not_updated, "scraped_count": 0}

    def test_active_funds_but_none_updated_is_a_failure(self):
        with mock.patch(
                "glidepath_app.management.commands.refresh_fund_prices.refresh_virtual_fund_prices",
                return_value=self.result(0, ["Fund A", "Fund B"])):
            with self.assertRaisesMessage(CommandError, "examplepro"):
                call_command("refresh_fund_prices", provider="examplepro",
                             stdout=StringIO(), stderr=StringIO())

    def test_partial_update_and_no_active_funds_succeed(self):
        target = "glidepath_app.management.commands.refresh_fund_prices.refresh_virtual_fund_prices"
        for result in (self.result(1, ["Fund B"]), self.result(0, [])):
            with mock.patch(target, return_value=result):
                call_command("refresh_fund_prices", provider="examplepro",
                             stdout=StringIO(), stderr=StringIO())


class PushTests(SimpleTestCase):
    def fake_opener(self, record):
        class Resp:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def read(s, n): return b""
        def opener(url, timeout):
            record.append((url, timeout))
            return Resp()
        return opener

    def test_no_url_means_no_request(self):
        rec = []
        scheduler.push_status("BACKUP_DB", True, "OK", environ={}, opener=self.fake_opener(rec))
        self.assertEqual(rec, [])

    def test_up_and_down_urls(self):
        env = {"GLIDEPATH_JOB_PUSH_URL_BACKUP_DB": "https://kuma.example.com/api/push/tok"}
        rec = []
        op = self.fake_opener(rec)
        scheduler.push_status("BACKUP_DB", True, "OK", env, op)
        scheduler.push_status("BACKUP_DB", False, "Command Error: a b", env, op)
        self.assertEqual(rec[0][0], "https://kuma.example.com/api/push/tok?status=up&msg=OK")
        self.assertIn("status=down&msg=Command+Error%3A+a+b", rec[1][0])
        self.assertEqual(rec[0][1], scheduler.PUSH_TIMEOUT_SECONDS)

    def test_existing_query_string_is_extended(self):
        env = {"GLIDEPATH_JOB_PUSH_URL_X": "https://k.example.com/p?token=1"}
        rec = []
        scheduler.push_status("X", True, "OK", env, self.fake_opener(rec))
        self.assertEqual(rec[0][0], "https://k.example.com/p?token=1&status=up&msg=OK")

    def test_kuma_url_with_status_and_msg_is_replaced_not_duplicated(self):
        # The URL as Uptime Kuma shows it on a Push monitor.
        env = {"GLIDEPATH_JOB_PUSH_URL_X":
               "https://kuma.example.com/api/push/AbC123?status=up&msg=OK&ping="}
        rec = []
        scheduler.push_status("X", False, "exit code 1: disk full", env, self.fake_opener(rec))
        parts = urllib.parse.urlsplit(rec[0][0])
        self.assertEqual(parts.path, "/api/push/AbC123")
        query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        self.assertEqual(query, [("status", "down"), ("msg", "exit code 1: disk full"),
                                 ("ping", "")])

    def test_duplicate_status_in_configured_url_collapses_to_one(self):
        url = scheduler.push_url("https://k.example.com/p?status=up&status=down", True, "OK")
        self.assertEqual(url, "https://k.example.com/p?status=up&msg=OK")

    def test_push_failure_is_logged_not_raised_and_hides_url(self):
        env = {"GLIDEPATH_JOB_PUSH_URL_X": "https://k.example.com/secret-token"}
        def boom(url, timeout):
            raise OSError("down " + url)
        with self.assertLogs("glidepath_app.scheduler", level=logging.WARNING) as logs:
            scheduler.push_status("X", False, "err", env, boom)
        self.assertNotIn("secret-token", "\n".join(logs.output))
