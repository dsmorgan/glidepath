"""Encrypt existing plaintext secrets in place (issue #104).

Forward: every non-empty value that isn't already ``enc:...`` is encrypted
with the first key in GLIDEPATH_ENCRYPTION_KEY. Empty values stay empty, and
values that are already encrypted are left alone, so re-running is safe.

Reverse: decrypts back to plaintext, for rolling back to a release without
encryption. It needs the key that encrypted the values and stops with an error,
changing nothing, if any value can't be decrypted.

The key is read only when a row needs work, so a fresh or test database
migrates without one. The migration uses raw SQL, not the ORM, so the field's
own encrypt/decrypt conversions can't double-encrypt or hide plaintext.
"""
from django.db import migrations

from glidepath_app import encryption

SECRET_FIELDS = {
    'APISettings': ['alpha_vantage_api_key', 'finnhub_api_key', 'polygon_api_key', 'eodhd_api_key'],
    'IdentityProvider': ['client_secret'],
}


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
    def transform(stored, label):
        return stored if encryption.is_encrypted(stored) else encryption.encrypt(stored)

    _rewrite(apps, schema_editor, transform)


def decrypt_to_plaintext(apps, schema_editor):
    def transform(stored, label):
        if not encryption.is_encrypted(stored):
            return stored
        plaintext = encryption.decrypt(stored, label=label)
        if isinstance(plaintext, encryption.UnreadableSecret):
            raise RuntimeError(
                f'{label} cannot be decrypted with GLIDEPATH_ENCRYPTION_KEY; set the key '
                'that encrypted it, or clear the value, before migrating back.'
            )
        return str(plaintext)

    _rewrite(apps, schema_editor, transform)


class Migration(migrations.Migration):

    dependencies = [
        ('glidepath_app', '0031_encrypt_secret_fields'),
    ]

    operations = [
        migrations.RunPython(encrypt_plaintext, decrypt_to_plaintext),
    ]
