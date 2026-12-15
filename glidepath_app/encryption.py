"""Encryption at rest for stored secrets (OIDC client secrets, market-data API keys).

Stored values are ``enc:`` followed by a Fernet token (AES-128-CBC with an
HMAC-SHA256 tag) under the keys in ``settings.ENCRYPTION_KEYS``, which comes
from ``GLIDEPATH_ENCRYPTION_KEY``. The first key encrypts; every key decrypts,
so you rotate by putting a new key first and running
``manage.py reencrypt_secrets``.

Without a configured key (development only; settings.py refuses production),
values are written as ``enc-dev:`` tokens under a public development key. The
separate prefix keeps that data from passing for real ciphertext: it protects
nothing, the Settings page says so, and once a real key is set those values
read as unreadable until ``manage.py reencrypt_secrets --from-development-key``
moves them to the real key.

An empty secret is stored as an empty string, so "not set" stays visible
without the key. With a real key, a copy of the database file alone yields no
usable credentials.

Decrypted values come back as ``Secret``, a ``str`` whose ``repr`` is redacted.
That keeps field values out of ``repr()`` output and ``%r`` logging, including
model and dict reprs; it does not stop code that formats the value with
``str()`` or an f-string. A value no configured key can decrypt comes back as
``UnreadableSecret``: it reads as empty (not usable) but saves back unchanged,
so a wrong or missing key never destroys the stored ciphertext. Both keep the
column value in ``.stored`` so saves and ``dumpdata`` write the ciphertext back
unchanged.
"""
import base64
import binascii
import hashlib
import logging
import re
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings

logger = logging.getLogger(__name__)

PREFIX = 'enc:'
DEVELOPMENT_PREFIX = 'enc-dev:'

# Used only when no GLIDEPATH_ENCRYPTION_KEY is set, which settings allow only
# in development. Derived from a public string, so it protects nothing; it
# keeps the storage format the same in development and tests. Migration 0032
# keeps its own copy of this derivation.
DEVELOPMENT_KEY = base64.urlsafe_b64encode(
    hashlib.sha256(b'glidepath public development key: never protects real secrets').digest()
)

RECOVERY_COMMAND = 'python manage.py reencrypt_secrets --from-development-key'

_TOKEN_CHARS = re.compile(r'^[A-Za-z0-9_-]+=*$')

_warned_development_key = False


class Secret(str):
    """A decrypted secret. Works as a ``str``; its ``repr`` hides the value.

    ``stored`` is the column value it was read from, or ``None`` for a value
    that hasn't been saved yet.
    """

    stored = None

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


class DevelopmentKeyValue(Exception):
    """A value under the development key while a real key is configured."""


def configured_keys() -> tuple:
    return tuple(getattr(settings, 'ENCRYPTION_KEYS', None) or ())


def development_key_in_use() -> bool:
    """True when no GLIDEPATH_ENCRYPTION_KEY is set (development fallback)."""
    return not configured_keys()


@lru_cache(maxsize=8)
def _multi_fernet(keys: tuple) -> MultiFernet:
    return MultiFernet([Fernet(key) for key in keys])


def _writer() -> tuple:
    """Return (prefix, MultiFernet) for new values."""
    global _warned_development_key
    keys = configured_keys()
    if keys:
        return PREFIX, _multi_fernet(keys)
    if not _warned_development_key:
        logger.warning(
            'GLIDEPATH_ENCRYPTION_KEY is not set: stored secrets are encrypted with the '
            'public development key and are NOT protected. Set GLIDEPATH_ENCRYPTION_KEY, '
            'then run `%s` (see .env.example).', RECOVERY_COMMAND,
        )
        _warned_development_key = True
    return DEVELOPMENT_PREFIX, _multi_fernet((DEVELOPMENT_KEY,))


def is_encrypted(stored: str) -> bool:
    """True if the column value carries an encryption prefix."""
    return bool(stored) and stored.startswith((PREFIX, DEVELOPMENT_PREFIX))


def looks_like_token(body: str) -> bool:
    """True if ``body`` has a Fernet token's structure, under whatever key.

    Version byte 0x80, 8-byte timestamp, 16-byte IV, ciphertext in whole
    16-byte blocks, 32-byte HMAC. Separates real ciphertext from legacy
    plaintext that happens to start with ``enc:``.
    """
    if not _TOKEN_CHARS.match(body):
        return False
    try:
        raw = base64.urlsafe_b64decode(body)
    except (binascii.Error, ValueError):
        return False
    return len(raw) >= 73 and raw[0] == 0x80 and (len(raw) - 57) % 16 == 0


def _split(stored: str) -> tuple:
    prefix = DEVELOPMENT_PREFIX if stored.startswith(DEVELOPMENT_PREFIX) else PREFIX
    return prefix, stored[len(prefix):]


def encrypt(plaintext: str) -> str:
    """Return the column value for ``plaintext``; empty stays empty."""
    if not plaintext:
        return ''
    prefix, fernet = _writer()
    return prefix + fernet.encrypt(str(plaintext).encode('utf-8')).decode('ascii')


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
        secret = Secret(stored)
        secret.stored = stored
        return secret
    prefix, body = _split(stored)
    if prefix == DEVELOPMENT_PREFIX:
        if not development_key_in_use():
            logger.error(
                '%s is encrypted with the public development key, which is not used once '
                'GLIDEPATH_ENCRYPTION_KEY is set. Run `%s` to move it to the configured key.',
                label, RECOVERY_COMMAND,
            )
            return UnreadableSecret(stored)
        fernet = _multi_fernet((DEVELOPMENT_KEY,))
    else:
        fernet = _multi_fernet(configured_keys() or (DEVELOPMENT_KEY,))
    try:
        plaintext = fernet.decrypt(body.encode('ascii'))
    except (InvalidToken, UnicodeEncodeError):
        logger.error(
            '%s cannot be decrypted with GLIDEPATH_ENCRYPTION_KEY. If the key was lost or '
            'replaced, enter the secret again in Settings.', label,
        )
        return UnreadableSecret(stored)
    secret = Secret(plaintext.decode('utf-8'))
    secret.stored = stored
    return secret


def reencrypt(stored: str, from_development_key: bool = False) -> str:
    """Re-encrypt a column value under the current first key.

    Legacy plaintext, including plaintext that starts with ``enc:`` but isn't
    a Fernet token, gets encrypted. Raises ``InvalidToken`` if no configured
    key decrypts a token, and ``DevelopmentKeyValue`` for an ``enc-dev:`` value
    while a real key is set, unless ``from_development_key``.
    """
    if not stored:
        return stored
    if not is_encrypted(stored):
        return encrypt(stored)
    prefix, body = _split(stored)
    if not looks_like_token(body):
        return encrypt(stored)
    if prefix == DEVELOPMENT_PREFIX:
        if not development_key_in_use() and not from_development_key:
            raise DevelopmentKeyValue(stored)
        fernet = _multi_fernet((DEVELOPMENT_KEY,))
    else:
        fernet = _multi_fernet(configured_keys() or (DEVELOPMENT_KEY,))
    return encrypt(fernet.decrypt(body.encode('ascii')).decode('utf-8'))
