"""Sign-in helpers shared by the views and django-axes (ADR-0008)."""

import ipaddress
import logging
import time

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.shortcuts import render

logger = logging.getLogger(__name__)

# Every failed local sign-in shows this, whatever the cause: unknown username,
# wrong password, disabled account, an account without a local password, or a
# lockout. Different messages would tell a guesser which usernames exist.
LOGIN_FAILED_MESSAGE = "Invalid username or password."

# Every failed identity-provider sign-in shows this; the log has the reason.
OIDC_FAILED_MESSAGE = "Sign-in with the identity provider failed. Ask an administrator for help."


def client_ip(request):
    """The client IP that login throttling counts attempts against.

    With GLIDEPATH_TRUSTED_PROXY_COUNT=n, the n-th address from the right of
    X-Forwarded-For: the client as the outermost trusted proxy saw it.
    Entries further left were sent by the client and can't be trusted.

    An IPv6 client counts as its /64 (the network address), because one
    client usually holds the whole /64. An IPv4-mapped IPv6 address counts
    as the IPv4 address.
    """
    address = request.META.get('REMOTE_ADDR')
    count = settings.TRUSTED_PROXY_COUNT
    if count > 0:
        forwarded = [part.strip() for part in request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')]
        forwarded = [part for part in forwarded if part]
        if len(forwarded) >= count:
            address = forwarded[-count]
    return _throttle_address(address)


def _throttle_address(address):
    try:
        ip = ipaddress.ip_address(address)
    except (TypeError, ValueError):
        return address
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f'{ip}/64', strict=False).network_address)
    return str(ip)


def client_str(username, ip_address, user_agent, path_info, request):
    """What django-axes writes in its log lines: no username (CLAUDE.md,
    "Logging rule")."""
    if isinstance(path_info, (tuple, list)):
        path_info = path_info[0] if path_info else ''
    return f'{{ip_address: "{ip_address}", path_info: "{path_info}"}}'


def login_page(request, error=None, status=200, next_url=None):
    from .models import IdentityProvider
    return render(request, 'glidepath_app/login.html', {
        'error': error,
        'next': next_url,
        # Providers without an issuer (saved before ADR-0008) can't sign in yet.
        'enabled_providers': IdentityProvider.objects.filter(disabled=False).exclude(issuer='').order_by('name'),
    }, status=status)


def lockout_response(request, response=None, credentials=None, *args, **kwargs):
    """django-axes lockout: the login page with the usual failure message."""
    return login_page(request, LOGIN_FAILED_MESSAGE, status=429)


def site_url(request, path):
    """Absolute URL for ``path`` on this site.

    Built from GLIDEPATH_BASE_URL, never from the request's Host header, so a
    forged Host can't reach an OIDC redirect_uri or the bookmarklet's submit
    URL. Development without the setting falls back to the request.
    """
    if settings.BASE_URL:
        return settings.BASE_URL + path
    if settings.DEBUG:
        return request.build_absolute_uri(path)
    raise ImproperlyConfigured('GLIDEPATH_BASE_URL must be set when GLIDEPATH_DEBUG is false.')


# Linking or unlinking an identity provider needs fresh proof that the person
# at the keyboard owns the account: the current password, or for users without
# one, a sign-in in this session within this many seconds.
STEP_UP_SECONDS = 10 * 60
SIGNED_IN_AT_KEY = 'signed_in_at'


def password_matches(request, user, password):
    """True if ``password`` is ``user``'s password.

    Checked through authenticate(), not check_password(), so django-axes
    counts wrong guesses and its lockouts apply here too (step-up, password
    change).
    """
    from django.contrib.auth import authenticate
    if not password:
        return False
    checked = authenticate(request, username=user.get_username(), password=password)
    return checked is not None and checked.pk == user.pk


def mark_signed_in(request):
    """Record when this session signed in (for step_up_ok)."""
    request.session[SIGNED_IN_AT_KEY] = time.time()


def step_up_ok(request, password):
    """True if the signed-in user just proved control of the account.

    Users with a local password must enter it; the check goes through
    authenticate(), so django-axes counts failures and lockouts apply. Users
    without one must have signed in to this session in the last
    STEP_UP_SECONDS.
    """
    user = request.user
    if user.has_usable_password():
        return password_matches(request, user, password)
    signed_in_at = request.session.get(SIGNED_IN_AT_KEY)
    return isinstance(signed_in_at, (int, float)) and time.time() - signed_in_at <= STEP_UP_SECONDS
