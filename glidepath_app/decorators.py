"""Authorization decorators for Glidepath application."""

from functools import wraps
from django.http import HttpResponseForbidden


def admin_required(view_func):
    """Decorator to require admin privileges for a view.

    Checks ``request.user``, which Django's AuthenticationMiddleware loads from
    the database on every request, so a demoted admin loses access on their
    next request.
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        user = request.user
        if not user.is_authenticated or not user.is_admin():
            return HttpResponseForbidden("You do not have permission to perform this action. Administrator privileges required.")
        return view_func(request, *args, **kwargs)
    return wrapper
