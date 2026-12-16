import logging
import signal
import sys
import threading
import urllib.parse
from datetime import date, datetime, time
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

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

    def test_year_end_window_is_jan_8_to_21(self):
        # The capture picks the upload closest to Jan 1 and never overwrites,
        # so the first run waits a week for early-January uploads.
        job = {j.name: j for j in scheduler.build_jobs({})}["CAPTURE_YEAR_END_VALUES"]
        self.assertTrue(job.active_on(date(2027, 1, 8)))
        self.assertTrue(job.active_on(date(2027, 1, 21)))
        self.assertFalse(job.active_on(date(2027, 1, 7)))
        self.assertFalse(job.active_on(date(2027, 1, 22)))
        self.assertFalse(job.active_on(date(2027, 2, 1)))
        self.assertFalse(job.active_on(date(2026, 12, 31)))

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

    def test_failure_is_contained_and_pushes_down_with_class_name(self):
        push = mock.Mock()
        code = "import sys; print('working'); sys.stderr.write('CommandError: disk full\\n'); sys.exit(1)"
        with self.assertLogs("glidepath_app.scheduler", level=logging.ERROR):
            self.assertFalse(scheduler.run_job(ScriptJob(code), push=push))
        name, ok, message, _ = push.call_args.args
        self.assertFalse(ok)
        self.assertEqual(message, "failed (CommandError)")

    def test_push_message_never_uses_stdout(self):
        # stdout can carry user data; only stderr feeds the push message.
        push = mock.Mock()
        code = "import sys; print('capuser ACCT-98765'); sys.exit(1)"
        with self.assertLogs("glidepath_app.scheduler", level=logging.ERROR):
            self.assertFalse(scheduler.run_job(ScriptJob(code), push=push))
        self.assertEqual(push.call_args.args[2], "failed")

    def test_hung_job_is_killed_at_timeout_and_reported(self):
        push = mock.Mock()
        with self.assertLogs("glidepath_app.scheduler", level=logging.ERROR):
            ok = scheduler.run_job(ScriptJob("import time; time.sleep(60)", timeout=1), push=push)
        self.assertFalse(ok)
        _, ok, message, _ = push.call_args.args
        self.assertFalse(ok)
        self.assertEqual(message, "timeout")

    def test_job_that_cannot_start_is_a_failure(self):
        job = ScriptJob("")
        job.argv = lambda: ["/nonexistent/python"]
        push = mock.Mock()
        with self.assertLogs("glidepath_app.scheduler", level=logging.ERROR):
            self.assertFalse(scheduler.run_job(job, push=push))
        self.assertEqual(push.call_args.args[2], "start failed (FileNotFoundError)")

    def test_stop_lets_running_job_finish_without_signaling_it(self):
        stop = threading.Event()
        stop.set()  # as if SIGTERM reached the scheduler while the job runs
        # Exits 1 if it gets SIGTERM; otherwise finishes after 2 s.
        code = ("import signal, sys, time\n"
                "signal.signal(signal.SIGTERM, lambda *a: sys.exit(1))\n"
                "time.sleep(2)\n"
                "print('finished')\n")
        push = mock.Mock()
        with self.assertLogs("glidepath_app.scheduler", level=logging.INFO) as logs:
            ok = scheduler.run_job(ScriptJob(code), push=push, stop=stop, grace=30)
        self.assertTrue(ok)
        output = "\n".join(logs.output)
        self.assertIn("finished", output)
        self.assertIn("waiting up to 30s", output)
        push.assert_called_once_with("BACKUP_DB", True, "OK", None)

    def test_job_still_running_after_grace_is_killed(self):
        stop = threading.Event()
        stop.set()
        push = mock.Mock()
        with self.assertLogs("glidepath_app.scheduler", level=logging.ERROR):
            ok = scheduler.run_job(ScriptJob("import time; time.sleep(60)"),
                                   push=push, stop=stop, grace=1)
        self.assertFalse(ok)
        self.assertEqual(push.call_args.args[2], "stopped")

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


CAPTURE = "glidepath_app.management.commands.capture_year_end_values"


class CaptureYearEndPickTests(TestCase):
    """capture_year_end_values takes the upload closest to midnight on Jan 1.

    Uploads are position exports valued on the upload day, so a late-January
    upload is not the December 31 value."""

    def setUp(self):
        from glidepath_app.models import User
        self.user = User.objects.create(username="capuser", email="capuser@example.com")

    def upload(self, when, value, account="A1", symbols=("VTI",)):
        from glidepath_app.models import AccountPosition, AccountUpload
        up = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                          upload_type="fidelity", filename="f.csv",
                                          entry_count=len(symbols))
        # upload_datetime is auto_now_add, so set it with update().
        AccountUpload.objects.filter(id=up.id).update(
            upload_datetime=timezone.make_aware(when),
            as_of=timezone.make_aware(when))
        for symbol in symbols:
            AccountPosition.objects.create(upload=up, account_number=account, symbol=symbol,
                                           description="", quantity="1", current_value=value)

    def capture(self, *args, today=date(2026, 3, 1)):
        """Run the command as if on ``today``; return (value, output, error)."""
        from glidepath_app.models import HistoricalValue
        out = StringIO()
        error = None
        with mock.patch(CAPTURE + "._today", return_value=today):
            try:
                call_command("capture_year_end_values", "--username", "capuser", *args,
                             stdout=out)
            except CommandError as exc:
                error = str(exc)
        entry = HistoricalValue.objects.filter(user=self.user, year=2025,
                                               account_number="A1", symbol="").first()
        return (entry.value if entry else None), out.getvalue(), error

    def test_december_only(self):
        self.upload(datetime(2025, 12, 29, 18, 0), "100")
        value, out, error = self.capture()
        self.assertEqual(value, Decimal("100.00"))
        self.assertIn("upload of 2025-12-29, 2.2 days", out)
        self.assertNotIn("may differ", out)
        self.assertIsNone(error)

    def test_january_only(self):
        self.upload(datetime(2026, 1, 3, 12, 0), "200")
        value, out, error = self.capture()
        self.assertEqual(value, Decimal("200.00"))
        self.assertIn("upload of 2026-01-03, 2.5 days", out)

    def test_both_december_closer(self):
        self.upload(datetime(2025, 12, 30, 12, 0), "100")   # 1.5 days before
        self.upload(datetime(2026, 1, 4, 12, 0), "200")     # 3.5 days after
        self.upload(datetime(2026, 1, 28, 12, 0), "300")    # newest, but far
        self.assertEqual(self.capture()[0], Decimal("100.00"))

    def test_both_january_closer(self):
        self.upload(datetime(2025, 12, 20, 12, 0), "100")   # 11.5 days before
        self.upload(datetime(2026, 1, 2, 9, 0), "200")      # 1.4 days after
        self.upload(datetime(2026, 1, 25, 9, 0), "300")
        value, out, error = self.capture()
        self.assertEqual(value, Decimal("200.00"))
        self.assertNotIn("may differ", out)
        self.assertIsNone(error)

    def test_far_upload_waits_before_last_day(self):
        self.upload(datetime(2025, 12, 15, 12, 0), "100")   # 16.5 days before
        for day in (8, 20):
            value, out, error = self.capture(today=date(2026, 1, day))
            self.assertIsNone(value)
            self.assertIsNone(error)
            self.assertIn("waiting for a closer upload", out)
            self.assertIn("1 waiting for a closer upload", out)

    def test_close_upload_recorded_before_last_day(self):
        self.upload(datetime(2025, 12, 30, 12, 0), "100")
        value, _, error = self.capture(today=date(2026, 1, 8))
        self.assertEqual(value, Decimal("100.00"))
        self.assertIsNone(error)

    def test_last_day_records_best_and_exits_non_zero(self):
        self.upload(datetime(2025, 12, 15, 12, 0), "100")   # 16.5 days before
        self.upload(datetime(2026, 1, 20, 12, 0), "200")    # 19.5 days after
        value, out, error = self.capture(today=date(2026, 1, 21))
        self.assertEqual(value, Decimal("100.00"))
        self.assertIn("16.5 days from the year end, so", out)
        self.assertIn("may differ", out)
        self.assertIn("Recorded 1 value(s) more than 7 days", error)
        self.assertIn(f"user {self.user.id} **** (16.5 days)", out)

    def test_error_message_has_no_usernames_or_account_numbers(self):
        # The scheduler forwards the error text to Uptime Kuma.
        self.upload(datetime(2025, 12, 10, 12, 0), "100", account="ACCT-98765")
        self.upload(datetime(2025, 12, 12, 12, 0), "100")
        _, out, error = self.capture("--final")
        self.assertIn("Recorded 2 value(s) more than 7 days", error)
        for secret in ("capuser", "ACCT", "98765", "8765", "A1"):
            self.assertNotIn(secret, error)
        # The details stay in the output, with account numbers masked.
        self.assertIn(f"user {self.user.id} ****8765", out)
        self.assertNotIn("ACCT-98765", out)

    def test_explicit_final_or_year_records_far_upload(self):
        from glidepath_app.models import HistoricalValue
        self.upload(datetime(2025, 12, 15, 12, 0), "100")
        for args in (("--final",), ("--year", "2025")):
            HistoricalValue.objects.all().delete()
            value, _, error = self.capture(*args, today=date(2026, 1, 9))
            self.assertEqual(value, Decimal("100.00"), args)
            self.assertIn("more than 7 days", error)

    def test_blank_closest_upload_falls_back_to_next_closest(self):
        self.upload(datetime(2025, 12, 31, 12, 0), "")      # closest, no value
        self.upload(datetime(2026, 1, 2, 12, 0), "0")       # next, zero
        self.upload(datetime(2025, 12, 28, 12, 0), "150")   # next, usable
        value, out, error = self.capture()
        self.assertEqual(value, Decimal("150.00"))
        self.assertIn("upload of 2025-12-28", out)

    def test_no_usable_value_is_counted(self):
        self.upload(datetime(2025, 12, 31, 12, 0), "")
        self.upload(datetime(2026, 1, 2, 12, 0), "-5")
        value, out, error = self.capture()
        self.assertIsNone(value)
        self.assertIn("1 had no usable value", out)

    def test_already_existed_counts_each_account_once(self):
        from glidepath_app.models import HistoricalValue
        # Several uploads and positions per account: Meta.ordering must not
        # turn DISTINCT into one row per position.
        for when in (datetime(2025, 12, 30), datetime(2026, 1, 2)):
            self.upload(when, "10", account="A1", symbols=("VTI", "BND", "VXUS"))
            self.upload(when, "10", account="B2", symbols=("VTI", "BND"))
        HistoricalValue.objects.create(user=self.user, year=2025, account_number="A1",
                                       value=Decimal("1"))
        _, out, error = self.capture()
        # A1's manual value stays; it only gains holding values (#114).
        self.assertIn("Captured 1 account value(s) for 2025, with 5 holding value(s); "
                      "1 account(s) already had a value and got holding values only; "
                      "0 already existed;", out)
        self.assertIsNone(error)
        _, out, error = self.capture()
        self.assertIn("Captured 0 account value(s) for 2025, with 0 holding value(s); "
                      "0 account(s) already had a value and got holding values only; "
                      "2 already existed;", out)
