"""Login throttling on top of django-axes (ADR-0008).

Axes locks one username + client IP pair after AXES_FAILURE_LIMIT failures.
That alone gives an attacker with many addresses (a botnet, or the 2^64
addresses of one IPv6 /64 before auth.client_ip folded them) unlimited
guesses at one username. ThrottleHandler adds a second, higher limit per
username across every address: AXES_USERNAME_FAILURE_LIMIT failures within
AXES_USERNAME_WINDOW.

The username lock never applies to (see is_exempt):
- a session already signed in as that user (step-up, password change),
  which auth.password_matches signs out after a few wrong passwords;
- a login that carries a valid device cookie for that user (auth.py),
  until that cookie has DEVICE_FAILURE_LIMIT failures in the window.
Both still hit the per-(username, IP) lock.

The username lock is time-bounded. Only failures made while the username
wasn't locked count, so hammering a locked account doesn't extend the lock:
it ends once the oldest counted failure is AXES_USERNAME_WINDOW old. An
attacker can renew it by guessing again (see ADR-0008, "Remaining risk").
`manage.py axes_reset_username <username>` clears it early.
"""

import logging

from axes.handlers.database import AxesDatabaseHandler
from axes.helpers import get_client_username
from axes.models import AccessFailureLog
from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils import timezone

from .auth import device_for
from .models import SignInDeviceFailure

logger = logging.getLogger(__name__)


def _window_start():
    return timezone.now() - settings.AXES_USERNAME_WINDOW


def username_failures(username):
    """Failures for ``username`` in the window, from any address, made while
    the username wasn't locked."""
    if not username:
        return 0
    return AccessFailureLog.objects.filter(
        username=username, locked_out=False, attempt_time__gte=_window_start()).count()


# Failed sign-ins one device cookie may carry within the window before it
# stops exempting its holder from the username-wide lock.
DEVICE_FAILURE_LIMIT = 10


def device_failures(nonce):
    return SignInDeviceFailure.objects.filter(
        nonce=nonce, attempt_time__gte=_window_start()).count()


def username_locked(username):
    return username_failures(username) >= settings.AXES_USERNAME_FAILURE_LIMIT


def is_exempt(request, username):
    """True if this attempt comes from somewhere the user already proved
    control: their own signed-in session, or a device cookie for them."""
    if not username:
        return False
    user = getattr(request, 'user', None)
    if user is not None and user.is_authenticated and user.get_username() == username:
        return True
    device = device_for(request, username)
    return device is not None and device_failures(device[1]) < DEVICE_FAILURE_LIMIT


class ThrottleHandler(AxesDatabaseHandler):
    def is_locked(self, request, credentials=None):
        if super().is_locked(request, credentials):
            return True
        username = get_client_username(request, credentials)
        return username_locked(username) and not is_exempt(request, username)

    def user_login_failed(self, sender, credentials, request=None, **kwargs):
        # The failure log row the parent writes records whether this attempt
        # was made during a lockout (request.axes_locked_out), so attempts
        # refused by the username lock don't count toward it.
        super().user_login_failed(sender, credentials, request=request, **kwargs)
        if request is None:
            return
        username = get_client_username(request, credentials)
        AccessFailureLog.objects.filter(attempt_time__lt=_window_start()).delete()
        SignInDeviceFailure.objects.filter(attempt_time__lt=_window_start()).delete()
        device = device_for(request, username)
        if device is not None:
            SignInDeviceFailure.objects.create(user=device[0], nonce=device[1])
        if (not getattr(request, 'axes_locked_out', False) and username_locked(username)
                and not is_exempt(request, username)):
            user_id = get_user_model().objects.filter(username=username).values_list(
                'pk', flat=True).first()
            logger.warning('Username-wide sign-in lock: user %s, %d failures from any address '
                           'in the window', user_id or 'unknown', settings.AXES_USERNAME_FAILURE_LIMIT)
            request.axes_locked_out = True
            request.axes_credentials = credentials

    def reset_attempts(self, *, ip_address=None, username=None, ip_or_username=False):
        count = super().reset_attempts(
            ip_address=ip_address, username=username, ip_or_username=ip_or_username)
        if username:
            AccessFailureLog.objects.filter(username=username).delete()
            SignInDeviceFailure.objects.filter(user__username=username).delete()
        return count
