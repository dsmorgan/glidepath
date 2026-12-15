"""Encryption at rest for stored secrets (OIDC client secrets, market-data API keys).

Stored values are ``enc:`` followed by a Fernet token (AES-128-CBC with an
HMAC-SHA256 tag) under the keys in ``settings.ENCRYPTION_KEYS``, which comes
from ``GLIDEPATH_ENCRYPTION_KEY``. The first key encrypts; every key decrypts,
so you rotate by putting a new key first and running
``manage.py reencrypt_secrets``.

An empty secret is stored as an empty string, so "not set" stays visible
without the key. Everything else in the database is ciphertext: a copy of the
database file alone yields no usable credentials.

Decrypted values come back as ``Secret``, a ``str`` whose ``repr`` is redacted,
so they stay out of tracebacks, Django's debug page, and ``%r`` logging. A value
no configured key can decrypt comes back as ``UnreadableSecret``: it reads as
empty (not usable) but saves back unchanged, so a wrong or missing key never
destroys the stored ciphertext.
"""
import base64
import hashlib
import logging
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings

logger = logging.getLogger(__name__)

PREFIX = 'enc:'

# Used only when settings allow it: development (GLIDEPATH_DEBUG=true) with no
# GLIDEPATH_ENCRYPTION_KEY. The key is derived from a public string, so it
# protects nothing; it keeps the storage format identical in development and
# tests. Production refuses to start without a real key (settings.py).
DEVELOPMENT_KEY = base64.urlsafe_b64encode(
    hashlib.sha256(b'glidepath public development key: never protects real secrets').digest()
)

_warned_development_key = False


class Secret(str):
    """A decrypted secret. Works as a ``str``; its ``repr`` hides the value."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "'<secret>'"


class UnreadableSecret(str):
    """Stored ciphertext that no configured key decrypts.

    Equal to ``''`` so callers treat it as not set; ``stored`` keeps the
    original column value, which ``EncryptedTextField`` writes back unchanged.
    """

    def __new__(cls, stored: str):
        obj = super().__new__(cls, '')
        obj.stored = stored
        return obj

    def __repr__(self) -> str:
        return '<unreadable secret>'


def _keys() -> tuple:
    global _warned_development_key
    keys = tuple(getattr(settings, 'ENCRYPTION_KEYS', None) or ())
    if keys:
        return keys
    if not _warned_development_key:
        logger.warning(
            'GLIDEPATH_ENCRYPTION_KEY is not set: stored secrets are encrypted with the '
            'public development key and are NOT protected. Set GLIDEPATH_ENCRYPTION_KEY '
            'before you store real credentials (see .env.example).'
        )
        _warned_development_key = True
    return (DEVELOPMENT_KEY,)


@lru_cache(maxsize=8)
def _multi_fernet(keys: tuple) -> MultiFernet:
    return MultiFernet([Fernet(key) for key in keys])


def is_encrypted(stored: str) -> bool:
    return bool(stored) and stored.startswith(PREFIX)


def encrypt(plaintext: str) -> str:
    """Return the column value for ``plaintext``; empty stays empty."""
    if not plaintext:
        return ''
    token = _multi_fernet(_keys()).encrypt(str(plaintext).encode('utf-8'))
    return PREFIX + token.decode('ascii')


def decrypt(stored: str, label: str = 'secret') -> str:
    """Return the plaintext for a column value as ``Secret``.

    ``label`` names the field in log messages; the value itself is never logged.
    """
    if not stored:
        return stored
    if not is_encrypted(stored):
        # Only reachable if something wrote the column without this module
        # (migration 0032 encrypts existing rows). Usable, but say so.
        logger.warning(
            '%s is stored as plaintext. Save it again or run `manage.py reencrypt_secrets` '
            'to encrypt it.', label,
        )
        return Secret(stored)
    try:
        plaintext = _multi_fernet(_keys()).decrypt(stored[len(PREFIX):].encode('ascii'))
    except (InvalidToken, UnicodeEncodeError):
        logger.error(
            '%s cannot be decrypted with GLIDEPATH_ENCRYPTION_KEY. If the key was lost or '
            'replaced, enter the secret again in Settings.', label,
        )
        return UnreadableSecret(stored)
    return Secret(plaintext.decode('utf-8'))


def reencrypt(stored: str) -> str:
    """Re-encrypt a column value under the current first key (key rotation).

    Raises ``InvalidToken`` if no configured key decrypts it.
    """
    if not stored:
        return stored
    if not is_encrypted(stored):
        return encrypt(stored)
    token = _multi_fernet(_keys()).rotate(stored[len(PREFIX):].encode('ascii'))
    return PREFIX + token.decode('ascii')
