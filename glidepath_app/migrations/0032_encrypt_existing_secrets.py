"""Encrypt existing plaintext secrets in place (issue #104).

Forward: every non-empty value that isn't already a Fernet token is encrypted
with the first key in GLIDEPATH_ENCRYPTION_KEY, as ``enc:<token>``. Without a
key (development only; settings refuse production), it uses the public
development key and the ``enc-dev:`` prefix instead, which protects nothing.
Empty values stay empty, and values that are already tokens are left alone, so
re-running is safe. Plaintext that merely starts with a prefix but isn't a
token gets encrypted.

Reverse: decrypts back to plaintext, for rolling back to a release without
encryption. It needs the key that encrypted the values and stops with an error,
changing nothing, if any value can't be decrypted.

The prefixes, the development key, and the Fernet calls are frozen here rather
than imported from glidepath_app.encryption, so later changes to that module
can't change what this migration does. The key is read only when a row needs
work, so a fresh or test database migrates without one. Raw SQL, not the ORM,
keeps the field's own conversions out of the way.
"""
import base64
import binascii
import hashlib
import logging
import re

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.db import migrations

logger = logging.getLogger(__name__)

PREFIX = 'enc:'
DEVELOPMENT_PREFIX = 'enc-dev:'
DEVELOPMENT_KEY = base64.urlsafe_b64encode(
    hashlib.sha256(b'glidepath public development key: never protects real secrets').digest()
)
TOKEN_CHARS = re.compile(r'^[A-Za-z0-9_-]+=*$')

SECRET_FIELDS = {
    'APISettings': ['alpha_vantage_api_key', 'finnhub_api_key', 'polygon_api_key', 'eodhd_api_key'],
    'IdentityProvider': ['client_secret'],
}


def _configured_keys():
    return list(getattr(settings, 'ENCRYPTION_KEYS', None) or [])


def _looks_like_token(body):
    if not TOKEN_CHARS.match(body):
        return False
    try:
        raw = base64.urlsafe_b64decode(body)
    except (binascii.Error, ValueError):
        return False
    return len(raw) >= 73 and raw[0] == 0x80 and (len(raw) - 57) % 16 == 0


def _split(stored):
    """Return (prefix, token body) for an already-encrypted value, else None."""
    for prefix in (DEVELOPMENT_PREFIX, PREFIX):
        if stored.startswith(prefix) and _looks_like_token(stored[len(prefix):]):
            return prefix, stored[len(prefix):]
    return None


def _rewrite(apps, schema_editor, transform):
    connection = schema_editor.connection
    quote = connection.ops.quote_name
    updates = []
    with connection.cursor() as cursor:
        for model_name, field_names in SECRET_FIELDS.items():
            model = apps.get_model('glidepath_app', model_name)
            table = quote(model._meta.db_table)
            pk = quote(model._meta.pk.column)
            for field_name in field_names:
                column = quote(model._meta.get_field(field_name).column)
                cursor.execute(f'SELECT {pk}, {column} FROM {table}')
                for pk_value, stored in cursor.fetchall():
                    if not stored:
                        continue
                    new = transform(stored, f'{model_name}.{field_name}')
                    if new != stored:
                        updates.append((table, column, pk, new, pk_value))
        # Compute every value first so a reverse failure changes nothing.
        for table, column, pk, new, pk_value in updates:
            cursor.execute(f'UPDATE {table} SET {column} = %s WHERE {pk} = %s', [new, pk_value])


def encrypt_plaintext(apps, schema_editor):
    writer = []

    def transform(stored, label):
        if _split(stored):
            return stored
        if not writer:
            keys = _configured_keys()
            if keys:
                writer.append((PREFIX, MultiFernet([Fernet(k) for k in keys])))
            else:
                logger.warning(
                    'GLIDEPATH_ENCRYPTION_KEY is not set: encrypting existing secrets with the '
                    'public development key, which does NOT protect them. Set the key, then run '
                    '`python manage.py reencrypt_secrets --from-development-key`.'
                )
                writer.append((DEVELOPMENT_PREFIX, Fernet(DEVELOPMENT_KEY)))
        prefix, fernet = writer[0]
        return prefix + fernet.encrypt(stored.encode('utf-8')).decode('ascii')

    _rewrite(apps, schema_editor, transform)


def decrypt_to_plaintext(apps, schema_editor):
    def transform(stored, label):
        parts = _split(stored)
        if not parts:
            return stored
        prefix, body = parts
        if prefix == DEVELOPMENT_PREFIX:
            keys = [DEVELOPMENT_KEY]
        else:
            keys = _configured_keys()
        try:
            if not keys:
                raise InvalidToken
            return MultiFernet([Fernet(k) for k in keys]).decrypt(body.encode('ascii')).decode('utf-8')
        except InvalidToken:
            raise RuntimeError(
                f'{label} cannot be decrypted with GLIDEPATH_ENCRYPTION_KEY; set the key '
                'that encrypted it, or clear the value, before migrating back.'
            ) from None

    _rewrite(apps, schema_editor, transform)


class Migration(migrations.Migration):

    dependencies = [
        ('glidepath_app', '0031_encrypt_secret_fields'),
    ]

    operations = [
        migrations.RunPython(encrypt_plaintext, decrypt_to_plaintext),
    ]
