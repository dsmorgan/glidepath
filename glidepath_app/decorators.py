"""Authorization decorators for Glidepath application."""

from functools import wraps
from django.http import HttpResponseForbidden


def admin_required(view_func):
    """Decorator to require admin privileges for a view.

    Checks the role of the user that AuthenticationMiddleware loaded for this
    request, not the ``is_admin`` flag cached in the session at login, so a
    demoted admin loses access on their next request.
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        user = getattr(request, 'logged_in_user', None)
        if user is None or not user.is_admin():
            return HttpResponseForbidden("You do not have permission to perform this action. Administrator privileges required.")
        return view_func(request, *args, **kwargs)
    return wrapper
