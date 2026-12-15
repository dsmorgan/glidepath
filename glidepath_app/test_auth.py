"""Django auth, OIDC through Authlib, login throttling, and password change
(ADR-0008, issue #103).

The OIDC tests run the real Authlib client against a fake provider that
answers at the HTTP adapter, so discovery, the token exchange, and ID token
verification (signature, iss, aud, nonce, exp) all run for real. Every value
here is a made-up placeholder.
"""
import json
import time
from contextlib import contextmanager
from unittest import mock
from urllib.parse import parse_qs, urlparse

import requests
from django.contrib.auth import SESSION_KEY
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey
from requests.adapters import HTTPAdapter

from axes.models import AccessAttempt

from .auth import LOGIN_FAILED_MESSAGE, OIDC_FAILED_MESSAGE, SIGNED_IN_AT_KEY, STEP_UP_SECONDS, client_ip
from .oidc import LINK_FLOW_SECONDS, LINK_SESSION_KEY
from .models import FundProvider, IdentityProvider, SessionSettings, User

BASE_URL = "https://glidepath.example.com"
ISSUER = "https://idp.example.com/app"
CLIENT_ID = "placeholder-client-id"
PASSWORD = "Placeholder-pw-8812"

SIGNING_KEY = RSAKey.generate_key(2048, parameters={"kid": "k1"})
# Same key id, different key: a forged token.
FORGED_KEY = RSAKey.generate_key(2048, parameters={"kid": "k1"})


class FakeIdP:
    """An OIDC provider that answers Authlib's HTTP requests."""

    def __init__(self, issuer=ISSUER):
        self.issuer = issuer
        self.discovery = {
            "issuer": issuer,
            "authorization_endpoint": issuer + "/authorize",
            "token_endpoint": issuer + "/token",
            "jwks_uri": issuer + "/jwks",
            "userinfo_endpoint": issuer + "/userinfo",
            "id_token_signing_alg_values_supported": ["RS256"],
            "token_endpoint_auth_methods_supported": ["client_secret_basic"],
        }
        self.claims = {}
        self.userinfo = {}
        self.signing_key = SIGNING_KEY
        self.send_id_token = True
        self.token_error = None
        self.token_requests = []
        self.urls = []

    def id_token(self):
        return jwt.encode({"alg": "RS256", "kid": "k1"}, self.claims, self.signing_key)

    def _respond(self, request, body, status=200):
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode()
        response.headers["Content-Type"] = "application/json"
        response.url = request.url
        response.request = request
        return response

    def send(self, adapter, request, **kwargs):
        url = request.url
        self.urls.append(url)
        if url == self.issuer + "/.well-known/openid-configuration":
            return self._respond(request, self.discovery)
        if url == self.discovery["jwks_uri"]:
            return self._respond(request, KeySet([SIGNING_KEY]).as_dict(private=False))
        if url == self.discovery["token_endpoint"]:
            self.token_requests.append(request)
            if self.token_error is not None:
                raise self.token_error
            body = {"access_token": "placeholder-access", "token_type": "Bearer", "expires_in": 300}
            if self.send_id_token:
                body["id_token"] = self.id_token()
            return self._respond(request, body)
        if url == self.discovery["userinfo_endpoint"]:
            return self._respond(request, self.userinfo)
        raise AssertionError(f"unexpected request to {url}")

    @contextmanager
    def running(self):
        idp = self

        def send(adapter, request, **kwargs):
            return idp.send(adapter, request, **kwargs)

        with mock.patch.object(HTTPAdapter, "send", send):
            yield self


def make_provider(**kwargs):
    fields = dict(name="Example IdP", issuer=ISSUER, client_id=CLIENT_ID,
                  client_secret="placeholder-secret", email_path="email", name_path="name",
                  scopes="openid email profile")
    fields.update(kwargs)
    return IdentityProvider.objects.create(**fields)


def local_user(username="member", email="member@example.com", role=User.ROLE_USER, **kwargs):
    user = User(username=username, email=email, role=role, **kwargs)
    user.set_password(PASSWORD)
    user.save()
    return user


class OIDCClientMixin:
    """Drive the browser side of the code flow."""

    def start(self, provider, client=None, link=False, password=PASSWORD):
        client = client or self.client
        if link:
            resp = client.post(reverse("oidc_link", args=[provider.id]),
                               {"current_password": password})
        else:
            resp = client.get(reverse("oauth_login", args=[provider.id]))
        self.assertEqual(resp.status_code, 302, resp.content[:500])
        return resp

    def finish(self, provider, start_resp, claims=None, client=None, state=None):
        client = client or self.client
        query = parse_qs(urlparse(start_resp["Location"]).query)
        now = int(time.time())
        self.idp.claims = {
            "iss": ISSUER, "aud": CLIENT_ID, "sub": "sub-1", "iat": now, "exp": now + 300,
            "nonce": query["nonce"][0],
        }
        self.idp.claims.update(claims or {})
        self.idp.claims = {k: v for k, v in self.idp.claims.items() if v is not None}
        return client.get(reverse("oauth_callback", args=[provider.id]),
                          {"code": "placeholder-code", "state": state or query["state"][0]})

    def sign_in(self, provider, claims=None, client=None):
        return self.finish(provider, self.start(provider, client), claims, client)

    def signed_in_user_id(self, client=None):
        return (client or self.client).session.get(SESSION_KEY)


@override_settings(BASE_URL=BASE_URL)
class OIDCSignInTests(OIDCClientMixin, TestCase):
    def setUp(self):
        self.idp = FakeIdP()
        running = self.idp.running()
        running.__enter__()
        self.addCleanup(running.__exit__, None, None, None)
        self.provider = make_provider()

    def assertRejected(self, resp):
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, OIDC_FAILED_MESSAGE)
        self.assertIsNone(self.signed_in_user_id())

    def test_start_redirects_with_pkce_nonce_and_configured_redirect_uri(self):
        with self.settings(ALLOWED_HOSTS=["testserver", "evil.example"]):
            resp = self.client.get(reverse("oauth_login", args=[self.provider.id]),
                                   HTTP_HOST="evil.example")
        location = urlparse(resp["Location"])
        query = parse_qs(location.query)
        self.assertEqual(f"{location.scheme}://{location.netloc}{location.path}", ISSUER + "/authorize")
        # The same URI as before ADR-0008, so provider registrations still match.
        self.assertEqual(query["redirect_uri"],
                         [f"{BASE_URL}/auth/idp/{self.provider.id}/oidc/callback"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertTrue(query["nonce"][0])
        self.assertTrue(query["state"][0])

    @override_settings(BASE_URL="")
    def test_production_without_base_url_refuses_to_start(self):
        with self.assertLogs("glidepath_app.views", "ERROR"):
            resp = self.client.get(reverse("oauth_login", args=[self.provider.id]))
        self.assertContains(resp, OIDC_FAILED_MESSAGE)

    def test_linked_user_signs_in_with_new_session_and_timeout(self):
        user = local_user(identity_provider=self.provider, external_provider_id="sub-1")
        before = self.client.session.session_key
        resp = self.sign_in(self.provider)
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        self.assertEqual(self.signed_in_user_id(), str(user.pk))
        self.assertNotEqual(self.client.session.session_key, before)
        self.assertEqual(self.client.session.get_expiry_age(),
                         SessionSettings.get_settings().session_timeout_minutes * 60)
        # PKCE: the token request carries the verifier; the client secret
        # goes in the Authorization header (client_secret_basic).
        body = parse_qs(self.idp.token_requests[-1].body)
        self.assertIn("code_verifier", body)
        self.assertIn("Authorization", self.idp.token_requests[-1].headers)

    def test_forged_signature_is_rejected(self):
        local_user(identity_provider=self.provider, external_provider_id="sub-1")
        self.idp.signing_key = FORGED_KEY
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRejected(self.sign_in(self.provider))

    def test_wrong_issuer_audience_nonce_or_expiry_is_rejected(self):
        local_user(identity_provider=self.provider, external_provider_id="sub-1")
        now = int(time.time())
        for claims in ({"iss": "https://other.example.com"},
                       {"aud": "someone-else"},
                       {"aud": "someone-else", "azp": CLIENT_ID},
                       {"nonce": "replayed-nonce"},
                       {"nonce": None},
                       {"exp": now - 3600, "iat": now - 7200},
                       {"sub": None}):
            with self.subTest(claims=claims), self.assertLogs("glidepath_app.views", "WARNING"):
                self.assertRejected(self.sign_in(self.provider, claims))

    def test_missing_id_token_is_rejected(self):
        local_user(identity_provider=self.provider, external_provider_id="sub-1")
        self.idp.send_id_token = False
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRejected(self.sign_in(self.provider))

    def test_state_mismatch_is_rejected(self):
        local_user(identity_provider=self.provider, external_provider_id="sub-1")
        start = self.start(self.provider)
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRejected(self.finish(self.provider, start, state="forged-state"))
        # A callback with no flow started at all.
        with self.assertLogs("glidepath_app.views", "WARNING"):
            resp = self.client.get(reverse("oauth_callback", args=[self.provider.id]),
                                   {"code": "c", "state": "s"})
        self.assertRejected(resp)

    def test_callback_with_a_trailing_slash_reaches_the_view(self):
        local_user(identity_provider=self.provider, external_provider_id="sub-1")
        start = self.start(self.provider)
        query = parse_qs(urlparse(start["Location"]).query)
        now = int(time.time())
        self.idp.claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": "sub-1", "iat": now,
                           "exp": now + 300, "nonce": query["nonce"][0]}
        resp = self.client.get(f"/auth/idp/{self.provider.id}/oidc/callback/",
                               {"code": "c", "state": query["state"][0]})
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)

    def test_state_from_another_provider_is_rejected(self):
        other = make_provider(name="Other IdP")
        local_user(identity_provider=self.provider, external_provider_id="sub-1")
        start = self.start(other)
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRejected(self.finish(self.provider, start))

    def test_discovery_naming_another_issuer_is_rejected(self):
        self.idp.discovery["issuer"] = "https://other.example.com"
        with self.assertLogs("glidepath_app.views", "WARNING"):
            resp = self.client.get(reverse("oauth_login", args=[self.provider.id]))
        self.assertContains(resp, OIDC_FAILED_MESSAGE)

    def test_provider_without_issuer_cannot_start(self):
        legacy = make_provider(name="Legacy IdP", issuer="")
        with self.assertLogs("glidepath_app.views", "WARNING"):
            resp = self.client.get(reverse("oauth_login", args=[legacy.id]))
        self.assertContains(resp, OIDC_FAILED_MESSAGE)
        self.assertNotContains(self.client.get(reverse("login")), "Legacy IdP")

    def test_disabled_provider_is_rejected(self):
        self.provider.disabled = True
        self.provider.save()
        with self.assertLogs("glidepath_app.views", "WARNING"):
            resp = self.client.get(reverse("oauth_login", args=[self.provider.id]))
        self.assertContains(resp, OIDC_FAILED_MESSAGE)

    def test_existing_email_never_links_automatically(self):
        for role in (User.ROLE_USER, User.ROLE_ADMIN):
            with self.subTest(role=role):
                User.objects.all().delete()
                self.provider.auto_provision_users = True
                self.provider.save()
                user = local_user(email="member@example.com", role=role)
                with self.assertLogs("glidepath_app.views", "WARNING"):
                    resp = self.sign_in(self.provider, {"email": "Member@Example.com",
                                                        "email_verified": True})
                self.assertRejected(resp)
                user.refresh_from_db()
                self.assertIsNone(user.identity_provider)
                self.assertEqual(user.external_provider_id, "")
                self.assertEqual(User.objects.count(), 1)

    def test_auto_provision_needs_a_verified_email(self):
        self.provider.auto_provision_users = True
        self.provider.save()
        for verified in (False, None, "false"):
            with self.subTest(verified=verified), self.assertLogs("glidepath_app.views", "WARNING"):
                self.assertRejected(self.sign_in(self.provider, {
                    "email": "new@example.com", "email_verified": verified}))
        self.assertFalse(User.objects.exists())

    def test_auto_provision_creates_a_regular_user(self):
        self.provider.auto_provision_users = True
        self.provider.save()
        local_user(username="new", email="taken@example.com")
        resp = self.sign_in(self.provider, {"email": "new@example.com", "email_verified": True,
                                            "name": "New Person"})
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        user = User.objects.get(email="new@example.com")
        self.assertEqual(self.signed_in_user_id(), str(user.pk))
        self.assertEqual(user.role, User.ROLE_USER)
        self.assertEqual(user.username, "new1")
        self.assertEqual(user.name, "New Person")
        self.assertEqual((user.identity_provider, user.external_provider_id), (self.provider, "sub-1"))
        self.assertFalse(user.has_usable_password())

    def test_no_account_and_no_auto_provision_is_rejected(self):
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRejected(self.sign_in(self.provider, {"email": "new@example.com",
                                                             "email_verified": True}))
        self.assertFalse(User.objects.exists())

    def test_disabled_linked_user_is_rejected(self):
        local_user(identity_provider=self.provider, external_provider_id="sub-1", disabled=True)
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRejected(self.sign_in(self.provider))

    def test_same_sub_at_another_provider_does_not_match(self):
        other = make_provider(name="Other IdP")
        local_user(identity_provider=other, external_provider_id="sub-1")
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRejected(self.sign_in(self.provider))

    def test_userinfo_fills_a_missing_email_for_the_same_subject(self):
        self.provider.auto_provision_users = True
        self.provider.save()
        self.idp.userinfo = {"sub": "sub-1", "email": "new@example.com", "email_verified": True}
        self.sign_in(self.provider)
        self.assertTrue(User.objects.filter(email="new@example.com").exists())

    def test_userinfo_for_another_subject_is_ignored(self):
        self.provider.auto_provision_users = True
        self.provider.save()
        self.idp.userinfo = {"sub": "sub-2", "email": "new@example.com", "email_verified": True}
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRejected(self.sign_in(self.provider))
        self.assertFalse(User.objects.exists())

    def test_sign_in_syncs_name_and_only_a_verified_free_email(self):
        user = local_user(identity_provider=self.provider, external_provider_id="sub-1")
        local_user(username="other", email="taken@example.com")
        self.sign_in(self.provider, {"email": "changed@example.com", "email_verified": False,
                                     "name": "Renamed"})
        user.refresh_from_db()
        self.assertEqual((user.email, user.name), ("member@example.com", "Renamed"))
        self.client.logout()
        self.sign_in(self.provider, {"email": "taken@example.com", "email_verified": True})
        user.refresh_from_db()
        self.assertEqual(user.email, "member@example.com")
        self.client.logout()
        self.sign_in(self.provider, {"email": "changed@example.com", "email_verified": True})
        user.refresh_from_db()
        self.assertEqual(user.email, "changed@example.com")


@override_settings(BASE_URL=BASE_URL)
class OIDCLinkTests(OIDCClientMixin, TestCase):
    def setUp(self):
        self.idp = FakeIdP()
        running = self.idp.running()
        running.__enter__()
        self.addCleanup(running.__exit__, None, None, None)
        self.provider = make_provider()
        self.admin = local_user(username="boss", email="boss@example.com", role=User.ROLE_ADMIN)

    def test_signed_in_admin_links_then_signs_in_with_the_provider(self):
        self.client.force_login(self.admin)
        resp = self.finish(self.provider, self.start(self.provider, link=True),
                           {"email": "someone-else@example.com"})
        self.assertRedirects(resp, reverse("settings"), fetch_redirect_response=False)
        self.admin.refresh_from_db()
        self.assertEqual((self.admin.identity_provider, self.admin.external_provider_id),
                         (self.provider, "sub-1"))
        self.assertIn("Linked", self.client.get(reverse("settings")).content.decode())
        # The link doesn't change the email, and the local password still works.
        self.assertEqual(self.admin.email, "boss@example.com")
        self.assertTrue(self.admin.check_password(PASSWORD))

        self.client.logout()
        self.sign_in(self.provider)
        self.assertEqual(self.signed_in_user_id(), str(self.admin.pk))

    def test_link_requires_sign_in(self):
        resp = self.client.post(reverse("oidc_link", args=[self.provider.id]))
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["Location"].startswith(reverse("login")))

    def test_link_rejects_a_login_linked_to_another_account(self):
        local_user(identity_provider=self.provider, external_provider_id="sub-1")
        self.client.force_login(self.admin)
        with self.assertLogs("glidepath_app.views", "WARNING"):
            resp = self.finish(self.provider, self.start(self.provider, link=True))
        self.assertRedirects(resp, reverse("settings"), fetch_redirect_response=False)
        self.admin.refresh_from_db()
        self.assertIsNone(self.admin.identity_provider)

    def test_link_finished_by_another_user_links_nobody(self):
        self.client.force_login(self.admin)
        start = self.start(self.provider, link=True)
        # Another signed-in user's session somehow carries the admin's
        # link flow: the callback must not link either account.
        member = local_user()
        member_client = Client()
        member_client.force_login(member)
        session = member_client.session
        for key, value in self.client.session.items():
            if key.startswith("_state_") or key == "oidc_link":
                session[key] = value
        session.save()
        with self.assertLogs("glidepath_app.views", "WARNING"):
            resp = self.finish(self.provider, start, client=member_client)
        self.assertEqual(resp.status_code, 302)
        member.refresh_from_db()
        self.admin.refresh_from_db()
        self.assertIsNone(member.identity_provider)
        self.assertIsNone(self.admin.identity_provider)

    # Step-up (re-authentication) before a link changes.

    def post_link(self, provider, password=None, client=None):
        data = {} if password is None else {"current_password": password}
        return (client or self.client).post(reverse("oidc_link", args=[provider.id]), data)

    def assertRefused(self, resp, client=None):
        """Sent back to Settings with a message, and no flow started."""
        client = client or self.client
        self.assertRedirects(resp, reverse("settings"), fetch_redirect_response=False)
        self.assertNotIn(LINK_SESSION_KEY, client.session)
        self.assertFalse(any(k.startswith("_state_") for k in client.session.keys()))
        self.assertContains(client.get(reverse("settings")), "Confirm it&#x27;s you first")

    def assertStartsFlow(self, resp):
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["Location"].startswith(ISSUER), resp["Location"])

    def test_link_without_step_up_is_refused(self):
        self.client.force_login(self.admin)
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRefused(self.post_link(self.provider))
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRefused(self.post_link(self.provider, "not-the-password"))
        self.admin.refresh_from_db()
        self.assertIsNone(self.admin.identity_provider)

    def test_link_with_step_up_starts_the_flow(self):
        self.client.force_login(self.admin)
        self.assertStartsFlow(self.post_link(self.provider, PASSWORD))
        self.assertIn(LINK_SESSION_KEY, self.client.session)

    def test_wrong_step_up_passwords_count_toward_the_lockout(self):
        self.client.force_login(self.admin)
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.post_link(self.provider, "not-the-password")
        self.assertEqual(AccessAttempt.objects.get().failures_since_start, 1)

    def test_replacing_an_existing_link_requires_step_up(self):
        other = make_provider(name="Other IdP")
        self.admin.identity_provider = other
        self.admin.external_provider_id = "sub-old"
        self.admin.save()
        self.client.force_login(self.admin)
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRefused(self.post_link(self.provider))
        self.admin.refresh_from_db()
        self.assertEqual((self.admin.identity_provider, self.admin.external_provider_id),
                         (other, "sub-old"))

        resp = self.finish(self.provider, self.start(self.provider, link=True))
        self.assertRedirects(resp, reverse("settings"), fetch_redirect_response=False)
        self.admin.refresh_from_db()
        self.assertEqual((self.admin.identity_provider, self.admin.external_provider_id),
                         (self.provider, "sub-1"))

    def test_another_users_step_up_cannot_link_this_account(self):
        # The member proves their own password; the flow links only the member.
        member = local_user()
        member_client = Client()
        member_client.force_login(member)
        resp = self.finish(self.provider, self.start(self.provider, member_client, link=True),
                           client=member_client)
        self.assertRedirects(resp, reverse("settings"), fetch_redirect_response=False)
        member.refresh_from_db()
        self.admin.refresh_from_db()
        self.assertEqual(member.identity_provider, self.provider)
        self.assertIsNone(self.admin.identity_provider)

    def test_someone_elses_password_is_not_a_step_up(self):
        local_user()  # the member's password is PASSWORD; the admin's is not
        self.admin.set_password("Admin-only-pw-4471")
        self.admin.save()
        self.client.force_login(self.admin)
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRefused(self.post_link(self.provider, PASSWORD))

    def oidc_only_user(self):
        user = User.objects.create_user("idp-only", "idp-only@example.com", None,
                                        identity_provider=self.provider,
                                        external_provider_id="sub-1")
        self.assertFalse(user.has_usable_password())
        return user

    def test_oidc_only_user_needs_a_recent_sign_in(self):
        user = self.oidc_only_user()
        self.sign_in(self.provider)
        self.assertEqual(self.signed_in_user_id(), str(user.pk))
        self.assertStartsFlow(self.post_link(self.provider))

        session = self.client.session
        for key in [k for k in session.keys() if k.startswith("_state_") or k == LINK_SESSION_KEY]:
            del session[key]  # the flow just started; check the next one only
        session[SIGNED_IN_AT_KEY] = time.time() - STEP_UP_SECONDS - 5
        session.save()
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRefused(self.post_link(self.provider))

    def test_oidc_only_session_without_a_sign_in_time_is_refused(self):
        self.client.force_login(self.oidc_only_user())
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRefused(self.post_link(self.provider))

    def test_password_sign_in_does_not_replace_the_password_step_up(self):
        self.client.post(reverse("login"), {"username": "boss", "password": PASSWORD})
        self.assertIn(SIGNED_IN_AT_KEY, self.client.session)
        with self.assertLogs("glidepath_app.views", "WARNING"):
            self.assertRefused(self.post_link(self.provider))

    def test_an_expired_link_flow_links_nothing_and_signs_nobody_in(self):
        self.client.force_login(self.admin)
        start = self.start(self.provider, link=True)
        session = self.client.session
        session[LINK_SESSION_KEY]["started"] -= LINK_FLOW_SECONDS + 5
        session.save()
        with self.assertLogs("glidepath_app.views", "WARNING"):
            resp = self.finish(self.provider, start)
        self.assertRedirects(resp, reverse("settings"), fetch_redirect_response=False)
        self.assertEqual(self.signed_in_user_id(), str(self.admin.pk))
        self.admin.refresh_from_db()
        self.assertIsNone(self.admin.identity_provider)
        self.assertContains(self.client.get(reverse("settings")), "Linking took too long")

    def test_settings_shows_the_link_with_an_unlink_action(self):
        self.admin.identity_provider = self.provider
        self.admin.external_provider_id = "sub-1"
        self.admin.save()
        self.client.force_login(self.admin)
        page = self.client.get(reverse("settings"))
        self.assertContains(page, "Linked provider: <strong>Example IdP</strong>")
        self.assertContains(page, f'formaction="{reverse("oidc_unlink")}"')
        self.assertContains(page, 'name="current_password"')

    def test_unlink_requires_step_up(self):
        self.admin.identity_provider = self.provider
        self.admin.external_provider_id = "sub-1"
        self.admin.save()
        self.client.force_login(self.admin)
        with self.assertLogs("glidepath_app.views", "WARNING"):
            resp = self.client.post(reverse("oidc_unlink"), {"current_password": "wrong"})
        self.assertRedirects(resp, reverse("settings"), fetch_redirect_response=False)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.identity_provider, self.provider)

        with self.assertLogs("glidepath_app.views", "INFO"):
            self.client.post(reverse("oidc_unlink"), {"current_password": PASSWORD})
        self.admin.refresh_from_db()
        self.assertIsNone(self.admin.identity_provider)
        self.assertEqual(self.admin.external_provider_id, "")
        self.assertContains(self.client.get(reverse("settings")), "Removed.")

    def test_oidc_only_user_cannot_unlink_their_only_sign_in(self):
        user = self.oidc_only_user()
        self.sign_in(self.provider)
        self.assertNotContains(self.client.get(reverse("settings")),
                               f'formaction="{reverse("oidc_unlink")}"')
        self.client.post(reverse("oidc_unlink"))
        user.refresh_from_db()
        self.assertEqual(user.identity_provider, self.provider)

    def test_unlink_needs_post_and_sign_in(self):
        self.assertEqual(self.client.post(reverse("oidc_unlink")).status_code, 302)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("oidc_unlink")).status_code, 405)

    def test_admin_can_unlink_in_the_user_form(self):
        member = local_user(identity_provider=self.provider, external_provider_id="sub-1")
        self.client.force_login(self.admin)
        page = self.client.get(reverse("user_edit", args=[member.id]))
        self.assertContains(page, "Remove the identity provider link")
        self.assertContains(page, "Example IdP")
        self.assertNotContains(self.client.get(reverse("user_add")), "Remove the identity provider link")
        self.client.post(reverse("user_edit", args=[member.id]), {
            "username": member.username, "email": member.email, "name": "",
            "role": "1", "unlink_identity_provider": "on"})
        member.refresh_from_db()
        self.assertIsNone(member.identity_provider)
        self.assertEqual(member.external_provider_id, "")


class SessionHardeningTests(TestCase):
    """Django auth sessions: fixation, per-request re-validation, roles, and
    the admin act-as selector (ADR-0007)."""

    def setUp(self):
        self.member = local_user()
        self.admin = local_user(username="boss", email="boss@example.com", role=User.ROLE_ADMIN)

    def login(self, remember=False, next_url=None, **extra):
        data = {"username": "member", "password": PASSWORD}
        if remember:
            data["remember_me"] = "on"
        if next_url:
            data["next"] = next_url
        return self.client.post(reverse("login"), data, **extra)

    def test_password_login_cycles_session_key(self):
        session = self.client.session
        session["pre_login"] = "x"
        session.save()
        before = self.client.session.session_key
        resp = self.login()
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        self.assertNotEqual(self.client.session.session_key, before)
        self.assertEqual(self.client.session[SESSION_KEY], str(self.member.pk))
        self.assertTrue(self.client.session.get_expire_at_browser_close())
        self.member.refresh_from_db()
        self.assertIsNotNone(self.member.last_login)

    def test_remember_me_uses_the_configured_timeout(self):
        self.login(remember=True)
        self.assertFalse(self.client.session.get_expire_at_browser_close())
        self.assertEqual(self.client.session.get_expiry_age(),
                         SessionSettings.get_settings().session_timeout_minutes * 60)

    def test_next_redirects_only_on_site(self):
        resp = self.login(next_url="/portfolios/")
        self.assertRedirects(resp, "/portfolios/", fetch_redirect_response=False)
        self.client.logout()
        resp = self.login(next_url="https://evil.example/phish")
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)

    def test_anonymous_requests_go_to_login(self):
        resp = self.client.get(reverse("portfolios"))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], reverse("login") + "?next=/portfolios/")

    def test_public_paths_need_no_login(self):
        self.assertEqual(self.client.get(reverse("login")).status_code, 200)
        self.assertEqual(self.client.get(reverse("healthz")).status_code, 200)
        self.assertEqual(self.client.post(reverse("nysaves_import_submit"), data="{}",
                                          content_type="text/plain").status_code, 401)

    def test_old_style_session_is_not_signed_in(self):
        # Sessions from before ADR-0008 hold user_id, not Django's auth keys.
        session = self.client.session
        session["user_id"] = str(self.admin.pk)
        session["is_admin"] = True
        session.save()
        resp = self.client.get(reverse("home"))
        self.assertEqual(resp.status_code, 302)

    def test_disabled_user_is_logged_out(self):
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)
        self.member.disabled = True
        self.member.save()
        resp = self.client.get(reverse("home"))
        self.assertRedirects(resp, reverse("login") + "?next=/", fetch_redirect_response=False)

    def test_deleted_user_is_logged_out(self):
        self.client.force_login(self.member)
        self.member.delete()
        resp = self.client.get(reverse("home"))
        self.assertRedirects(resp, reverse("login") + "?next=/", fetch_redirect_response=False)

    def test_demoted_admin_gets_403(self):
        self.client.force_login(self.admin)
        self.admin.role = User.ROLE_USER
        self.admin.save()
        resp = self.client.post(reverse("fund_provider_add"),
                                {"name": "X", "slug": "x", "price_source_url": "",
                                 "price_scraper": "", "notes": ""})
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(FundProvider.objects.filter(slug="x").exists())

    def test_session_admin_flag_is_ignored(self):
        self.client.force_login(self.member)
        session = self.client.session
        session["is_admin"] = True  # forged or left over from the old login code
        session.save()
        resp = self.client.post(reverse("fund_provider_add"),
                                {"name": "X", "slug": "x", "price_source_url": "",
                                 "price_scraper": "", "notes": ""})
        self.assertEqual(resp.status_code, 403)

    def test_auth_path_adds_one_user_query(self):
        # AuthenticationMiddleware loads the user once and the context
        # processor reuses it.
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.client.force_login(self.member)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(reverse("home")).status_code, 200)
        user_queries = [q for q in ctx.captured_queries
                        if 'FROM "glidepath_app_user"' in q["sql"]]
        self.assertEqual(len(user_queries), 1)

    def test_logout_needs_post_and_ends_the_session(self):
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(reverse("logout")).status_code, 405)
        resp = self.client.post(reverse("logout"))
        self.assertRedirects(resp, reverse("login"), fetch_redirect_response=False)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_select_user_requires_admin(self):
        self.client.force_login(self.member)
        resp = self.client.post(reverse("select_user", args=[self.admin.id]))
        self.assertEqual(resp.status_code, 403)
        self.assertNotIn("selected_user_id", self.client.session)

    def test_select_user_ignores_offsite_referer(self):
        self.client.force_login(self.admin)
        resp = self.client.post(reverse("select_user", args=[self.member.id]),
                                HTTP_REFERER="https://evil.example/phish")
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        self.assertEqual(self.client.session["selected_user_id"], str(self.member.id))

    def test_select_user_returns_to_same_site_referer(self):
        self.client.force_login(self.admin)
        resp = self.client.post(reverse("select_user", args=[self.member.id]),
                                HTTP_REFERER="http://testserver/portfolios/")
        self.assertRedirects(resp, "http://testserver/portfolios/",
                             fetch_redirect_response=False)

    def test_admin_acts_as_selected_user_and_member_cannot(self):
        from .models import Portfolio
        Portfolio.objects.create(user=self.member, name="member-portfolio")
        self.client.force_login(self.admin)
        self.client.post(reverse("select_user", args=[self.member.id]))
        self.assertContains(self.client.get(reverse("portfolios")), "member-portfolio")
        # A member's leftover selection is ignored.
        member_client = Client()
        member_client.force_login(local_user(username="m2", email="m2@example.com"))
        session = member_client.session
        session["selected_user_id"] = str(self.member.id)
        session.save()
        self.assertNotContains(member_client.get(reverse("portfolios")), "member-portfolio")


class LoginFailureTests(TestCase):
    """One message for every local failure, and django-axes throttling."""

    def setUp(self):
        self.member = local_user()

    def attempt(self, username="member", password=PASSWORD, client=None, **extra):
        return (client or self.client).post(reverse("login"),
                                            {"username": username, "password": password}, **extra)

    def test_every_failure_shows_the_same_message(self):
        local_user(username="off", email="off@example.com", disabled=True)
        oidc_only = User.objects.create_user("idp-only", "idp@example.com")
        self.assertFalse(oidc_only.has_usable_password())
        pages = []
        for username, password in (("nobody", PASSWORD), ("member", "wrong-password"),
                                   ("off", PASSWORD), ("idp-only", "")):
            with self.subTest(username=username):
                resp = self.attempt(username, password)
                self.assertEqual(resp.status_code, 200)
                self.assertContains(resp, LOGIN_FAILED_MESSAGE)
                self.assertNotIn(SESSION_KEY, self.client.session)
                body = resp.content.decode()
                pages.append(body[body.index("<form"):])
        # Only the CSRF token differs between the pages.
        import re
        strip = [re.sub(r'value="[^"]{40,}"', "", p) for p in pages]
        self.assertEqual(len(set(strip)), 1)

    def test_five_failures_lock_out_that_username_from_that_ip(self):
        for _ in range(5):
            self.attempt(password="wrong-password")
        resp = self.attempt()  # the right password, but locked out
        self.assertEqual(resp.status_code, 429)
        self.assertContains(resp, LOGIN_FAILED_MESSAGE, status_code=429)
        self.assertNotIn(SESSION_KEY, self.client.session)
        # The same username from another address, and another username from
        # this one, still sign in.
        other_ip = Client(REMOTE_ADDR="192.0.2.50")
        self.assertEqual(self.attempt(client=other_ip).status_code, 302)
        local_user(username="second", email="second@example.com")
        self.assertEqual(self.attempt("second").status_code, 302)

    def test_unknown_usernames_are_throttled_too(self):
        for _ in range(5):
            self.attempt("nobody", "wrong-password")
        self.assertEqual(self.attempt("nobody", "wrong-password").status_code, 429)

    def test_success_resets_the_count(self):
        for _ in range(4):
            self.attempt(password="wrong-password")
        self.assertEqual(self.attempt().status_code, 302)
        self.client.logout()
        for _ in range(4):
            self.attempt(password="wrong-password")
        self.assertEqual(self.attempt().status_code, 302)

    def test_client_ip_honors_only_the_trusted_proxy_count(self):
        from django.test import RequestFactory
        request = RequestFactory().get("/", REMOTE_ADDR="10.0.0.1",
                                       HTTP_X_FORWARDED_FOR="203.0.113.9, 198.51.100.7")
        with self.settings(TRUSTED_PROXY_COUNT=0):
            self.assertEqual(client_ip(request), "10.0.0.1")
        with self.settings(TRUSTED_PROXY_COUNT=1):
            self.assertEqual(client_ip(request), "198.51.100.7")
        with self.settings(TRUSTED_PROXY_COUNT=2):
            self.assertEqual(client_ip(request), "203.0.113.9")
        with self.settings(TRUSTED_PROXY_COUNT=3):
            self.assertEqual(client_ip(request), "10.0.0.1")

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_lockout_uses_the_forwarded_client_ip(self):
        for _ in range(5):
            self.attempt(password="wrong-password", HTTP_X_FORWARDED_FOR="203.0.113.9")
        self.assertEqual(self.attempt(HTTP_X_FORWARDED_FOR="203.0.113.9").status_code, 429)
        self.assertEqual(self.attempt(HTTP_X_FORWARDED_FOR="203.0.113.10").status_code, 302)


class PasswordChangeTests(TestCase):
    def setUp(self):
        self.member = local_user()

    def change(self, old, new, client=None, confirm=None):
        return (client or self.client).post(reverse("settings"), {
            "password_change_submit": "1", "old_password": old,
            "new_password1": new, "new_password2": confirm or new})

    def test_wrong_current_password_changes_nothing(self):
        self.client.force_login(self.member)
        resp = self.change("wrong-password", "Another-pw-5531")
        self.assertContains(resp, "Your old password was entered incorrectly")
        self.member.refresh_from_db()
        self.assertTrue(self.member.check_password(PASSWORD))

    def test_weak_or_mismatched_new_password_is_refused(self):
        self.client.force_login(self.member)
        for new, confirm in (("short", None), ("12345678901", None), ("Another-pw-5531", "Different-pw-5531")):
            with self.subTest(new=new):
                self.change(PASSWORD, new, confirm=confirm)
                self.member.refresh_from_db()
                self.assertTrue(self.member.check_password(PASSWORD))

    def test_change_keeps_this_session_and_ends_the_others(self):
        self.client.force_login(self.member)
        other = Client()
        other.force_login(self.member)
        self.assertEqual(other.get(reverse("home")).status_code, 200)

        resp = self.change(PASSWORD, "Another-pw-5531")
        self.assertContains(resp, "Password changed")
        self.member.refresh_from_db()
        self.assertTrue(self.member.check_password("Another-pw-5531"))
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)
        self.assertEqual(other.get(reverse("home")).status_code, 302)

    def test_admins_can_change_their_own_password(self):
        admin = local_user(username="boss", email="boss@example.com", role=User.ROLE_ADMIN)
        self.client.force_login(admin)
        self.change(PASSWORD, "Another-pw-5531")
        admin.refresh_from_db()
        self.assertTrue(admin.check_password("Another-pw-5531"))

    def test_users_without_a_local_password_get_no_form(self):
        user = User.objects.create_user("idp-only", "idp@example.com")
        self.client.force_login(user)
        self.assertNotContains(self.client.get(reverse("settings")), 'name="old_password"')
        self.change("", "Another-pw-5531")
        user.refresh_from_db()
        self.assertFalse(user.has_usable_password())

    def test_admin_resetting_a_password_ends_that_users_sessions(self):
        admin = local_user(username="boss", email="boss@example.com", role=User.ROLE_ADMIN)
        member_client = Client()
        member_client.force_login(self.member)
        self.client.force_login(admin)
        self.client.post(reverse("user_edit", args=[self.member.id]), {
            "username": "member", "email": "member@example.com", "name": "", "role": "1",
            "password": "Another-pw-5531"})
        self.member.refresh_from_db()
        self.assertTrue(self.member.check_password("Another-pw-5531"))
        self.assertEqual(member_client.get(reverse("home")).status_code, 302)
        # Resetting their own password keeps the admin signed in.
        self.client.post(reverse("user_edit", args=[admin.id]), {
            "username": "boss", "email": "boss@example.com", "name": "", "role": "0",
            "password": "Admin-pw-7720"})
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)

    def test_new_user_needs_a_valid_password(self):
        admin = local_user(username="boss", email="boss@example.com", role=User.ROLE_ADMIN)
        self.client.force_login(admin)
        for password in ("", "short"):
            with self.subTest(password=password):
                self.client.post(reverse("user_add"), {
                    "username": "new", "email": "new@example.com", "name": "", "role": "1",
                    "password": password})
                self.assertFalse(User.objects.filter(username="new").exists())
        self.client.post(reverse("user_add"), {
            "username": "new", "email": "new@example.com", "name": "", "role": "1",
            "password": "Another-pw-5531"})
        self.assertTrue(User.objects.get(username="new").check_password("Another-pw-5531"))


class UserModelTests(TestCase):
    def test_is_active_follows_disabled(self):
        user = local_user()
        self.assertTrue(user.is_active)
        user.disabled = True
        self.assertFalse(user.is_active)

    def test_create_superuser_makes_an_admin(self):
        admin = User.objects.create_superuser("root", "root@example.com", PASSWORD)
        self.assertTrue(admin.is_admin())
        self.assertTrue(admin.check_password(PASSWORD))


class AuthSettingsTests(TestCase):
    def test_base_url_and_proxy_count_come_from_the_environment(self):
        from .test_config import PROD_ENV, load_settings
        s = load_settings({**PROD_ENV, "GLIDEPATH_BASE_URL": "https://glidepath.example.com/",
                           "GLIDEPATH_TRUSTED_PROXY_COUNT": "1"})
        self.assertEqual(s["BASE_URL"], "https://glidepath.example.com")
        self.assertEqual(s["TRUSTED_PROXY_COUNT"], 1)
        defaults = load_settings({})
        self.assertEqual((defaults["BASE_URL"], defaults["TRUSTED_PROXY_COUNT"]), ("", 0))

    def test_base_url_must_be_scheme_and_host(self):
        from django.core.exceptions import ImproperlyConfigured
        from .test_config import load_settings
        for value in ("glidepath.example.com", "https://glidepath.example.com/app",
                      "https://glidepath.example.com?x=1", "ftp://glidepath.example.com"):
            with self.subTest(value=value), self.assertRaises(ImproperlyConfigured):
                load_settings({"GLIDEPATH_BASE_URL": value})

    def test_site_url_ignores_the_host_header(self):
        from django.core.exceptions import ImproperlyConfigured
        from django.test import RequestFactory
        from .auth import site_url
        request = RequestFactory().get("/", HTTP_HOST="testserver")
        with self.settings(BASE_URL=BASE_URL):
            self.assertEqual(site_url(request, "/x"), BASE_URL + "/x")
        with self.settings(BASE_URL="", DEBUG=True):
            self.assertEqual(site_url(request, "/x"), "http://testserver/x")
        with self.settings(BASE_URL="", DEBUG=False), self.assertRaises(ImproperlyConfigured):
            site_url(request, "/x")


class IdentityProviderFormTests(TestCase):
    def data(self, **overrides):
        data = {"name": "Example IdP", "type": "0", "issuer": ISSUER, "client_id": CLIENT_ID,
                "client_secret": "placeholder-secret", "email_path": "email", "name_path": "",
                "scopes": "openid email"}
        data.update(overrides)
        return data

    def test_issuer_https_and_openid_scope_are_required(self):
        from .forms import IdentityProviderForm
        self.assertTrue(IdentityProviderForm(data=self.data()).is_valid())
        for overrides in ({"issuer": ""}, {"issuer": "http://idp.example.com"},
                          {"scopes": "email profile"}):
            with self.subTest(overrides=overrides):
                self.assertFalse(IdentityProviderForm(data=self.data(**overrides)).is_valid())

    @override_settings(BASE_URL=BASE_URL)
    def test_edit_page_shows_the_callback_url(self):
        provider = make_provider()
        self.client.force_login(local_user(role=User.ROLE_ADMIN))
        resp = self.client.get(reverse("identity_provider_edit", args=[provider.id]))
        self.assertContains(resp, f"{BASE_URL}/auth/idp/{provider.id}/oidc/callback")
