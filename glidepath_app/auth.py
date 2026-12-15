"""Sign-in helpers shared by the views and django-axes (ADR-0008)."""

import ipaddress
import logging
import secrets
import time

from django.conf import settings
from django.core import signing
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import F
from django.shortcuts import render
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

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


# Device cookie (OWASP "device cookie" pattern): set on every successful
# sign-in. A login attempt that carries a valid one for the same user skips
# the username-wide lock (throttle.ThrottleHandler) but not the
# per-(username, IP) lock, so an attacker spraying guesses from many addresses
# can't lock a user out of the browsers they already use.
#
# The signed value holds the user id, a random per-device nonce, and an HMAC
# binding both to the user's session auth hash (which changes with the
# password) and provider link. A password change, an admin reset, or a link
# change therefore revokes every device cookie for that user. throttle.py
# also stops honoring one nonce after DEVICE_FAILURE_LIMIT failures.
# Logout keeps the cookie: it only marks a browser the user has signed in
# from and grants nothing without the password.
DEVICE_COOKIE = 'glidepath_device'
DEVICE_COOKIE_SALT = 'glidepath.auth.device'
DEVICE_COOKIE_MAX_AGE = 90 * 24 * 60 * 60


def _device_binding(user, nonce):
    return salted_hmac(
        'glidepath.auth.device-binding',
        f'{nonce}:{user.get_session_auth_hash()}:{user.identity_provider_id or ""}:'
        f'{user.external_provider_id}',
    ).hexdigest()


def set_device_cookie(response, user):
    """Issue a fresh device cookie (new nonce) for ``user``."""
    nonce = secrets.token_urlsafe(16)
    response.set_cookie(
        DEVICE_COOKIE,
        signing.dumps({'u': str(user.pk), 'n': nonce, 'h': _device_binding(user, nonce)},
                      salt=DEVICE_COOKIE_SALT),
        max_age=DEVICE_COOKIE_MAX_AGE,
        httponly=True,
        secure=settings.SESSION_COOKIE_SECURE,
        samesite='Lax',
    )
    return response


def device_for(request, username):
    """``(user, nonce)`` if the request carries a valid device cookie for the
    user named ``username``; otherwise ``None``."""
    from .models import User
    value = request.COOKIES.get(DEVICE_COOKIE)
    if not value or not username:
        return None
    try:
        data = signing.loads(value, salt=DEVICE_COOKIE_SALT, max_age=DEVICE_COOKIE_MAX_AGE)
    except signing.BadSignature:
        return None
    if not isinstance(data, dict):
        return None
    user_id, nonce, binding = data.get('u'), data.get('n'), data.get('h')
    if not all(isinstance(v, str) and v for v in (user_id, nonce, binding)):
        return None
    try:
        user = User.objects.get(pk=user_id, username=username)
    except (User.DoesNotExist, ValueError, ValidationError):
        return None
    if not constant_time_compare(binding, _device_binding(user, nonce)):
        return None
    return user, nonce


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


# Wrong current passwords one signed-in session may enter (step-up, password
# change) before it is signed out. The per-(username, IP) lock applies too;
# the username-wide lock doesn't (throttle.is_exempt). The count lives in the
# database (StepUpFailure), not the session or a cache: gunicorn runs several
# worker processes, and parallel requests would each read the same session.
SESSION_PASSWORD_FAILURE_LIMIT = 5


def reserve_password_attempt(request, user):
    """Count one current-password attempt for this session before checking
    it, atomically, and return this attempt's number (1 for the first).

    The count is a StepUpFailure row tied to the session row, so it ends
    with the session and never by age."""
    from django.contrib.sessions.models import Session
    from .models import StepUpFailure
    if not request.session.session_key:
        request.session.save()
    key = request.session.session_key
    # A parallel request may already have signed this session out (and its
    # row went with it): refuse rather than start a fresh count.
    gone = SESSION_PASSWORD_FAILURE_LIMIT + 1
    if not Session.objects.filter(session_key=key).exists():
        return gone
    try:
        with transaction.atomic():
            row, _ = StepUpFailure.objects.get_or_create(session_id=key, defaults={'user': user})
            # The UPDATE takes the write lock until commit, so this
            # transaction reads its own increment and no other.
            StepUpFailure.objects.filter(pk=row.pk).update(
                attempts=F('attempts') + 1, last_attempt=timezone.now())
            return StepUpFailure.objects.values_list('attempts', flat=True).get(pk=row.pk)
    except IntegrityError:  # the session row vanished mid-transaction
        return gone


def _sign_out_after_failures(request, user, attempts):
    from django.contrib.auth import logout
    logger.warning('Signed out user %s after %d wrong current passwords in one session',
                   user.pk, attempts)
    logout(request)


def password_matches(request, user, password):
    """True if ``password`` is ``user``'s password, for a session already
    signed in as ``user`` (step-up, password change).

    Checked through authenticate(), not check_password(), so django-axes
    counts wrong guesses and its lockouts apply. Each attempt is reserved
    first (reserve_password_attempt); once a session has used
    SESSION_PASSWORD_FAILURE_LIMIT attempts without a success, it is signed
    out and further attempts never reach authenticate(). Callers redirect to
    the login page when request.user is no longer signed in.
    """
    from django.contrib.auth import authenticate
    from .models import StepUpFailure
    attempt = reserve_password_attempt(request, user)
    if attempt > SESSION_PASSWORD_FAILURE_LIMIT:
        _sign_out_after_failures(request, user, attempt - 1)
        return False
    checked = None
    if password:
        checked = authenticate(request, username=user.get_username(), password=password)
    if checked is not None and checked.pk == user.pk:
        StepUpFailure.objects.filter(session_id=request.session.session_key).delete()
        return True
    if attempt >= SESSION_PASSWORD_FAILURE_LIMIT:
        _sign_out_after_failures(request, user, attempt)
    return False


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
