"""Bookmarklet import tokens (#104, #128).

A token is ``gpi_`` plus 32 random bytes (URL-safe base64). The database
keeps only its SHA-256, so a copy of the database file yields no usable
token; a fast hash is enough because the token is random, not a password.
The plaintext exists once, in the response that creates it.

Each user has at most one token per scope: issuing a new one deletes the
old row. A scope is one import source (ImportToken.SCOPE_*, ADR-0016): the
token runs inside that site's page, so a leak there can't import another
source's holdings. A token authenticates only for its scope, until it
expires or is revoked, and only while its user is active. A token an admin created while acting as
another user also needs that admin to still exist, be active, and be an
admin.

A password change or reset revokes the user's tokens and the ones they
created for others (revoke_for_password_change, called from User.save()).

Logs carry token and user ids and a fixed reason, never token text.
Rejections anyone can cause (unknown or malformed tokens) log at DEBUG.
"""

import hashlib
import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import ImportToken

logger = logging.getLogger(__name__)

TOKEN_PREFIX = 'gpi_'
HINT_LENGTH = 6
# token_urlsafe(32) is 43 characters; anything far off isn't one of ours.
_MAX_TOKEN_LENGTH = 100
# The page warns when a token expires within this many days.
EXPIRY_WARNING_DAYS = 14


def hash_token(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def issue(user, created_by, scope=ImportToken.SCOPE_NYSAVES_IMPORT):
    """Create a ``scope`` token for ``user`` and return ``(row, plaintext)``.

    Deletes the user's other tokens for that scope, so the old bookmarklet
    stops working; tokens for other scopes are untouched.
    """
    secret = secrets.token_urlsafe(32)
    token = TOKEN_PREFIX + secret
    now = timezone.now()
    with transaction.atomic():
        ImportToken.objects.filter(user=user, scope=scope).delete()
        row = ImportToken.objects.create(
            user=user, created_by=created_by, scope=scope,
            token_hash=hash_token(token), hint=secret[:HINT_LENGTH],
            created_at=now, expires_at=now + timedelta(days=settings.IMPORT_TOKEN_DAYS),
        )
    logger.info('Import token %s (%s) issued for user %s by user %s',
                row.pk, scope, user.pk, getattr(created_by, 'pk', None))
    return row, token


def revoke(user, revoked_by, scope=ImportToken.SCOPE_NYSAVES_IMPORT):
    """Revoke the user's active ``scope`` token; return how many were revoked."""
    count = ImportToken.objects.filter(user=user, scope=scope, revoked_at__isnull=True).update(
        revoked_at=timezone.now())
    if count:
        logger.info('Import tokens (%s) revoked for user %s by user %s (%d)',
                    scope, user.pk, getattr(revoked_by, 'pk', None), count)
    return count


def revoke_for_password_change(user):
    """A password change or reset ends the user's own token and any token
    the user created for someone else while acting as them (#104).

    User.save() calls it after every save that follows set_password(), but
    not after a hash upgrade at sign-in.
    """
    count = ImportToken.objects.filter(
        Q(user=user) | Q(created_by=user), revoked_at__isnull=True,
    ).update(revoked_at=timezone.now())
    if count:
        logger.info('Import tokens revoked for password change of user %s (%d)', user.pk, count)
    return count


def current(user, scope=ImportToken.SCOPE_NYSAVES_IMPORT):
    """The user's ``scope`` token row (usable or not), or None."""
    return ImportToken.objects.filter(user=user, scope=scope).first()


def _creator_still_allowed(row):
    """A token an admin created for another user (acting as them) works only
    while that admin exists, is active, and is still an admin. A deleted
    creator leaves ``created_by`` null."""
    if row.created_by_id == row.user_id:
        return True
    creator = row.created_by
    return creator is not None and creator.is_active and creator.is_admin()


def authenticate(token, scope):
    """Return the active user a token authenticates for ``scope``, else None.

    Records the use in ``last_used_at``. Every failure looks the same to the
    caller; the log says which check failed.
    """
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX) \
            or len(token) > _MAX_TOKEN_LENGTH:
        # DEBUG: anyone can send these, so they mustn't flood the log.
        logger.debug('Import token rejected: malformed')
        return None
    row = ImportToken.objects.select_related('user', 'created_by') \
        .filter(token_hash=hash_token(token)).first()
    if row is None:
        logger.debug('Import token rejected: unknown')
        return None
    now = timezone.now()
    if row.scope != scope:
        reason = 'wrong scope'
    elif row.revoked_at is not None:
        reason = 'revoked'
    elif row.expires_at <= now:
        reason = 'expired'
    elif not row.user.is_active:
        reason = 'user inactive'
    elif not _creator_still_allowed(row):
        reason = 'creator no longer an active admin'
    else:
        reason = None
    if reason:
        logger.warning('Import token %s (user %s) rejected: %s', row.pk, row.user_id, reason)
        return None
    ImportToken.objects.filter(pk=row.pk).update(last_used_at=now)
    return row.user
