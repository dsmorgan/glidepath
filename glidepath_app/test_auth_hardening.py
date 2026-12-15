"""Sign-in hardening from the security review of PR #186 (ADR-0008, #103).

Covers: password fields masked in axes' stored POST data, IPv6 /64 folding
and the per-username limit, password change counted by axes, replayed link
callbacks, the 0038 reverse migration with a provider row, OAuth error codes
in logs, the link-state comparison, and admins not setting a link in the user
form. Every value here is a made-up placeholder.
"""
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlparse

from axes.models import AccessAttempt, AccessFailureLog
from django.contrib.auth import SESSION_KEY
from django.core.management import call_command
from django.db import connection
from django.http import HttpResponse
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .auth import DEVICE_COOKIE, LOGIN_FAILED_MESSAGE, OIDC_FAILED_MESSAGE, client_ip
from .oidc import LINK_SESSION_KEY
from .models import User
from .test_auth import BASE_URL, PASSWORD, FakeIdP, OIDCClientMixin, local_user, make_provider

TYPED = "Zz-typed-secret-6150"


def login(client, username="member", password=PASSWORD, ip="192.0.2.10"):
    return client.post(reverse("login"), {"username": username, "password": password},
                       REMOTE_ADDR=ip)


class AxesPostDataTests(TestCase):
    """Axes stores each failed request's POST data; no password field may
    reach it in the clear (nightly backups copy the table)."""

    def setUp(self):
        self.member = local_user()
        self.provider = make_provider()

    def stored(self):
        return "\n".join(AccessAttempt.objects.values_list("post_data", flat=True))

    def test_typed_passwords_are_masked_everywhere(self):
        login(self.client, password=TYPED)
        self.client.force_login(self.member)
        self.client.post(reverse("oidc_link", args=[self.provider.id]),
                         {"current_password": TYPED})
        self.client.post(reverse("settings"), {
            "password_change_submit": "1", "old_password": TYPED,
            "new_password1": TYPED + "-new", "new_password2": TYPED + "-new"})
        self.assertEqual(sum(AccessAttempt.objects.values_list("failures_since_start", flat=True)), 3)
        data = self.stored()
        self.assertNotIn(TYPED, data)
        for field in ("password", "current_password", "old_password",
                      "new_password1", "new_password2", "csrfmiddlewaretoken"):
            with self.subTest(field=field):
                if f"{field}=" in data:
                    self.assertIn(f"{field}=********************", data)


class ClientIpTests(TestCase):
    def ip(self, address):
        return client_ip(RequestFactory().get("/", REMOTE_ADDR=address))

    def test_ipv6_counts_as_its_64(self):
        self.assertEqual(self.ip("2001:db8:1:2:aaaa:bbbb:cccc:dddd"), "2001:db8:1:2::")
        self.assertEqual(self.ip("2001:db8:1:2::1"), "2001:db8:1:2::")
        self.assertEqual(self.ip("2001:db8:1:3::1"), "2001:db8:1:3::")

    def test_ipv4_and_mapped_ipv4_are_kept(self):
        self.assertEqual(self.ip("192.0.2.7"), "192.0.2.7")
        self.assertEqual(self.ip("::ffff:192.0.2.7"), "192.0.2.7")

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_forwarded_ipv6_is_folded_too(self):
        request = RequestFactory().get("/", REMOTE_ADDR="10.0.0.1",
                                       HTTP_X_FORWARDED_FOR="2001:db8:9:9::42")
        self.assertEqual(client_ip(request), "2001:db8:9:9::")

    def test_one_64_shares_a_lockout(self):
        local_user()
        for n in range(5):
            login(self.client, password="wrong", ip=f"2001:db8:1:2::{n + 1}")
        self.assertEqual(login(self.client, ip="2001:db8:1:2::ffff").status_code, 429)
        self.assertEqual(login(Client(), ip="2001:db8:1:3::1").status_code, 302)


class UsernameLimitTests(TestCase):
    """A second, higher limit per username from any address, bounded in time."""

    def setUp(self):
        self.member = local_user()

    def spread_failures(self, count, start=0):
        # Four per address, below the per-pair limit of five.
        for n in range(start, start + count):
            login(Client(), password="wrong", ip=f"198.51.100.{n // 4 + 1}")

    def test_default_is_fifty_an_hour(self):
        from django.conf import settings
        self.assertEqual(settings.AXES_USERNAME_FAILURE_LIMIT, 50)
        self.assertEqual(settings.AXES_USERNAME_WINDOW, timedelta(hours=1))

    @override_settings(AXES_USERNAME_FAILURE_LIMIT=10)
    def test_many_addresses_lock_the_username_until_the_window_passes(self):
        self.spread_failures(9)
        self.assertEqual(login(Client(), ip="203.0.113.1").status_code, 302)
        self.spread_failures(10)
        resp = login(Client(), ip="203.0.113.2")  # the right password, fresh address
        self.assertContains(resp, LOGIN_FAILED_MESSAGE, status_code=429)
        # Another username is unaffected.
        local_user(username="second", email="second@example.com")
        self.assertEqual(login(Client(), "second", ip="203.0.113.2").status_code, 302)

        # Attempts during the lock don't extend it: age only the failures
        # that counted, and the username opens again.
        self.spread_failures(8, start=40)
        AccessFailureLog.objects.filter(locked_out=False).update(
            attempt_time=timezone.now() - timedelta(hours=1, minutes=1))
        self.assertEqual(login(Client(), ip="203.0.113.3").status_code, 302)

    @override_settings(AXES_USERNAME_FAILURE_LIMIT=10)
    def test_axes_reset_username_clears_the_username_lock(self):
        self.spread_failures(10)
        self.assertEqual(login(Client(), ip="203.0.113.4").status_code, 429)
        call_command("axes_reset_username", "member", verbosity=0)
        self.assertEqual(login(Client(), ip="203.0.113.4").status_code, 302)

    def test_old_failure_log_rows_are_pruned(self):
        old = AccessFailureLog.objects.create(
            username="member", ip_address="192.0.2.99", user_agent="", http_accept="",
            path_info="/login/")
        AccessFailureLog.objects.filter(pk=old.pk).update(
            attempt_time=timezone.now() - timedelta(hours=2))
        login(self.client, password="wrong")
        self.assertEqual(AccessFailureLog.objects.count(), 1)
        self.assertEqual(AccessFailureLog.objects.get().ip_address, "192.0.2.10")


@override_settings(AXES_USERNAME_FAILURE_LIMIT=10)
class DeviceCookieTests(TestCase):
    """The username-wide lock spares the user's own browsers and sessions."""

    def setUp(self):
        self.member = local_user()

    def device(self, username="member", ip="192.0.2.200"):
        """A browser that signed in once as ``username``, then signed out."""
        browser = Client()
        self.assertEqual(login(browser, username, ip=ip).status_code, 302)
        browser.post(reverse("logout"))
        self.assertIn(DEVICE_COOKIE, browser.cookies)
        return browser

    def spray(self, count=10):
        for n in range(count):
            login(Client(), password="wrong", ip=f"198.51.100.{n // 4 + 1}")

    def test_cookie_attributes(self):
        browser = Client()
        with self.settings(SESSION_COOKIE_SECURE=True):
            login(browser)
        cookie = browser.cookies[DEVICE_COOKIE]
        self.assertTrue(cookie["httponly"])
        self.assertTrue(cookie["secure"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertEqual(int(cookie["max-age"]), 90 * 24 * 3600)
        self.assertNotIn("member", cookie.value)

    def test_a_known_device_signs_in_through_a_spray(self):
        browser = self.device()
        self.spray()
        self.assertEqual(login(Client(), ip="203.0.113.5").status_code, 429)  # no cookie
        resp = login(browser, ip="203.0.113.5")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(browser.session.get(SESSION_KEY), str(self.member.pk))

    def test_a_cookie_still_hits_the_per_address_lock(self):
        browser = self.device()
        for _ in range(5):
            login(browser, password="wrong", ip="203.0.113.6")
        self.assertEqual(login(browser, ip="203.0.113.6").status_code, 429)

    def test_a_cookie_for_another_user_does_not_exempt(self):
        local_user(username="second", email="second@example.com")
        browser = self.device("second")
        self.spray()
        self.assertEqual(login(browser, ip="203.0.113.7").status_code, 429)

    def test_a_tampered_cookie_does_not_exempt(self):
        browser = self.device()
        browser.cookies[DEVICE_COOKIE] = browser.cookies[DEVICE_COOKIE].value[:-2] + "xx"
        self.spray()
        self.assertEqual(login(browser, ip="203.0.113.8").status_code, 429)

    def test_signed_in_step_up_and_password_change_are_not_blocked(self):
        provider = make_provider()
        self.member.identity_provider = provider
        self.member.external_provider_id = "sub-1"
        self.member.save()
        self.client.force_login(self.member)
        self.spray()
        self.assertEqual(login(Client(), ip="203.0.113.9").status_code, 429)
        # Step-up (unlink) with the right password from the signed-in session.
        with self.assertLogs("glidepath_app.views", "INFO"):
            self.client.post(reverse("oidc_unlink"), {"current_password": PASSWORD})
        self.member.refresh_from_db()
        self.assertIsNone(self.member.identity_provider)
        # Password change too.
        resp = self.client.post(reverse("settings"), {
            "password_change_submit": "1", "old_password": PASSWORD,
            "new_password1": "Another-pw-5512", "new_password2": "Another-pw-5512"})
        self.assertEqual(resp.status_code, 200)
        self.member.refresh_from_db()
        self.assertTrue(self.member.check_password("Another-pw-5512"))

    def test_a_password_change_revokes_device_cookies(self):
        browser = self.device()
        # The user changes their password in another browser.
        other = Client()
        self.assertEqual(login(other, ip="192.0.2.201").status_code, 302)
        resp = other.post(reverse("settings"), {
            "password_change_submit": "1", "old_password": PASSWORD,
            "new_password1": "Another-pw-5512", "new_password2": "Another-pw-5512"},
            REMOTE_ADDR="192.0.2.201")
        self.assertEqual(resp.status_code, 200)
        other.post(reverse("logout"))
        self.spray()
        # The old cookie's binding is stale; the reissued one still works.
        self.assertEqual(login(browser, password="Another-pw-5512", ip="203.0.113.10").status_code, 429)
        self.assertEqual(login(other, password="Another-pw-5512", ip="203.0.113.10").status_code, 302)

    def test_an_admin_password_reset_revokes_device_cookies(self):
        browser = self.device()
        self.member.set_password("Reset-pw-9034")
        self.member.save()
        self.spray()
        self.assertEqual(login(browser, password="Reset-pw-9034", ip="203.0.113.11").status_code, 429)

    def test_an_unlink_revokes_other_device_cookies(self):
        provider = make_provider()
        self.member.identity_provider = provider
        self.member.external_provider_id = "sub-1"
        self.member.save()
        browser = self.device()
        here = Client()
        self.assertEqual(login(here, ip="192.0.2.202").status_code, 302)
        with self.assertLogs("glidepath_app.views", "INFO"):
            here.post(reverse("oidc_unlink"), {"current_password": PASSWORD},
                      REMOTE_ADDR="192.0.2.202")
        here.post(reverse("logout"))
        self.spray()
        self.assertEqual(login(browser, ip="203.0.113.12").status_code, 429)
        self.assertEqual(login(here, ip="203.0.113.12").status_code, 302)

    def cookie_failures(self, browser, count):
        for n in range(count):
            login(browser, password="wrong", ip=f"203.0.114.{n // 4 + 1}")

    def test_a_cookie_stays_exempt_below_its_failure_cap(self):
        browser = self.device()
        self.cookie_failures(browser, 9)
        self.spray()
        self.assertEqual(login(browser, ip="203.0.113.13").status_code, 302)

    def test_the_failure_cap_ends_a_cookies_exemption(self):
        browser = self.device()
        self.cookie_failures(browser, 10)
        self.spray()
        self.assertEqual(login(browser, ip="203.0.113.14").status_code, 429)
        # axes_reset_username clears the cookie's count with the rest.
        call_command("axes_reset_username", "member", verbosity=0)
        self.assertEqual(login(browser, ip="203.0.113.14").status_code, 302)

    def test_the_lock_log_names_only_the_user_id(self):
        with self.assertLogs("glidepath_app.throttle", "WARNING") as logs:
            self.spray()
        text = "\n".join(logs.output)
        self.assertIn(str(self.member.pk), text)
        self.assertNotIn("member", text.replace(str(self.member.pk), ""))


class SessionPasswordLimitTests(TestCase):
    """A signed-in session gets five wrong current passwords, then is signed
    out, whatever address each came from."""

    def setUp(self):
        self.member = local_user()
        self.provider = make_provider()
        self.client.force_login(self.member)

    def step_up(self, password, n):
        return self.client.post(reverse("oidc_link", args=[self.provider.id]),
                                {"current_password": password}, REMOTE_ADDR=f"192.0.2.{n + 1}")

    def test_five_wrong_step_up_passwords_sign_the_session_out(self):
        for n in range(4):
            with self.assertLogs("glidepath_app.views", "WARNING"):
                self.assertRedirects(self.step_up("wrong", n), reverse("settings"),
                                     fetch_redirect_response=False)
        self.assertEqual(self.client.session.get(SESSION_KEY), str(self.member.pk))
        with self.assertLogs("glidepath_app", "WARNING") as logs:
            resp = self.step_up("wrong", 4)
        self.assertRedirects(resp, reverse("login"), fetch_redirect_response=False)
        self.assertNotIn(SESSION_KEY, self.client.session)
        text = "\n".join(logs.output)
        self.assertIn(f"Signed out user {self.member.pk}", text)
        self.assertNotIn("member@", text)

    def test_a_right_password_resets_the_session_count(self):
        for n in range(4):
            with self.assertLogs("glidepath_app.views", "WARNING"):
                self.step_up("wrong", n)
        with mock.patch("glidepath_app.oidc.start", return_value=HttpResponse("started")):
            self.assertContains(self.step_up(PASSWORD, 10), "started")
        for n in range(4):
            with self.assertLogs("glidepath_app.views", "WARNING"):
                self.step_up("wrong", 20 + n)
        self.assertEqual(self.client.session.get(SESSION_KEY), str(self.member.pk))

    def test_wrong_passwords_on_the_password_form_count_too(self):
        for n in range(5):
            resp = self.client.post(reverse("settings"), {
                "password_change_submit": "1", "old_password": "wrong",
                "new_password1": "Another-pw-5512", "new_password2": "Another-pw-5512"},
                REMOTE_ADDR=f"192.0.3.{n + 1}")
        self.assertRedirects(resp, reverse("login"), fetch_redirect_response=False)
        self.assertNotIn(SESSION_KEY, self.client.session)


class ParallelAttemptTests(TestCase):
    """Counters that must hold across parallel requests (several gunicorn
    workers) live in the database and are reserved before the password check.
    Each test runs the "parallel" requests while the first one is still
    inside its password check, each with its own copy of the session."""

    def setUp(self):
        self.member = local_user()

    def session_request(self, session_key):
        from django.contrib.sessions.backends.db import SessionStore
        request = RequestFactory().post("/settings/", REMOTE_ADDR="192.0.2.30")
        request.session = SessionStore(session_key=session_key)
        request.session.load()
        request.user = self.member
        return request

    def test_parallel_step_ups_get_at_most_five_password_checks(self):
        from .auth import SESSION_PASSWORD_FAILURE_LIMIT, password_matches
        from .models import StepUpFailure
        self.client.force_login(self.member)
        key = self.client.session.session_key
        requests = [self.session_request(key) for _ in range(10)]
        checks = []

        def fake_authenticate(request, **credentials):
            checks.append(request)
            if len(checks) == 1:
                # The other nine arrive while this one is being checked.
                for other in requests[1:]:
                    password_matches(other, self.member, "wrong")
            return None

        with mock.patch("django.contrib.auth.authenticate", side_effect=fake_authenticate), \
                self.assertLogs("glidepath_app.auth", "WARNING"):
            self.assertFalse(password_matches(requests[0], self.member, "wrong"))
        self.assertEqual(len(checks), SESSION_PASSWORD_FAILURE_LIMIT)
        # The fifth failure signed the session out; its counter went with it,
        # and the later requests were refused without a password check.
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertFalse(StepUpFailure.objects.exists())

    def test_the_session_count_is_not_kept_in_the_session(self):
        from .auth import password_matches
        self.client.force_login(self.member)
        key = self.client.session.session_key
        with mock.patch("django.contrib.auth.authenticate", return_value=None):
            for _ in range(4):
                # A fresh copy of the session each time, as another worker would load.
                password_matches(self.session_request(key), self.member, "wrong")
            with self.assertLogs("glidepath_app.auth", "WARNING"):
                password_matches(self.session_request(key), self.member, "wrong")
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_an_old_count_for_a_live_session_still_blocks(self):
        from .auth import password_matches
        from .models import StepUpFailure
        self.client.force_login(self.member)
        key = self.client.session.session_key
        with mock.patch("django.contrib.auth.authenticate", return_value=None):
            for _ in range(4):
                password_matches(self.session_request(key), self.member, "wrong")
        StepUpFailure.objects.update(last_attempt=timezone.now() - timedelta(days=30))
        # Another user's attempts don't purge it.
        other = local_user(username="other", email="other@example.com")
        other_client = Client()
        other_client.force_login(other)
        other_request = self.session_request(other_client.session.session_key)
        other_request.user = other
        with mock.patch("django.contrib.auth.authenticate", return_value=None):
            password_matches(other_request, other, "wrong")
        self.assertEqual(StepUpFailure.objects.get(session_id=key).attempts, 4)
        checks = []
        with mock.patch("django.contrib.auth.authenticate",
                        side_effect=lambda request, **kw: checks.append(1)), \
                self.assertLogs("glidepath_app.auth", "WARNING"):
            password_matches(self.session_request(key), self.member, PASSWORD)
        # The fifth attempt was checked (and failed), and signed the session out.
        self.assertEqual(len(checks), 1)
        self.assertNotIn(SESSION_KEY, self.client.session)
        # The session is gone, so the stolen cookie reaches nothing.
        resp = self.client.post(reverse("oidc_unlink"), {"current_password": PASSWORD})
        self.assertTrue(resp["Location"].startswith(reverse("login")))

    def test_the_count_ends_with_its_session(self):
        from .auth import password_matches
        from .models import StepUpFailure
        self.client.force_login(self.member)
        key = self.client.session.session_key
        with mock.patch("django.contrib.auth.authenticate", return_value=None):
            password_matches(self.session_request(key), self.member, "wrong")
        self.assertTrue(StepUpFailure.objects.filter(session_id=key).exists())
        self.client.post(reverse("logout"))
        self.assertFalse(StepUpFailure.objects.exists())

    @override_settings(AXES_USERNAME_FAILURE_LIMIT=10)
    def test_parallel_logins_with_one_cookie_get_one_exemption(self):
        from django.contrib.auth.models import AnonymousUser
        from .models import SignInDeviceFailure
        from .throttle import DEVICE_FAILURE_LIMIT, is_exempt
        browser = Client()
        login(browser, ip="192.0.2.31")
        browser.post(reverse("logout"))
        cookie = browser.cookies[DEVICE_COOKIE].value
        for n in range(DEVICE_FAILURE_LIMIT - 1):
            login(browser, password="wrong", ip=f"203.0.115.{n // 4 + 1}")
        self.assertEqual(SignInDeviceFailure.objects.count(), DEVICE_FAILURE_LIMIT - 1)

        def attempt():
            request = RequestFactory().post("/login/", REMOTE_ADDR="203.0.113.40")
            request.COOKIES[DEVICE_COOKIE] = cookie
            request.user = AnonymousUser()
            return request

        # Three requests check the exemption before any of them fails.
        results = [is_exempt(r, "member") for r in (attempt(), attempt(), attempt())]
        self.assertEqual(results, [True, False, False])


class PasswordChangeThrottleTests(TestCase):
    def setUp(self):
        self.member = local_user()
        self.client.force_login(self.member)

    def change(self, old):
        return self.client.post(reverse("settings"), {
            "password_change_submit": "1", "old_password": old,
            "new_password1": "Another-pw-5512", "new_password2": "Another-pw-5512"})

    def test_wrong_current_passwords_count_and_lock_out(self):
        for _ in range(4):
            self.assertEqual(self.change("wrong").status_code, 200)
        self.assertEqual(AccessAttempt.objects.get().failures_since_start, 4)
        # The fifth wrong guess locks the pair out, like on the login page,
        # and signs this session out (auth.SESSION_PASSWORD_FAILURE_LIMIT).
        self.assertEqual(self.change("wrong").status_code, 429)
        self.assertNotIn(SESSION_KEY, self.client.session)
        # Signed in again from the same address: still locked, so even the
        # right current password changes nothing.
        self.client.force_login(self.member)
        self.assertEqual(self.change(PASSWORD).status_code, 429)
        self.member.refresh_from_db()
        self.assertTrue(self.member.check_password(PASSWORD))

    def test_right_current_password_still_works(self):
        self.change("wrong")
        self.assertEqual(self.change(PASSWORD).status_code, 200)
        self.member.refresh_from_db()
        self.assertTrue(self.member.check_password("Another-pw-5512"))


@override_settings(BASE_URL=BASE_URL)
class LinkCallbackTests(OIDCClientMixin, TestCase):
    def setUp(self):
        self.idp = FakeIdP()
        running = self.idp.running()
        running.__enter__()
        self.addCleanup(running.__exit__, None, None, None)
        self.provider = make_provider()
        self.admin = local_user(username="boss", email="boss@example.com", role=User.ROLE_ADMIN)
        # Whoever holds sub-1 at the provider; a replay must never sign in as them.
        self.holder = User.objects.create_user("holder", "holder@example.com", None,
                                               identity_provider=self.provider,
                                               external_provider_id="sub-1")

    def replay(self, start, client=None):
        query = parse_qs(urlparse(start["Location"]).query)
        return (client or self.client).get(
            reverse("oauth_callback", args=[self.provider.id]),
            {"code": "placeholder-code", "state": query["state"][0]})

    def assertNoStateLeft(self, client):
        self.assertFalse([k for k in client.session.keys() if k.startswith("_state_")])

    def test_replayed_expired_link_callback_signs_nobody_in(self):
        self.client.force_login(self.admin)
        start = self.start(self.provider, link=True)
        session = self.client.session
        session[LINK_SESSION_KEY]["started"] -= 3600
        session.save()
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.finish(self.provider, start)
        self.assertNoStateLeft(self.client)
        with self.assertLogs("glidepath_app.views", "WARNING"):
            resp = self.replay(start)
        self.assertContains(resp, OIDC_FAILED_MESSAGE)
        self.assertEqual(self.signed_in_user_id(), str(self.admin.pk))

    def test_replayed_callback_after_the_user_changed_signs_nobody_in(self):
        self.client.force_login(self.admin)
        start = self.start(self.provider, link=True)
        member = local_user()
        member_client = Client()
        member_client.force_login(member)
        session = member_client.session
        for key, value in self.client.session.items():
            if key.startswith("_state_") or key == LINK_SESSION_KEY:
                session[key] = value
        session.save()
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.finish(self.provider, start, client=member_client)
        self.assertNoStateLeft(member_client)
        with self.assertLogs("glidepath_app.views", "WARNING"):
            resp = self.replay(start, member_client)
        self.assertContains(resp, OIDC_FAILED_MESSAGE)
        self.assertEqual(member_client.session.get(SESSION_KEY), str(member.pk))

    def test_link_data_for_another_state_is_not_a_link(self):
        # A link flow is pending, but the callback belongs to a sign-in flow
        # with another state: it must run as a sign-in, never link the admin.
        self.holder.delete()
        self.client.force_login(self.admin)
        self.start(self.provider, link=True)
        link_data = self.client.session[LINK_SESSION_KEY]
        sign_in = self.start(self.provider)
        session = self.client.session
        session[LINK_SESSION_KEY] = link_data
        session.save()
        with self.assertLogs("glidepath_app.views", "WARNING"):
            resp = self.finish(self.provider, sign_in)
        self.assertContains(resp, OIDC_FAILED_MESSAGE)  # sub-1 has no account
        self.admin.refresh_from_db()
        self.assertIsNone(self.admin.identity_provider)
        self.assertNotIn(LINK_SESSION_KEY, self.client.session)

    def test_error_parameter_is_logged_only_as_a_known_code(self):
        start = self.start(self.provider)
        state = parse_qs(urlparse(start["Location"]).query)["state"][0]
        url = reverse("oauth_callback", args=[self.provider.id])
        with self.assertLogs("glidepath_app.views", "WARNING") as logs:
            self.client.get(url, {"state": state, "error": "x\n[INFO] forged line"})
        text = "\n".join(logs.output)
        self.assertNotIn("forged", text)
        self.assertIn("OAuthError: other", text)

        start = self.start(self.provider)
        state = parse_qs(urlparse(start["Location"]).query)["state"][0]
        with self.assertLogs("glidepath_app.views", "WARNING") as logs:
            self.client.get(url, {"state": state, "error": "access_denied"})
        self.assertIn("OAuthError: access_denied", "\n".join(logs.output))


class UserFormLinkTests(TestCase):
    def test_admins_cannot_set_a_link_in_the_user_form(self):
        provider = make_provider()
        admin = local_user(username="boss", email="boss@example.com", role=User.ROLE_ADMIN)
        member = local_user()
        self.client.force_login(admin)
        self.client.post(reverse("user_edit", args=[member.id]), {
            "username": member.username, "email": member.email, "name": "", "role": "1",
            "identity_provider": str(provider.id), "external_provider_id": "sub-9"})
        member.refresh_from_db()
        self.assertIsNone(member.identity_provider)
        self.assertEqual(member.external_provider_id, "")

        self.client.post(reverse("user_add"), {
            "username": "new", "email": "new@example.com", "name": "", "role": "1",
            "password": "Placeholder-pw-7731",
            "identity_provider": str(provider.id), "external_provider_id": "sub-9"})
        created = User.objects.get(username="new")
        self.assertIsNone(created.identity_provider)
        self.assertEqual(created.external_provider_id, "")


class MigrationReverseTests(TransactionTestCase):
    """0038 unapplies with identity provider rows present, and keeps users."""

    before = [("glidepath_app", "0037_backfill_upload_as_of_and_accounts")]
    after = [("glidepath_app", "0038_django_auth")]

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_reverse_and_reapply_with_a_provider(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.after)
        apps = executor.loader.project_state(self.after).apps
        Provider = apps.get_model("glidepath_app", "IdentityProvider")
        User_ = apps.get_model("glidepath_app", "User")
        provider = Provider.objects.create(name="Example IdP", issuer="https://idp.example.com",
                                           client_id="placeholder", scopes="openid")
        User_.objects.create(username="idp-only", email="idp@example.com", password="!unusable",
                             identity_provider=provider, external_provider_id="sub-1")

        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        apps = executor.loader.project_state(self.before).apps
        old = apps.get_model("glidepath_app", "IdentityProvider").objects.get()
        self.assertEqual((old.token_url, old.authorization_url, old.identity_path), ("", "", ""))
        user = apps.get_model("glidepath_app", "User").objects.get()
        self.assertEqual(user.password, "")
        self.assertEqual(user.external_provider_id, "sub-1")

        executor = MigrationExecutor(connection)
        executor.migrate(self.after)
        apps = executor.loader.project_state(self.after).apps
        user = apps.get_model("glidepath_app", "User").objects.get()
        self.assertTrue(user.password.startswith("!"))
        self.assertEqual((user.identity_provider_id, user.external_provider_id),
                         (provider.pk, "sub-1"))
