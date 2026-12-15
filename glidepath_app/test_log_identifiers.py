"""Logs, job output and push messages carry internal IDs, never usernames,
email addresses, names, account numbers or filenames (issue #175).

Every value below is a made-up placeholder.
"""
import base64
import contextlib
import logging
import sys
import tempfile
import warnings
from datetime import date, datetime, time, timezone as dt_timezone
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from django.urls import reverse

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


class Recorder(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))


@contextlib.contextmanager
def capture_everything():
    """Yield a list that collects every log record at any level (from the
    root logger down) and every warning raised inside the block."""
    handler = Recorder()
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    # LOGGING stops these from propagating to the root logger.
    own_handlers = [logging.getLogger(name) for name in ("django", "axes")]
    for logger in own_handlers:
        logger.addHandler(handler)
    root.setLevel(logging.DEBUG)
    # LOGGING pins glidepath_app at INFO; lower it too so debug calls reach
    # the handler (operators may raise the log level).
    app_logger = logging.getLogger("glidepath_app")
    old_app_level = app_logger.level
    app_logger.setLevel(logging.DEBUG)
    lines = handler.lines
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            yield lines
            lines.extend(str(w.message) for w in caught)
    finally:
        root.removeHandler(handler)
        for logger in own_handlers:
            logger.removeHandler(handler)
        root.setLevel(old_level)
        app_logger.setLevel(old_app_level)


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

    def call(self, name, *args, **kwargs):
        """Run a command; return its stdout, stderr, error text, every log
        record, and every warning as one string."""
        out, err = StringIO(), StringIO()
        error = ""
        with capture_everything() as logged:
            try:
                call_command(name, *args, stdout=out, stderr=err, **kwargs)
            except CommandError as exc:
                error = str(exc)
        return "\n".join([out.getvalue(), err.getvalue(), error, *logged])

    def assertClean(self, text, where):
        for value in FORBIDDEN:
            self.assertNotIn(value, text, f"{value!r} leaked into {where}")

    def make_upload(self, when, value):
        up = AccountUpload.objects.create(
            user=self.user, file_datetime="x", upload_type="fidelity",
            filename=FILENAME, entry_count=1)
        AccountUpload.objects.filter(id=up.id).update(upload_datetime=when, as_of=when)
        AccountPosition.objects.create(
            upload=up, account_number=ACCOUNT, symbol="VTI", description="",
            quantity="1", current_value=value)
        return up

    def run_capture(self, *args, today=date(2026, 3, 1)):
        with mock.patch(CAPTURE + "._today", return_value=today):
            return self.call("capture_year_end_values", *args)

    def test_capture_year_end_values_output(self):
        outputs = []
        # Recorded and far from the year end (exits with an error).
        self.make_upload(datetime(2025, 12, 10, 12, tzinfo=dt_timezone.utc), "100")
        outputs.append(self.run_capture("--final"))
        # Unparseable value in the only upload.
        from glidepath_app.models import HistoricalValue
        HistoricalValue.objects.all().delete()
        AccountPosition.objects.update(current_value="n/a", current_value_decimal=None)
        outputs.append(self.run_capture())
        # Waiting for a closer upload.
        AccountPosition.objects.update(current_value="100", current_value_decimal=Decimal("100"))
        outputs.append(self.run_capture(today=date(2026, 1, 9)))
        # No upload in the window.
        AccountUpload.objects.update(
            upload_datetime=datetime(2020, 1, 1, tzinfo=dt_timezone.utc),
            as_of=datetime(2020, 1, 1, tzinfo=dt_timezone.utc))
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
        with override_settings(DATABASES={"default": {
                "ENGINE": "django.db.backends.sqlite3", "NAME": str(source)}}):
            text = self.call("backup_db", "--dest", str(dest))
        backup_file = next(dest.iterdir())
        target = self.tmp / "scratch.sqlite3"
        text += self.call("restore_db", "--from", str(backup_file), "--to", str(target),
                          "--force")
        self.assertClean(text, "backup_db/restore_db output and logs")

    def test_refresh_fund_prices_output(self):
        FundProvider.objects.create(slug="zz-fixture", name="Fixture Plan",
                                    price_scraper="nysaves")
        # The scraper never handles user data, so its exception text is
        # printed; a plain failure must be clean.
        with mock.patch(
                "glidepath_app.management.commands.refresh_fund_prices"
                ".refresh_virtual_fund_prices", side_effect=RuntimeError("page changed")):
            text = self.call("refresh_fund_prices")
        self.assertClean(text, "refresh_fund_prices output and logs")
        self.assertIn("page changed", text)

    def test_reencrypt_secrets_output(self):
        IdentityProvider.objects.create(
            name="Example IdP", client_id="placeholder-client-id",
            client_secret="placeholder-secret", issuer="https://idp.example.com",
            email_path="email", scopes="openid email")
        self.assertClean(self.call("reencrypt_secrets"), "reencrypt_secrets output and logs")
        # A secret no key reads: the error names the row by pk only.
        with override_settings(ENCRYPTION_KEYS=[KEY_B]):
            text = self.call("reencrypt_secrets")
        self.assertIn("Nothing was changed", text)
        self.assertClean(text, "reencrypt_secrets error")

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
            with self.assertLogs("glidepath_app.scheduler", level=logging.DEBUG) as logs:
                scheduler.run_job(job, push=push)
            message = push.call_args.args[2]
            self.assertEqual(message, expected)
            self.assertClean(message, "push message")
            # Job stderr is copied to the INFO log by design (tracebacks
            # help debugging), so the crash fixture's own text shows up
            # there; the scheduler's own ERROR records must stay clean.
            self.assertClean(
                "\n".join(r.getMessage() for r in logs.records if r.levelno >= logging.ERROR),
                "scheduler error log")

    def test_scheduler_logs_at_every_level_are_clean_for_a_clean_job(self):
        # The job crashes with a class name only; nothing identifying exists
        # to leak, so every record at every level must be clean.
        code = "import sys; sys.stderr.write('RuntimeError\\n'); sys.exit(1)"
        push = mock.Mock()
        with capture_everything() as logged:
            scheduler.run_job(ScriptJob(code), push=push)
        self.assertEqual(push.call_args.args[2], "failed (RuntimeError)")
        self.assertClean("\n".join(logged), "scheduler log")

    def test_capture_helper_sees_a_leaking_logger_call(self):
        # Guards the guard: a logger call that formats a model instance
        # (its __str__ holds the username and filename) must be caught.
        up = self.make_upload(datetime(2025, 12, 30, 12, tzinfo=dt_timezone.utc), "10")
        with capture_everything() as logged:
            logging.getLogger("glidepath_app.fixture").warning("bad upload %s", up)
        with self.assertRaises(AssertionError):
            self.assertClean("\n".join(logged), "fixture log")

    def test_stop_kill_pushes_stopped(self):
        import threading
        stop = threading.Event()
        stop.set()
        push = mock.Mock()
        with self.assertLogs("glidepath_app.scheduler", level=logging.INFO):
            scheduler.run_job(ScriptJob("import time; time.sleep(60)"),
                              push=push, stop=stop, grace=1)
        self.assertEqual(push.call_args.args[2], "stopped")

    def test_exception_class_parsing(self):
        for last, expected in [
            ("django.db.utils.OperationalError: locked", "OperationalError"),
            ("glidepath_app.models.User.DoesNotExist: nope", "DoesNotExist"),
            ("decimal.InvalidOperation", "InvalidOperation"),
            ("cryptography.fernet.InvalidToken", "InvalidToken"),
            ("subprocess.TimeoutExpired: x", "TimeoutExpired"),
            ("MultipleObjectsReturned: 2", "MultipleObjectsReturned"),
            ("just some text with user zz", ""),
        ]:
            self.assertEqual(scheduler._exception_class("trace\n" + last + "\n"), expected, last)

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


USERINFO_URL = "https://idp.example.com/app/zz-fixture-userinfo"


@override_settings(ENCRYPTION_KEYS=[KEY_A], BASE_URL="https://glidepath.example.com")
class SignInLogTests(TestCase):
    """Sign-in (local and OIDC) logs internal ids only (#103, #175)."""

    def setUp(self):
        import requests
        from glidepath_app.test_auth import (
            FakeIdP, OIDCClientMixin, PASSWORD, make_provider)
        self.requests = requests
        self.password = PASSWORD
        self.flow = OIDCClientMixin()
        self.flow.idp = self.idp = FakeIdP()
        self.idp.discovery["userinfo_endpoint"] = USERINFO_URL
        running = self.idp.running()
        running.__enter__()
        self.addCleanup(running.__exit__, None, None, None)
        # assertEqual and friends for the mixin's own checks.
        for name in ("assertEqual", "assertIn"):
            setattr(self.flow, name, getattr(self, name))
        self.flow.client = self.client
        self.provider = make_provider(auto_provision_users=True)
        self.forbidden = FORBIDDEN + (USERINFO_URL, "zz-fixture-userinfo", "zz-fixture-sub")

    def assertClean(self, text, where):
        for value in self.forbidden:
            self.assertNotIn(value, text, f"{value!r} leaked into {where}")

    def claims(self, **extra):
        claims = {"sub": "zz-fixture-sub", "email": EMAIL, "email_verified": True,
                  "name": FULL_NAME, "preferred_username": USERNAME}
        claims.update(extra)
        return claims

    def test_oidc_and_local_sign_in_logs_carry_ids_only(self):
        from glidepath_app.models import User
        flow = self.flow
        with capture_everything() as logged:
            # Provisioning: the new user's email, name and username are all
            # recognizable fixture values. The ID token lacks the email, so
            # the userinfo endpoint is called too.
            self.idp.userinfo = {"sub": "zz-fixture-sub", "email": EMAIL, "email_verified": True}
            flow.sign_in(self.provider, self.claims(email=None, email_verified=None))
            user = User.objects.get(email=EMAIL)
            self.client.post(reverse("logout"))
            # A linked sign-in that syncs the name.
            flow.sign_in(self.provider, self.claims(name=FULL_NAME + " Jr"))
            self.client.post(reverse("logout"))
            # The email belongs to an unlinked account.
            User.objects.filter(pk=user.pk).update(identity_provider=None, external_provider_id="")
            flow.sign_in(self.provider, self.claims())
            # Unverified email, and an ID token for the wrong audience.
            user.delete()
            flow.sign_in(self.provider, self.claims(email_verified=False))
            flow.sign_in(self.provider, self.claims(aud="zz-fixture-audience"))
            # The provider can't be reached.
            self.idp.token_error = self.requests.ConnectionError(
                f"cannot reach {USERINFO_URL} for {EMAIL}")
            flow.sign_in(self.provider, self.claims())
            self.idp.token_error = None

            # Local sign-in: success, failures, and a lockout.
            local = User(username=USERNAME, email=EMAIL, name=FULL_NAME)
            local.set_password(self.password)
            local.save()
            self.client.post(reverse("login"), {"username": USERNAME, "password": self.password})
            # Linking from Settings: a failed step-up, a link, an unlink.
            self.client.post(reverse("oidc_link", args=[self.provider.id]),
                             {"current_password": "wrong"})
            flow.finish(self.provider, flow.start(self.provider, link=True, password=self.password),
                        self.claims())
            self.client.post(reverse("oidc_unlink"), {"current_password": self.password})
            self.client.post(reverse("logout"))
            for _ in range(6):
                self.client.post(reverse("login"), {"username": USERNAME, "password": "wrong"})
        text = "\n".join(logged)
        self.assertRegex(text, r"OIDC link: user \S+ linked provider")
        self.assertIn("step-up failed", text)
        self.assertIn("OIDC unlink: user", text)
        self.assertIn("OIDC: provisioned user", text)
        self.assertIn("OIDC sign-in: user", text)
        self.assertIn("ConnectionError", text)
        self.assertIn("Locking out", text)
        self.assertClean(text, "sign-in logs")
