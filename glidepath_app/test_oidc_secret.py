"""The OIDC client secret is sent only when it is readable, and only over
https (#104). Every value here is a made-up placeholder."""
import requests
from django.test import TestCase, override_settings
from django.urls import reverse

from .auth import OIDC_FAILED_MESSAGE
from .encryption import UnreadableSecret
from .models import IdentityProvider
from .test_auth import BASE_URL, ISSUER, FakeIdP, OIDCClientMixin, local_user, make_provider
from .test_secrets import write_raw_column

HTTP_ISSUER = "http://idp.example.com/app"


@override_settings(BASE_URL=BASE_URL)
class ClientSecretTests(OIDCClientMixin, TestCase):
    def setUp(self):
        self.idp = FakeIdP()
        running = self.idp.running()
        running.__enter__()
        self.addCleanup(running.__exit__, None, None, None)
        self.provider = make_provider()

    def assertRefused(self, reason, provider=None):
        provider = provider or self.provider
        with self.assertLogs("glidepath_app.views", "WARNING") as logs:
            resp = self.client.get(reverse("oauth_login", args=[provider.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, OIDC_FAILED_MESSAGE)
        self.assertIn(reason, "\n".join(logs.output))
        self.assertEqual(self.idp.token_requests, [])

    def test_unreadable_secret_is_never_sent(self):
        # Ciphertext no configured key decrypts (a lost GLIDEPATH_ENCRYPTION_KEY).
        write_raw_column(IdentityProvider, "client_secret", self.provider.pk, "enc:not-a-fernet-token")
        provider = IdentityProvider.objects.get(pk=self.provider.pk)
        self.assertIsInstance(provider.client_secret, UnreadableSecret)
        self.assertRefused("client secret unreadable")
        self.assertEqual(self.idp.urls, [])  # not even discovery

    def test_empty_secret_is_refused(self):
        self.provider.client_secret = ""
        self.provider.save()
        self.assertRefused("provider has no client secret")
        self.assertEqual(self.idp.urls, [])

    def test_http_endpoints_are_refused(self):
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri", "userinfo_endpoint"):
            with self.subTest(key=key):
                original = self.idp.discovery[key]
                self.idp.discovery[key] = original.replace("https://", "http://")
                try:
                    self.assertRefused(f"{key} is not https")
                finally:
                    self.idp.discovery[key] = original

    def test_missing_required_endpoint_is_refused(self):
        del self.idp.discovery["token_endpoint"]
        self.assertRefused("discovery document lacks token_endpoint")

    def test_missing_userinfo_endpoint_is_allowed(self):
        del self.idp.discovery["userinfo_endpoint"]
        user = local_user(identity_provider=self.provider, external_provider_id="sub-1")
        self.sign_in(self.provider, {"email": user.email})
        self.assertEqual(self.signed_in_user_id(), str(user.pk))

    def test_http_token_endpoint_at_callback_gets_no_secret(self):
        # Discovery changed between start and callback: the callback reloads
        # it and refuses before the token request.
        start = self.start(self.provider)
        self.idp.discovery["token_endpoint"] = HTTP_ISSUER + "/token"
        with self.assertLogs("glidepath_app", "WARNING"):
            resp = self.finish(self.provider, start)
        self.assertContains(resp, OIDC_FAILED_MESSAGE)
        self.assertEqual(self.idp.token_requests, [])
        self.assertIsNone(self.signed_in_user_id())


@override_settings(BASE_URL=BASE_URL)
class HttpIssuerTests(TestCase):
    """A local test provider on http works only with DEBUG on."""

    def setUp(self):
        self.idp = FakeIdP(issuer=HTTP_ISSUER)
        running = self.idp.running()
        running.__enter__()
        self.addCleanup(running.__exit__, None, None, None)
        self.provider = make_provider(issuer=HTTP_ISSUER)

    def test_refused_without_debug(self):
        with self.assertLogs("glidepath_app.views", "WARNING") as logs:
            resp = self.client.get(reverse("oauth_login", args=[self.provider.id]))
        self.assertContains(resp, OIDC_FAILED_MESSAGE)
        self.assertIn("issuer is not https", "\n".join(logs.output))
        self.assertEqual(self.idp.urls, [])

    @override_settings(DEBUG=True)
    def test_allowed_with_debug(self):
        resp = self.client.get(reverse("oauth_login", args=[self.provider.id]))
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["Location"].startswith(HTTP_ISSUER + "/authorize"))


class RedirectingIdP(FakeIdP):
    """A provider whose https URLs can redirect elsewhere. Any URL under
    ``/moved`` (http or https) is served as the https URL without it, so a
    client that follows a redirect to http would succeed; ``insecure``
    records every http request that reached the provider."""

    def __init__(self):
        super().__init__()
        self.redirects = {}
        self.insecure = []

    def send(self, adapter, request, **kwargs):
        url = request.url
        if url in self.redirects:
            self.urls.append(url)
            status, location = self.redirects[url]
            response = requests.Response()
            response.status_code = status
            response.headers["Location"] = location
            response._content = b""
            response._content_consumed = True
            response.url = url
            response.request = request
            return response
        if "/moved" in url:
            if url.startswith("http://"):
                self.insecure.append(url)
            request.url = "https://" + url.split("://", 1)[1].replace("/moved", "", 1)
        return super().send(adapter, request, **kwargs)


def moved(url, scheme="http"):
    """The same provider URL under /moved, with the given scheme."""
    return f"{scheme}://idp.example.com/moved" + url[len("https://idp.example.com"):]


@override_settings(BASE_URL=BASE_URL)
class RedirectTests(OIDCClientMixin, TestCase):
    """Discovery, JWKS, token, and userinfo requests never follow a redirect
    to http (allowed with DEBUG on)."""

    def setUp(self):
        self.idp = RedirectingIdP()
        running = self.idp.running()
        running.__enter__()
        self.addCleanup(running.__exit__, None, None, None)
        self.provider = make_provider()
        self.user = local_user(identity_provider=self.provider, external_provider_id="sub-1")
        self.discovery_url = ISSUER + "/.well-known/openid-configuration"

    def assertSignInRefused(self, resp):
        self.assertContains(resp, OIDC_FAILED_MESSAGE)
        self.assertIsNone(self.signed_in_user_id())
        self.assertEqual(self.idp.insecure, [])

    def test_discovery_redirect_to_http_is_refused(self):
        self.idp.redirects[self.discovery_url] = (301, moved(self.discovery_url))
        with self.assertLogs("glidepath_app.views", "WARNING") as logs:
            resp = self.client.get(reverse("oauth_login", args=[self.provider.id]))
        self.assertSignInRefused(resp)
        self.assertIn("non-https", "\n".join(logs.output))

    def test_discovery_redirect_to_https_is_followed(self):
        self.idp.redirects[self.discovery_url] = (301, moved(self.discovery_url, "https"))
        self.sign_in(self.provider)
        self.assertEqual(self.signed_in_user_id(), str(self.user.pk))

    def test_relative_redirect_stays_https(self):
        self.idp.redirects[self.discovery_url] = (302, "/moved/app/.well-known/openid-configuration")
        self.sign_in(self.provider)
        self.assertEqual(self.signed_in_user_id(), str(self.user.pk))

    def test_jwks_redirect_to_http_is_refused(self):
        jwks = self.idp.discovery["jwks_uri"]
        self.idp.redirects[jwks] = (301, moved(jwks))
        with self.assertLogs("glidepath_app", "WARNING"):
            resp = self.sign_in(self.provider)
        self.assertSignInRefused(resp)

    def test_token_redirect_to_http_never_resends_the_secret(self):
        # client_secret_post puts the secret in the body, which a 307 or 308
        # resends as is.
        self.idp.discovery["token_endpoint_auth_methods_supported"] = ["client_secret_post"]
        token = self.idp.discovery["token_endpoint"]
        for status in (307, 308):
            with self.subTest(status=status):
                self.idp.redirects[token] = (status, moved(token))
                with self.assertLogs("glidepath_app", "WARNING") as logs:
                    resp = self.sign_in(self.provider)
                self.assertSignInRefused(resp)
                self.assertEqual(self.idp.token_requests, [])
                self.assertIn("non-https", "\n".join(logs.output))

    def test_userinfo_redirect_to_http_is_refused(self):
        # No email in the ID token, so the callback asks userinfo.
        self.user.delete()
        self.provider.auto_provision_users = True
        self.provider.save()
        userinfo = self.idp.discovery["userinfo_endpoint"]
        self.idp.redirects[userinfo] = (302, moved(userinfo))
        self.idp.userinfo = {"sub": "sub-1", "email": "new@example.com", "email_verified": True}
        with self.assertLogs("glidepath_app", "WARNING"):
            resp = self.sign_in(self.provider)
        self.assertSignInRefused(resp)

    @override_settings(DEBUG=True)
    def test_debug_follows_http_redirects(self):
        self.idp.redirects[self.discovery_url] = (301, moved(self.discovery_url))
        self.sign_in(self.provider)
        self.assertEqual(self.signed_in_user_id(), str(self.user.pk))
        self.assertTrue(self.idp.insecure)
