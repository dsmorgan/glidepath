"""The OIDC client secret is sent only when it is readable, and only over
https (#104). Every value here is a made-up placeholder."""
from django.test import TestCase, override_settings
from django.urls import reverse

from .auth import OIDC_FAILED_MESSAGE
from .encryption import UnreadableSecret
from .models import IdentityProvider
from .test_auth import BASE_URL, FakeIdP, OIDCClientMixin, local_user, make_provider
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
