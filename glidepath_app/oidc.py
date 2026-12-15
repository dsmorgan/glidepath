"""OpenID Connect sign-in through Authlib (ADR-0008).

Authlib reads each provider's discovery document, runs the authorization-code
flow with PKCE, and checks the ID token's signature, ``iss``, ``aud``,
``nonce``, and expiry. This module decides what a verified token may do:

- A token whose provider plus ``sub`` matches a user signs that user in.
- Otherwise, if any account already uses the token's email, sign-in fails.
  Nothing links by email, admins included: a signed-in user links a provider
  login from Settings, which proves control of both.
- Otherwise, if the provider auto-provisions and the email is verified, a
  regular user is created.

Logs carry internal ids (user and provider ``pk``) and fixed reasons only,
never usernames, email addresses, names, claims, or provider URLs (CLAUDE.md,
"Logging rule").
"""

import logging
import re
import time
from urllib.parse import urljoin

import requests
from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.django_client import DjangoOAuth2App, DjangoIntegration
from authlib.integrations.requests_client import OAuth2Session
from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import HttpResponseRedirect
from django.urls import reverse
from joserfc.errors import JoseError

from .auth import site_url
from .encryption import UnreadableSecret
from .models import IdentityProvider, User

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = 15
LINK_SESSION_KEY = 'oidc_link'
# A link flow must finish this many seconds after the user confirmed it.
LINK_FLOW_SECONDS = 10 * 60


class SignInError(Exception):
    """A sign-in or link attempt that must fail.

    ``reason`` is a fixed phrase for the log; it never carries user data.
    """

    def __init__(self, reason, user_id=None):
        super().__init__(reason)
        self.reason = reason
        self.user_id = user_id


def _require_https(url, what):
    """Refuse a provider URL that isn't https (http is allowed with DEBUG on,
    for a local test provider)."""
    if not isinstance(url, str) or not url:
        raise SignInError(f'discovery document lacks {what}')
    if url.startswith('https://') or (settings.DEBUG and url.startswith('http://')):
        return
    raise SignInError(f'{what} is not https')


def _refuse_insecure_redirect(response, *args, **kwargs):
    """requests response hook: stop before following a redirect to a
    non-https URL (allowed with DEBUG on). requests runs it on every
    response, before it follows the redirect, so an https discovery, JWKS,
    token, or userinfo URL that redirects to http never reaches http: no
    attacker-served keys, and a 307/308 can't resend a client_secret_post
    body (or the Authorization header) in cleartext."""
    if not response.is_redirect or settings.DEBUG:
        return response
    target = urljoin(response.url, response.headers.get('location', ''))
    if not target.startswith('https://'):
        response.close()
        raise SignInError('provider redirected to a non-https URL')
    return response


class _HttpsOnlySession(OAuth2Session):
    """The session class for every request Authlib makes for a provider."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.hooks['response'].append(_refuse_insecure_redirect)


def _client(provider):
    if not provider.issuer:
        raise SignInError('provider has no issuer URL')
    if 'openid' not in provider.scopes.split():
        raise SignInError('provider scopes lack openid')
    secret = provider.client_secret
    if isinstance(secret, UnreadableSecret):
        # Never send '' (or anything) in place of a secret no key decrypts.
        raise SignInError('client secret unreadable (check GLIDEPATH_ENCRYPTION_KEY)')
    if not str(secret):
        raise SignInError('provider has no client secret')
    _require_https(provider.issuer, 'issuer')
    name = f'idp-{provider.pk}'
    client = DjangoOAuth2App(
        DjangoIntegration(name),
        name=name,
        client_id=provider.client_id,
        client_secret=str(secret),
        server_metadata_url=provider.issuer.rstrip('/') + '/.well-known/openid-configuration',
        client_kwargs={
            'scope': provider.scopes,
            'code_challenge_method': 'S256',
            'default_timeout': HTTP_TIMEOUT,
        },
    )
    client.client_cls = _HttpsOnlySession
    metadata = client.load_server_metadata()
    # The discovery document must name the issuer the admin configured, or a
    # different provider could answer for it.
    issuer = metadata.get('issuer') or ''
    if issuer.rstrip('/') != provider.issuer.rstrip('/'):
        raise SignInError('discovery document names a different issuer')
    # The client secret goes to the token endpoint, and the ID token's keys
    # and claims come from the others: none of them may be plain http.
    for key in ('authorization_endpoint', 'token_endpoint', 'jwks_uri'):
        _require_https(metadata.get(key), key)
    if metadata.get('userinfo_endpoint'):
        _require_https(metadata['userinfo_endpoint'], 'userinfo_endpoint')
    # client_secret_basic unless the provider only accepts client_secret_post.
    methods = metadata.get('token_endpoint_auth_methods_supported') or ['client_secret_basic']
    if 'client_secret_basic' not in methods and 'client_secret_post' in methods:
        client.client_kwargs['token_endpoint_auth_method'] = 'client_secret_post'
    return client, metadata


def redirect_uri(request, provider):
    return site_url(request, reverse('oauth_callback', args=[provider.pk]))


def start(request, provider, link_user=None):
    """Return the redirect to the provider's authorization endpoint.

    With ``link_user``, the callback links the provider login to that
    (signed-in) user instead of signing anyone in.
    """
    client, _metadata = _client(provider)
    uri = redirect_uri(request, provider)
    rv = client.create_authorization_url(uri)
    client.save_authorize_data(request, redirect_uri=uri, **rv)
    if link_user is not None:
        request.session[LINK_SESSION_KEY] = {
            'state': rv['state'], 'user_id': str(link_user.pk), 'started': time.time(),
        }
    else:
        request.session.pop(LINK_SESSION_KEY, None)
    return HttpResponseRedirect(rv['url'])


def _get_path(data, path):
    value = data
    for key in (path or '').split('.'):
        if not key:
            return None
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


# Error codes from RFC 6749 (4.1.2.1, 5.2), OpenID Connect Core (3.1.2.6), and
# Authlib's own client errors. The ?error= parameter on the callback comes
# from whoever sent the browser there, so anything else logs as "other".
KNOWN_OAUTH_ERRORS = frozenset({
    'invalid_request', 'unauthorized_client', 'access_denied', 'unsupported_response_type',
    'invalid_scope', 'server_error', 'temporarily_unavailable', 'invalid_client',
    'invalid_grant', 'unsupported_grant_type', 'interaction_required', 'login_required',
    'account_selection_required', 'consent_required', 'invalid_request_uri',
    'invalid_request_object', 'request_not_supported', 'request_uri_not_supported',
    'registration_not_supported', 'mismatching_state', 'missing_token', 'token_expired',
    'invalid_token', 'missing_request_token', 'unsupported_token_type',
})


def _oauth_error_code(exc):
    return exc.error if exc.error in KNOWN_OAUTH_ERRORS else 'other'


def discard_flow(request, provider):
    """Forget the Authlib state this callback carries, so a replay of the
    same callback URL can't run the flow again."""
    state = request.GET.get('state')
    if state:
        DjangoIntegration(f'idp-{provider.pk}').clear_state_data(request.session, state)


def verified_claims(request, provider):
    """Finish the code flow and return the verified ID token's claims.

    Raises SignInError for anything Authlib or the provider rejects.
    """
    try:
        client, metadata = _client(provider)
        token = client.authorize_access_token(request, claims_options={
            'iss': {'essential': True, 'value': metadata['issuer']},
            'aud': {'essential': True, 'value': provider.client_id},
            'sub': {'essential': True},
            'exp': {'essential': True},
        })
        claims = token.get('userinfo')
        if not claims:
            raise SignInError('token response has no ID token')
        claims = dict(claims)
        # Some providers leave email and name out of the ID token. The
        # userinfo endpoint fills the gaps if it vouches for the same subject.
        if _get_path(claims, provider.email_path) is None and metadata.get('userinfo_endpoint'):
            info = dict(client.userinfo(token=token))
            if info.get('sub') == claims['sub']:
                claims = {**info, **claims}
        return claims
    except SignInError:
        raise
    except OAuthError as exc:
        raise SignInError(
            f'provider or state error ({type(exc).__name__}: {_oauth_error_code(exc)})') from None
    except JoseError as exc:
        # joserfc descriptions are fixed strings that name at most a claim;
        # drop anything else (control characters, long text) anyway.
        description = re.sub(r'[^ -~]', '?', str(exc.description or ''))[:80]
        raise SignInError(f'ID token rejected ({type(exc).__name__}: {description})') from None
    except (requests.RequestException, ValueError, KeyError) as exc:
        raise SignInError(f'provider request failed ({type(exc).__name__})') from None


def _email_verified(claims):
    value = claims.get('email_verified')
    return value is True or (isinstance(value, str) and value.lower() == 'true')


def _new_username(email):
    base = re.sub(r'[^\w.@+-]', '', email.split('@')[0])[:140] or 'user'
    username, counter = base, 1
    while User.objects.filter(username=username).exists():
        username = f'{base}{counter}'
        counter += 1
    return username


def sign_in_user(provider, claims):
    """The user a verified token signs in, per the rules in the module
    docstring. Raises SignInError otherwise."""
    sub = str(claims['sub'])
    email = _get_path(claims, provider.email_path)
    email = email.strip() if isinstance(email, str) else ''
    name = _get_path(claims, provider.name_path) if provider.name_path else None
    name = name.strip() if isinstance(name, str) else ''
    verified = _email_verified(claims)

    user = User.objects.filter(identity_provider=provider, external_provider_id=sub).first()
    if user is not None:
        if not user.is_active:
            raise SignInError('account is disabled', user.pk)
        changed = []
        if name and name != user.name:
            user.name = name
            changed.append('name')
        if (email and verified and email != user.email
                and not User.objects.filter(email__iexact=email).exclude(pk=user.pk).exists()):
            user.email = email
            changed.append('email')
        if changed:
            user.save(update_fields=changed + ['updated_at'])
        return user

    if not email:
        raise SignInError('no linked account and no email claim')
    existing = User.objects.filter(email__iexact=email).first()
    if existing is not None:
        raise SignInError('no linked account; the email belongs to an existing account, '
                          'which must link from Settings', existing.pk)
    if not provider.auto_provision_users:
        raise SignInError('no linked account and auto-provisioning is off')
    if not verified:
        raise SignInError('no linked account and the email is not verified')
    try:
        with transaction.atomic():
            user = User(
                username=_new_username(email), email=email, name=name or email,
                identity_provider=provider, external_provider_id=sub, role=User.ROLE_USER,
            )
            user.set_unusable_password()
            user.save()
    except IntegrityError:
        raise SignInError('auto-provisioning collided with an existing account') from None
    logger.info('OIDC: provisioned user %s from provider %s', user.pk, provider.pk)
    return user


def link_user(user, provider, claims):
    """Link a verified provider login to the signed-in ``user``."""
    sub = str(claims['sub'])
    taken = (User.objects.filter(identity_provider=provider, external_provider_id=sub)
             .exclude(pk=user.pk).first())
    if taken is not None:
        raise SignInError('that provider login is linked to another account', taken.pk)
    user.identity_provider = provider
    user.external_provider_id = sub
    user.save(update_fields=['identity_provider', 'external_provider_id', 'updated_at'])
    return user


def pending_link(request):
    """The link flow this callback finishes, if any: ``(True, user_id)``,
    or ``(True, None)`` when the flow is older than LINK_FLOW_SECONDS, or
    ``(False, None)`` for a sign-in."""
    data = request.session.pop(LINK_SESSION_KEY, None)
    if not isinstance(data, dict) or data.get('state') != request.GET.get('state'):
        return False, None
    started = data.get('started')
    if not isinstance(started, (int, float)) or time.time() - started > LINK_FLOW_SECONDS:
        return True, None
    return True, data.get('user_id')


def enabled_provider(provider_id):
    return IdentityProvider.objects.filter(pk=provider_id, disabled=False).first()
