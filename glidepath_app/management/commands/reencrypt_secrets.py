"""Re-encrypt every stored secret with the first key in GLIDEPATH_ENCRYPTION_KEY.

Rotate a key in three steps: put the new key first in GLIDEPATH_ENCRYPTION_KEY
(keep the old one after it) and restart; run this command; then remove the old
key and restart again. Plaintext left by an older release is encrypted too.
"""
from cryptography.fernet import InvalidToken
from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from glidepath_app import encryption
from glidepath_app.fields import EncryptedTextField


class Command(BaseCommand):
    help = 'Re-encrypt stored secrets with the first key in GLIDEPATH_ENCRYPTION_KEY.'

    def handle(self, *args, **options):
        rewritten = 0
        unreadable = []
        with transaction.atomic():
            for model in apps.get_app_config('glidepath_app').get_models():
                fields = [f for f in model._meta.concrete_fields if isinstance(f, EncryptedTextField)]
                if not fields:
                    continue
                # Raw column values: the ORM would decrypt them on load.
                for row in self._raw_rows(model, fields):
                    pk, values = row[0], row[1:]
                    updates = {}
                    for field, stored in zip(fields, values):
                        if not stored:
                            continue
                        try:
                            updates[field.column] = encryption.reencrypt(stored)
                        except InvalidToken:
                            unreadable.append(f'{model.__name__}.{field.name} (pk {pk})')
                    if updates:
                        self._write(model, pk, updates)
                        rewritten += len(updates)
        self.stdout.write(f'Re-encrypted {rewritten} stored secret(s).')
        if unreadable:
            raise CommandError(
                'No configured key decrypts: ' + ', '.join(unreadable)
                + '. Add the key that encrypted them, or enter those secrets again in Settings.'
            )

    @staticmethod
    def _raw_rows(model, fields):
        quote = connection.ops.quote_name
        columns = ', '.join(quote(f.column) for f in fields)
        with connection.cursor() as cursor:
            cursor.execute(
                f'SELECT {quote(model._meta.pk.column)}, {columns} FROM {quote(model._meta.db_table)}'
            )
            return cursor.fetchall()

    @staticmethod
    def _write(model, pk, updates):
        quote = connection.ops.quote_name
        assignments = ', '.join(f'{quote(column)} = %s' for column in updates)
        with connection.cursor() as cursor:
            cursor.execute(
                f'UPDATE {quote(model._meta.db_table)} SET {assignments} '
                f'WHERE {quote(model._meta.pk.column)} = %s',
                [*updates.values(), pk],
            )
