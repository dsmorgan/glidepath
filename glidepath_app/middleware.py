"""Authentication middleware for Glidepath application."""

from django.core.exceptions import ValidationError
from django.shortcuts import redirect
from django.urls import reverse

from .models import User


class AuthenticationMiddleware:
    """Middleware to enforce authentication on all views except login and OAuth."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # List of paths that don't require authentication
        public_paths = [
            reverse('login'),
            # Token-authenticated cross-origin endpoint (bookmarklet holdings import).
            reverse('nysaves_import_submit'),
            # Health check for uptime monitors; returns no data (see health.py).
            reverse('healthz'),
        ]

        # Check if current path requires authentication
        is_public = request.path in public_paths

        # Allow all OAuth/OIDC endpoints without authentication
        # These are needed for users to initiate login and handle callbacks
        if request.path.startswith('/auth/idp/') and '/oidc/' in request.path:
            is_public = True
        # Also allow with trailing slash
        if request.path.rstrip('/').startswith('/auth/idp/') and '/oidc/' in request.path:
            is_public = True

        if not is_public:
            # Check if user is authenticated
            user_id = request.session.get('user_id')
            if not user_id:
                # Redirect to login page
                return redirect('login')

            # Re-check the account on every request (one query) instead of
            # trusting what the session cached at login: a deleted or disabled
            # user is logged out, and a role change takes effect immediately.
            try:
                user = User.objects.filter(id=user_id).first()
            except (ValidationError, ValueError):
                user = None  # malformed id in the session
            if user is None or user.disabled:
                request.session.flush()
                return redirect('login')

            is_admin = user.is_admin()
            if request.session.get('is_admin') != is_admin:
                request.session['is_admin'] = is_admin
            # Reused by admin_required and the users_context processor so they
            # add no user queries of their own. (Views that call _acting_user
            # still load the user themselves.)
            request.logged_in_user = user

        response = self.get_response(request)
        return response
