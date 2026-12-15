"""Tests for environment-driven settings and SQLite connection setup."""
import os
import runpy
import sqlite3
import tempfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.test import SimpleTestCase, override_settings

SETTINGS_PATH = Path(settings.BASE_DIR) / "glidepath_project" / "settings.py"

DEV_HOSTS = ["localhost", "127.0.0.1", "[::1]"]

PROD_ENV = {
    "GLIDEPATH_DEBUG": "false",
    "GLIDEPATH_SECRET_KEY": "x" * 10 + "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH",
    "GLIDEPATH_ALLOWED_HOSTS": "glidepath.example.com, other.example.com",
    # A test-only key (32 bytes of 0x01): required when GLIDEPATH_DEBUG=false.
    "GLIDEPATH_ENCRYPTION_KEY": "AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE=",
}


def load_settings(env):
    """Evaluate settings.py against `env` only (no inherited GLIDEPATH_* vars)."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GLIDEPATH_")}
    clean.update(env)
    with mock.patch.dict(os.environ, clean, clear=True):
        return runpy.run_path(str(SETTINGS_PATH))


class EnvironmentSettingsTests(SimpleTestCase):
    def test_no_environment_gives_development_defaults(self):
        s = load_settings({})
        self.assertTrue(s["DEBUG"])
        self.assertTrue(s["SECRET_KEY"])
        self.assertEqual(s["ALLOWED_HOSTS"], DEV_HOSTS)
        self.assertEqual(s["CSRF_TRUSTED_ORIGINS"], [])
        self.assertEqual(s["DATABASES"]["default"]["NAME"], s["BASE_DIR"] / "db.sqlite3")
        self.assertNotIn("SESSION_COOKIE_SECURE", s)

    def test_empty_variables_count_as_unset(self):
        # docker-compose.yml passes every variable through as ${VAR:-}.
        s = load_settings({name: "" for name in (
            "GLIDEPATH_DEBUG", "GLIDEPATH_SECRET_KEY", "GLIDEPATH_ALLOWED_HOSTS",
            "GLIDEPATH_CSRF_TRUSTED_ORIGINS", "GLIDEPATH_DB_PATH", "GLIDEPATH_HSTS_SECONDS",
        )})
        self.assertTrue(s["DEBUG"])
        self.assertEqual(s["ALLOWED_HOSTS"], DEV_HOSTS)
        self.assertEqual(s["DATABASES"]["default"]["NAME"], s["BASE_DIR"] / "db.sqlite3")

    def test_production_rejects_blank_secret_key(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "GLIDEPATH_SECRET_KEY"):
            load_settings({**PROD_ENV, "GLIDEPATH_SECRET_KEY": "   "})

    def test_production_rejects_empty_allowed_hosts(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "GLIDEPATH_ALLOWED_HOSTS"):
            load_settings({**PROD_ENV, "GLIDEPATH_ALLOWED_HOSTS": " , "})

    def test_non_integer_hsts_is_rejected(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "GLIDEPATH_HSTS_SECONDS"):
            load_settings({**PROD_ENV, "GLIDEPATH_HSTS_SECONDS": "1 year"})

    def test_development_hosts_never_default_to_wildcard(self):
        self.assertNotIn("*", load_settings({})["ALLOWED_HOSTS"])

    def test_development_lan_hosts_are_opt_in(self):
        s = load_settings({"GLIDEPATH_ALLOWED_HOSTS": "glidepath.lan,192.168.1.20"})
        self.assertTrue(s["DEBUG"])
        self.assertEqual(s["ALLOWED_HOSTS"], ["glidepath.lan", "192.168.1.20"])

    def test_production_requires_secret_key(self):
        env = {k: v for k, v in PROD_ENV.items() if k != "GLIDEPATH_SECRET_KEY"}
        with self.assertRaisesMessage(ImproperlyConfigured, "GLIDEPATH_SECRET_KEY"):
            load_settings(env)

    def test_production_requires_allowed_hosts(self):
        env = {k: v for k, v in PROD_ENV.items() if k != "GLIDEPATH_ALLOWED_HOSTS"}
        with self.assertRaisesMessage(ImproperlyConfigured, "GLIDEPATH_ALLOWED_HOSTS"):
            load_settings(env)

    def test_invalid_debug_value_is_rejected(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "GLIDEPATH_DEBUG"):
            load_settings({"GLIDEPATH_DEBUG": "nope"})

    def test_production_settings_from_environment(self):
        s = load_settings({
            **PROD_ENV,
            "GLIDEPATH_CSRF_TRUSTED_ORIGINS": "https://glidepath.example.com",
            "GLIDEPATH_DB_PATH": "/data/glidepath.sqlite3",
            "GLIDEPATH_HSTS_SECONDS": "3600",
        })
        self.assertFalse(s["DEBUG"])
        self.assertEqual(s["SECRET_KEY"], PROD_ENV["GLIDEPATH_SECRET_KEY"])
        self.assertEqual(s["ALLOWED_HOSTS"], ["glidepath.example.com", "other.example.com"])
        self.assertEqual(s["CSRF_TRUSTED_ORIGINS"], ["https://glidepath.example.com"])
        self.assertEqual(s["DATABASES"]["default"]["NAME"], "/data/glidepath.sqlite3")
        self.assertTrue(s["SESSION_COOKIE_SECURE"])
        self.assertTrue(s["CSRF_COOKIE_SECURE"])
        self.assertEqual(s["SECURE_HSTS_SECONDS"], 3600)

    def test_hsts_is_off_by_default_in_production(self):
        self.assertEqual(load_settings(PROD_ENV)["SECURE_HSTS_SECONDS"], 0)

    def test_clickjacking_protection_is_enabled(self):
        s = load_settings({})
        self.assertEqual(s["X_FRAME_OPTIONS"], "DENY")
        self.assertIn("django.middleware.clickjacking.XFrameOptionsMiddleware", s["MIDDLEWARE"])


class SqliteConnectionTests(SimpleTestCase):
    def test_new_file_connection_uses_wal_and_busy_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "wal.sqlite3")
            wrapper = DatabaseWrapper({**connection.settings_dict, "NAME": db_path}, alias="wal_test")
            try:
                with wrapper.cursor() as cursor:
                    cursor.execute("PRAGMA journal_mode")
                    self.assertEqual(cursor.fetchone()[0], "wal")
                    cursor.execute("PRAGMA busy_timeout")
                    self.assertEqual(cursor.fetchone()[0], 20000)
            finally:
                wrapper.close()
            # WAL is stored in the file, so a plain sqlite3 connection sees it too.
            raw = sqlite3.connect(db_path)
            try:
                self.assertEqual(raw.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            finally:
                raw.close()


class StaticFilesTests(SimpleTestCase):
    @override_settings(DEBUG=False)
    def test_static_served_without_debug_or_login(self):
        response = self.client.get("/static/glidepath_app/chart.min.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("javascript", response["Content-Type"])
        response.close()


class StaticFinderSettingsTests(SimpleTestCase):
    """Finders serve static files unless the image marks them as collected."""

    def test_development_uses_finders(self):
        self.assertTrue(load_settings({})["WHITENOISE_USE_FINDERS"])

    def test_development_uses_finders_even_with_the_marker(self):
        s = load_settings({"GLIDEPATH_STATIC_COLLECTED": "1"})
        self.assertTrue(s["WHITENOISE_USE_FINDERS"])

    def test_production_checkout_uses_finders(self):
        # A bind-mounted checkout running with DEBUG off has no marker.
        self.assertTrue(load_settings(PROD_ENV)["WHITENOISE_USE_FINDERS"])

    def test_stale_staticfiles_directory_does_not_disable_finders(self):
        # An empty or stale staticfiles/ in the checkout must not hide files.
        with mock.patch.object(Path, "is_dir", return_value=True), \
                mock.patch.object(Path, "exists", return_value=True):
            self.assertTrue(load_settings(PROD_ENV)["WHITENOISE_USE_FINDERS"])

    def test_empty_marker_counts_as_unset(self):
        s = load_settings({**PROD_ENV, "GLIDEPATH_STATIC_COLLECTED": ""})
        self.assertTrue(s["WHITENOISE_USE_FINDERS"])

    def test_production_image_serves_only_collected_files(self):
        s = load_settings({**PROD_ENV, "GLIDEPATH_STATIC_COLLECTED": "1"})
        self.assertFalse(s["WHITENOISE_USE_FINDERS"])

    def test_invalid_marker_is_rejected(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "GLIDEPATH_STATIC_COLLECTED"):
            load_settings({**PROD_ENV, "GLIDEPATH_STATIC_COLLECTED": "maybe"})

    def test_collectstatic_writes_compressed_copies(self):
        self.assertEqual(
            load_settings({})["STORAGES"]["staticfiles"]["BACKEND"],
            "whitenoise.storage.CompressedStaticFilesStorage",
        )
