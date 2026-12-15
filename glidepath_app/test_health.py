"""Tests for the public /healthz endpoint."""
from unittest import mock

from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import User


class HealthzTests(TestCase):
    url = "/healthz"

    def test_url_name_resolves_to_healthz(self):
        self.assertEqual(reverse("healthz"), self.url)

    def test_returns_200_without_login(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"ok\n")
        self.assertEqual(response["Content-Type"], "text/plain")

    def test_head_is_allowed(self):
        self.assertEqual(self.client.head(self.url).status_code, 200)

    def test_post_is_rejected(self):
        self.assertEqual(self.client.post(self.url).status_code, 405)

    def test_response_is_not_cached(self):
        self.assertIn("no-store", self.client.get(self.url)["Cache-Control"])

    def test_sets_no_session_cookie(self):
        response = self.client.get(self.url)
        self.assertNotIn("sessionid", response.cookies)
        self.assertNotIn("csrftoken", response.cookies)

    def test_leaks_no_data(self):
        User.objects.create(username="healthz-probe-user", email="probe@example.com")
        content = self.client.get(self.url).content.decode()
        self.assertEqual(content, "ok\n")
        self.assertNotIn("healthz-probe-user", content)

    @override_settings(DEBUG=False, ALLOWED_HOSTS=["glidepath.example.com"])
    def test_works_with_debug_off(self):
        response = self.client.get(self.url, HTTP_HOST="glidepath.example.com")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"ok\n")

    @override_settings(DEBUG=False, ALLOWED_HOSTS=["glidepath.example.com"])
    def test_unknown_host_is_still_rejected(self):
        with self.assertLogs("django.security.DisallowedHost", level="ERROR"):
            response = self.client.get(self.url, HTTP_HOST="attacker.example.net")
        self.assertEqual(response.status_code, 400)

    def test_database_failure_returns_503_without_detail(self):
        with mock.patch("glidepath_app.health.connection.cursor",
                        side_effect=DatabaseError("unable to open /secret/path/db.sqlite3")), \
                self.assertLogs("glidepath_app.health", level="ERROR"):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.content, b"unavailable\n")

    def test_failure_logs_one_line_without_traceback(self):
        with mock.patch("glidepath_app.health.connection.cursor",
                        side_effect=DatabaseError("disk I/O error")), \
                self.assertNoLogs("django.request"), \
                self.assertLogs("glidepath_app.health", level="ERROR") as logs:
            self.client.get(self.url)
        self.assertEqual(len(logs.records), 1)
        self.assertIsNone(logs.records[0].exc_info)
        self.assertIn("disk I/O error", logs.records[0].getMessage())

    def test_unmigrated_database_returns_503(self):
        with mock.patch("glidepath_app.health.connection.cursor") as cursor:
            cursor.return_value.__enter__.return_value.execute.side_effect = DatabaseError(
                "no such table: django_migrations")
            with self.assertLogs("glidepath_app.health", level="ERROR"):
                response = self.client.get(self.url)
        self.assertEqual(response.status_code, 503)

    def test_other_paths_still_require_login(self):
        response = self.client.get("/healthz/extra")
        self.assertNotEqual(response.status_code, 200)
        self.assertEqual(self.client.get(reverse("home")).status_code, 302)
