import logging
import threading
from datetime import date, datetime, time
from io import StringIO
from unittest import mock

from django.core.management import BaseCommand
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

    def test_year_end_window_is_jan_2_to_15(self):
        job = {j.name: j for j in scheduler.build_jobs({})}["CAPTURE_YEAR_END_VALUES"]
        self.assertTrue(job.active_on(date(2027, 1, 2)))
        self.assertTrue(job.active_on(date(2027, 1, 15)))
        self.assertFalse(job.active_on(date(2027, 1, 1)))
        self.assertFalse(job.active_on(date(2027, 1, 16)))
        self.assertFalse(job.active_on(date(2026, 12, 20)))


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

        scheduler.run_loop([a, b], stop, tick=0, clock=clock, runner=runner)
        self.assertEqual(ran, ["A", "B"])  # each ran exactly once that day


class RunJobTests(SimpleTestCase):
    def test_success_pushes_up(self):
        push = mock.Mock()
        with mock.patch.object(scheduler, "call_command") as cc:
            self.assertTrue(scheduler.run_job(Job("BACKUP_DB", "backup_db", time(2)), push=push))
        cc.assert_called_once()
        push.assert_called_once_with("BACKUP_DB", True, "OK", None)

    def test_failure_is_contained_and_pushes_down(self):
        push = mock.Mock()
        with mock.patch.object(scheduler, "call_command", side_effect=CommandError("disk full")):
            with self.assertLogs("glidepath.scheduler", level=logging.ERROR):
                self.assertFalse(scheduler.run_job(Job("BACKUP_DB", "backup_db", time(2)), push=push))
        name, ok, message, _ = push.call_args.args
        self.assertFalse(ok)
        self.assertIn("disk full", message)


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
        self.assertTrue(rec[0][0].startswith("https://k.example.com/p?token=1&status=up"))

    def test_push_failure_is_logged_not_raised_and_hides_url(self):
        env = {"GLIDEPATH_JOB_PUSH_URL_X": "https://k.example.com/secret-token"}
        def boom(url, timeout):
            raise OSError("down " + url)
        with self.assertLogs("glidepath.scheduler", level=logging.WARNING) as logs:
            scheduler.push_status("X", False, "err", env, boom)
        self.assertNotIn("secret-token", "\n".join(logs.output))
