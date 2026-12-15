"""Re-encrypt every stored secret with the first key in GLIDEPATH_ENCRYPTION_KEY.

Rotate a key in three steps: put the new key first in GLIDEPATH_ENCRYPTION_KEY
(keep the old one after it) and restart; run this command; then remove the old
key and restart again. Plaintext left by an older release is encrypted too.

With --from-development-key, values written under the public development key
(``enc-dev:``, from running without GLIDEPATH_ENCRYPTION_KEY) move to the
configured key.

All or nothing: if any value can't be re-encrypted, the command changes nothing.
"""
from cryptography.fernet import InvalidToken
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from glidepath_app import encryption
from glidepath_app.fields import encrypted_fields


class Command(BaseCommand):
    help = 'Re-encrypt stored secrets with the first key in GLIDEPATH_ENCRYPTION_KEY.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--from-development-key', action='store_true',
            help='Also move secrets stored under the public development key (enc-dev:) '
                 'to the configured key.',
        )

    def handle(self, *args, from_development_key=False, **options):
        if from_development_key and encryption.development_key_in_use():
            raise CommandError(
                'Set GLIDEPATH_ENCRYPTION_KEY first: --from-development-key moves secrets to that key.'
            )
        quote = connection.ops.quote_name
        plan = []
        unreadable = []
        development = []
        with transaction.atomic():
            # Pass 1: compute every new value; write nothing yet.
            for model, fields in encrypted_fields():
                table = quote(model._meta.db_table)
                pk_column = quote(model._meta.pk.column)
                columns = ', '.join(quote(f.column) for f in fields)
                with connection.cursor() as cursor:
                    # Raw column values: the ORM would decrypt them on load.
                    cursor.execute(f'SELECT {pk_column}, {columns} FROM {table}')
                    rows = cursor.fetchall()
                for pk, *values in rows:
                    for field, stored in zip(fields, values):
                        if not stored:
                            continue
                        label = f'{model.__name__}.{field.name} (pk {pk})'
                        try:
                            new = encryption.reencrypt(stored, from_development_key=from_development_key)
                        except encryption.DevelopmentKeyValue:
                            development.append(label)
                            continue
                        except InvalidToken:
                            unreadable.append(label)
                            continue
                        plan.append((table, quote(field.column), pk_column, new, pk))

            problems = []
            if development:
                problems.append(
                    'Encrypted with the public development key: ' + ', '.join(development)
                    + '. Rerun with --from-development-key to move them to the configured key.'
                )
            if unreadable:
                problems.append(
                    'No configured key decrypts: ' + ', '.join(unreadable)
                    + '. Add the key that encrypted them, or enter those secrets again in Settings.'
                )
            if problems:
                raise CommandError(' '.join(problems) + ' Nothing was changed.')

            # Pass 2: every value is readable; rewrite them all.
            with connection.cursor() as cursor:
                for table, column, pk_column, new, pk in plan:
                    cursor.execute(f'UPDATE {table} SET {column} = %s WHERE {pk_column} = %s', [new, pk])
        self.stdout.write(f'Re-encrypted {len(plan)} stored secret(s).')
