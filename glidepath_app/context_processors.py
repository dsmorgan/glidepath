"""Context processors for Glidepath application."""

from django.core.exceptions import ValidationError

from .models import User
from .version_info import version_string


def users_context(request):
    """Add all users and the selected user to the template context."""
    # Get the currently logged-in user
    user_id = request.session.get('user_id')
    is_admin = request.session.get('is_admin', False)
    current_user = None
    selected_user = None
    all_users = []

    # AuthenticationMiddleware already loaded (and validated) the user.
    current_user = getattr(request, 'logged_in_user', None)
    if current_user is None and user_id:
        try:
            current_user = User.objects.get(id=user_id)
        except (User.DoesNotExist, ValidationError, ValueError):
            pass

    # For admins, show all users and allow selection
    if is_admin and current_user:
        all_users = User.objects.all().order_by('username')

        # Get selected user from session (for admins viewing other users' data)
        selected_user_id = request.session.get('selected_user_id')
        if selected_user_id:
            try:
                selected_user = User.objects.get(id=selected_user_id)
            except User.DoesNotExist:
                # Clear invalid session data
                request.session.pop('selected_user_id', None)
                selected_user = current_user
        else:
            # Default to current user if no selection
            selected_user = current_user
    else:
        # For regular users, selected_user is always the logged-in user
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
        # Only when the middleware validated the user (not the session fallback above); never expose the version to anonymous visitors.
        'glidepath_version': version_string() if getattr(request, 'logged_in_user', None) else '',
    }
