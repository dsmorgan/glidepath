"""Context processors for Glidepath application."""

from django.core.exceptions import ValidationError

from .models import User
from .version_info import version_string


def users_context(request):
    """Add the signed-in user, the admin's selected user, and the user list."""
    user = getattr(request, 'user', None)
    current_user = user if user is not None and user.is_authenticated else None
    is_admin = current_user is not None and current_user.is_admin()
    selected_user = current_user
    all_users = []

    # For admins, show all users and allow selection (ADR-0007 act-as).
    if is_admin:
        all_users = User.objects.all().order_by('username')
        selected_user_id = request.session.get('selected_user_id')
        if selected_user_id:
            try:
                selected_user = User.objects.get(id=selected_user_id)
            except (User.DoesNotExist, ValidationError, ValueError):
                # Clear invalid session data
                request.session.pop('selected_user_id', None)
                selected_user = current_user

    return {
        'all_users': all_users,
        'selected_user': selected_user,
        'current_user': current_user,
        # The actual logged-in user, never overridden by a view's context (several
        # views pass their own `current_user` = the selected/acting user). The
        # identity dropdown binds to this so it always shows who you're logged in as.
        'logged_in_user': current_user,
        'is_admin': is_admin,
        # Never expose the version to anonymous visitors.
        'glidepath_version': version_string() if current_user is not None else '',
    }
