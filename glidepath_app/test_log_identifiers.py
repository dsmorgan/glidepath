"""Logs, job output and push messages carry internal IDs, never usernames,
email addresses, names, account numbers or filenames (issue #175).

Every value below is a made-up placeholder.
"""
import base64
import logging
import sys
import tempfile
from datetime import date, datetime, time
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from glidepath_app import scheduler
from glidepath_app.models import (
    AccountPosition, AccountUpload, FundProvider, IdentityProvider, User,
)
from glidepath_app.scheduler import Job
from glidepath_app.test_backup import make_db

USERNAME = "zz-fixture-user"
EMAIL = "zz-fixture-user@fixture.invalid"
FULL_NAME = "Zzfixture Zzperson"
ACCOUNT = "ACCT-ZZ4471-9083"
FILENAME = "zz-fixture-positions-export.csv"
KEY_A = base64.urlsafe_b64encode(b"\x0a" * 32).decode()
KEY_B = base64.urlsafe_b64encode(b"\x0b" * 32).decode()

FORBIDDEN = (USERNAME, EMAIL, FULL_NAME, "Zzfixture", ACCOUNT, "ZZ4471", FILENAME)
CAPTURE = "glidepath_app.management.commands.capture_year_end_values"


class ScriptJob(Job):
    def __init__(self, code, name="BACKUP_DB", timeout=30):
        super().__init__(name, "backup_db", time(2), timeout=timeout)
        self.code = code

    def argv(self):
        return [sys.executable, "-c", self.code]


@override_settings(ENCRYPTION_KEYS=[KEY_A])
class LogIdentifierTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username=USERNAME, email=EMAIL, name=FULL_NAME)
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)

    def assertClean(self, text, where):
        for value in FORBIDDEN:
            self.assertNotIn(value, text, f"{value!r} leaked into {where}")

    def make_upload(self, when, value):
        up = AccountUpload.objects.create(
            user=self.user, file_datetime="x", upload_type="fidelity",
            filename=FILENAME, entry_count=1)
        AccountUpload.objects.filter(id=up.id).update(upload_datetime=when)
        AccountPosition.objects.create(
            upload=up, account_number=ACCOUNT, symbol="VTI", description="",
            quantity="1", current_value=value)
        return up

    def run_capture(self, *args, today=date(2026, 3, 1)):
        out, err = StringIO(), StringIO()
        with mock.patch(CAPTURE + "._today", return_value=today):
            try:
                call_command("capture_year_end_values", *args, stdout=out, stderr=err)
            except CommandError as exc:
                err.write(str(exc))
        return out.getvalue() + err.getvalue()

    def test_capture_year_end_values_output(self):
        outputs = []
        # Recorded and far from the year end (exits with an error).
        self.make_upload(datetime(2025, 12, 10, 12), "100")
        outputs.append(self.run_capture("--final"))
        # Unparseable value in the only upload.
        from glidepath_app.models import HistoricalValue
        HistoricalValue.objects.all().delete()
        AccountPosition.objects.update(current_value="n/a")
        outputs.append(self.run_capture())
        # Waiting for a closer upload.
        AccountPosition.objects.update(current_value="100")
        outputs.append(self.run_capture(today=date(2026, 1, 9)))
        # No upload in the window.
        AccountUpload.objects.update(upload_datetime=datetime(2020, 1, 1))
        outputs.append(self.run_capture())
        joined = "\n".join(outputs)
        self.assertClean(joined, "capture_year_end_values output")
        self.assertIn(f"user {self.user.id} ****9083", joined)
        self.assertIn(f"in upload {AccountUpload.objects.get().id} ", joined)

    def test_backup_and_restore_output(self):
        source = self.tmp / "live.sqlite3"
        conn = make_db(source)
        self.addCleanup(conn.close)
        dest = self.tmp / "backups"
        out = StringIO()
        with override_settings(DATABASES={"default": {
                "ENGINE": "django.db.backends.sqlite3", "NAME": str(source)}}):
            call_command("backup_db", "--dest", str(dest), stdout=out)
        backup_file = next(dest.iterdir())
        target = self.tmp / "scratch.sqlite3"
        call_command("restore_db", "--from", str(backup_file), "--to", str(target),
                     "--force", stdout=out)
        self.assertClean(out.getvalue(), "backup_db/restore_db output")

    def test_refresh_fund_prices_output(self):
        FundProvider.objects.create(slug="zz-fixture", name="Fixture Plan",
                                    price_scraper="nysaves")
        out, err = StringIO(), StringIO()
        boom = RuntimeError(f"{USERNAME} {EMAIL} {ACCOUNT} {FILENAME}")
        with mock.patch(
                "glidepath_app.management.commands.refresh_fund_prices"
                ".refresh_virtual_fund_prices", side_effect=boom):
            with self.assertRaises(CommandError) as ctx:
                call_command("refresh_fund_prices", stdout=out, stderr=err)
        self.assertClean(out.getvalue() + err.getvalue() + str(ctx.exception),
                         "refresh_fund_prices output")
        self.assertIn("RuntimeError", err.getvalue())

    def test_reencrypt_secrets_output(self):
        IdentityProvider.objects.create(
            name="Example IdP", client_id="placeholder-client-id",
            client_secret="placeholder-secret", authorization_url="https://idp.example.com/a",
            token_url="https://idp.example.com/t", identity_path="sub",
            email_path="email", scopes="openid email")
        out = StringIO()
        call_command("reencrypt_secrets", stdout=out)
        self.assertClean(out.getvalue(), "reencrypt_secrets output")
        # A secret no key reads: the error names the row by pk only.
        with override_settings(ENCRYPTION_KEYS=[KEY_B]):
            with self.assertRaises(CommandError) as ctx:
                call_command("reencrypt_secrets", stdout=StringIO())
        self.assertClean(str(ctx.exception), "reencrypt_secrets error")

    def test_scheduler_log_and_push_carry_no_identifiers(self):
        """Even a job that crashes with user data in its exception text must
        not put that text in the push message."""
        crash = (
            "import sys\n"
            f"sys.stderr.write('django.core.management.base.CommandError: "
            f"{USERNAME} {EMAIL} {ACCOUNT} {FILENAME}\\n')\n"
            "sys.exit(1)\n")
        cases = {
            "failed (CommandError)": ScriptJob(crash),
            "timeout": ScriptJob("import time; time.sleep(60)", timeout=1),
            "signal": ScriptJob("import os, signal; os.kill(os.getpid(), signal.SIGKILL)"),
        }
        unstartable = ScriptJob("")
        unstartable.argv = lambda: ["/nonexistent/python"]
        cases["start failed (FileNotFoundError)"] = unstartable
        for expected, job in cases.items():
            push = mock.Mock()
            with self.assertLogs("glidepath_app.scheduler", level=logging.INFO) as logs:
                scheduler.run_job(job, push=push)
            message = push.call_args.args[2]
            self.assertEqual(message, expected)
            self.assertClean(message, "push message")
            self.assertClean(
                "\n".join(r.getMessage() for r in logs.records if r.levelno >= logging.ERROR),
                "scheduler error log")

    def test_push_url_message_is_the_fixed_category(self):
        urls = []

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                return b""

        def opener(url, timeout):
            urls.append(url)
            return Resp()

        env = {"GLIDEPATH_JOB_PUSH_URL_BACKUP_DB": "https://kuma.example.com/api/push/tok"}
        code = f"import sys; sys.stderr.write('ValueError: {USERNAME} {EMAIL}\\n'); sys.exit(1)"
        with self.assertLogs("glidepath_app.scheduler", level=logging.ERROR):
            scheduler.run_job(ScriptJob(code), environ=env,
                              push=lambda n, ok, m, e: scheduler.push_status(n, ok, m, e, opener))
        self.assertEqual(len(urls), 1)
        self.assertIn("msg=failed+%28ValueError%29", urls[0])
        self.assertClean(urls[0], "push URL")
