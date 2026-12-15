"""Throttling counters under real parallel requests (ADR-0008, #103).

Each test runs a child Python process against a temporary SQLite file
database (WAL, the production settings), migrates it, and fires requests
from many threads at once; each thread gets its own database connection.
The in-process tests elsewhere share one connection and can't show lock
errors. Every value here is a made-up placeholder.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

PROBE = r'''
import json, sys, threading
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.core.management import call_command
call_command("migrate", verbosity=0)

from axes.models import AccessFailureLog
from django.test import Client
from django.urls import reverse
from glidepath_app.models import IdentityProvider, User

PASSWORD = "Placeholder-pw-8812"
provider = IdentityProvider.objects.create(
    name="Example IdP", issuer="https://idp.example.com", client_id="placeholder", scopes="openid")
user = User(username="member", email="member@example.com",
            identity_provider=provider, external_provider_id="sub-1")
user.set_password(PASSWORD)
user.save()

mode, count = sys.argv[1], int(sys.argv[2])
statuses, errors = [], []
barrier = threading.Barrier(count)
signed_in = Client()
if mode == "stepup":
    signed_in.force_login(user)
cookie = signed_in.cookies


def run(n):
    client = Client(raise_request_exception=True)
    client.cookies = cookie
    ip = f"198.51.100.{n + 1}"
    barrier.wait()
    try:
        if mode == "login":
            resp = client.post(reverse("login"), {"username": "member", "password": "wrong"},
                               REMOTE_ADDR=ip)
        else:
            resp = client.post(reverse("oidc_unlink"), {"current_password": "wrong"},
                               REMOTE_ADDR=ip)
        statuses.append(resp.status_code)
    except Exception as exc:
        errors.append(type(exc).__name__)
    finally:
        from django.db import connection
        connection.close()


threads = [threading.Thread(target=run, args=(n,)) for n in range(count)]
for t in threads:
    t.start()
for t in threads:
    t.join()
print(json.dumps({
    "statuses": sorted(statuses),
    "errors": errors,
    "failures": AccessFailureLog.objects.filter(username="member").count(),
}))
'''


class ParallelRequestTests(SimpleTestCase):
    def probe(self, mode, count):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "probe.py"
            script.write_text(PROBE)
            env = {
                **os.environ,
                "DJANGO_SETTINGS_MODULE": "glidepath_project.settings",
                "GLIDEPATH_DB_PATH": str(Path(tmp) / "db.sqlite3"),
                "GLIDEPATH_DEBUG": "true",
                "PYTHONPATH": str(settings.BASE_DIR),
            }
            done = subprocess.run([sys.executable, str(script), mode, str(count)],
                                  cwd=settings.BASE_DIR, env=env, capture_output=True,
                                  text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        return json.loads(done.stdout.strip().splitlines()[-1])

    def test_a_burst_of_bad_logins_is_all_recorded(self):
        result = self.probe("login", 20)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["statuses"], [200] * 20)
        self.assertEqual(result["failures"], 20)

    def test_a_burst_of_step_ups_gets_five_password_checks(self):
        # Each thread uses its own address, so only the per-session cap
        # (auth.SESSION_PASSWORD_FAILURE_LIMIT) limits them. Every password
        # check that fails is an axes failure record.
        result = self.probe("stepup", 16)
        self.assertEqual(result["errors"], [])
        self.assertEqual(len(result["statuses"]), 16)
        # 302: refused or redirected to the login page. 400: Django's
        # SessionInterrupted, for a request whose session another thread
        # signed out while it ran. Never a 500.
        self.assertTrue(set(result["statuses"]) <= {302, 400}, result["statuses"])
        self.assertEqual(result["failures"], 5)
