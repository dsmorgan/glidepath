"""Public health check for uptime monitors and the image smoke test."""

import logging

from django.contrib.auth.decorators import login_not_required
from django.db import DatabaseError, connection
from django.http import HttpResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

logger = logging.getLogger(__name__)


@login_not_required
@never_cache
@require_safe
def healthz(request):
    """Return 200 when the app can read its database, 503 when it can't.

    The URL is public (@login_not_required), so the response carries no
    data: no version, no counts, no error detail. ALLOWED_HOSTS still applies,
    so monitors must use a configured host name.

    Reading django_migrations, not just running SELECT 1, catches a missing or
    empty database file: SQLite would silently create an empty one.
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1 FROM django_migrations LIMIT 1')
            if cursor.fetchone() is None:
                raise DatabaseError('django_migrations is empty')
    except DatabaseError as exc:
        # One line per failed probe, no traceback: a monitor polls every minute.
        logger.error('Health check failed: database unavailable: %s', exc)
        response = HttpResponse('unavailable\n', status=503, content_type='text/plain')
        # Skip Django's own "Service Unavailable" ERROR line from django.request
        # for the same failure.
        response._has_been_logged = True
        return response
    return HttpResponse('ok\n', content_type='text/plain')
