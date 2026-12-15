"""Convert stored naive America/Chicago datetimes to UTC (issue #115, ADR-0011).

Before this migration the project ran with USE_TZ = False and no TIME_ZONE, so
Django's default (America/Chicago) applied and every stored datetime was naive
Chicago wall-clock time. With USE_TZ = True, Django reads SQLite's naive text
as UTC, so every existing value must move forward by five or six hours.

Forward: for every concrete model in the historical registry, every
DateTimeField column (including ``django_session.expire_date``) is read as raw
text through a cursor, interpreted as America/Chicago, converted to UTC, and
written back as naive UTC text, which is how Django stores aware values on
SQLite. Raw SQL, never ``save()``, so ``auto_now`` fields keep their values.

Repeated and skipped hours: when daylight saving time ends, 1:00-1:59 AM
Chicago time occurs twice; the first occurrence (``fold=0``, CDT) is used. When
it starts, 2:00-2:59 AM Chicago time doesn't exist; ``fold=0`` reads it with
the offset before the change (CST), so 2:30 AM becomes 8:30 UTC.

One run only: ``django_migrations`` records this migration, so it can't run
twice on one database. A value that already carries a UTC offset is left alone
as a second guard, and empty or unparseable values are left unchanged and
counted in the output instead of failing the deploy. The migration refuses to
run unless USE_TZ is True, so data and code move together, and it supports
SQLite only (the only database Glidepath uses). The source zone is fixed at
America/Chicago, so a later TIME_ZONE change doesn't affect it.

Reverse: converts UTC back to naive Chicago time. It exists for rehearsals on a
database copy; production recovery uses the backup taken before the deploy.
"""
from datetime import datetime, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import migrations, models

CHICAGO = ZoneInfo('America/Chicago')


def _convert_all(apps, schema_editor, convert):
    connection = schema_editor.connection
    if connection.vendor != 'sqlite':
        raise RuntimeError('Migration 0033 supports SQLite only.')
    if not settings.USE_TZ:
        raise RuntimeError('Migration 0033 requires USE_TZ = True (ADR-0011).')
    unparseable = 0
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        for model in apps.get_models():
            meta = model._meta
            if meta.proxy or not meta.managed:
                continue
            for field in meta.local_concrete_fields:
                if not isinstance(field, models.DateTimeField):
                    continue
                table, column = quote(meta.db_table), quote(field.column)
                cursor.execute(
                    # CAST yields plain text: without it, Django's sqlite converters
                # would return datetime objects (aware UTC with USE_TZ on).
                f'SELECT rowid, CAST({column} AS TEXT) FROM {table}'
                f' WHERE {column} IS NOT NULL'
                )
                updates = []
                for rowid, raw in cursor.fetchall():
                    try:
                        new = convert(raw)
                    except ValueError:
                        unparseable += 1
                        continue
                    if new is not None:
                        updates.append((new, rowid))
                cursor.executemany(
                    f'UPDATE {table} SET {column} = %s WHERE rowid = %s', updates
                )
    if unparseable:
        print(f'Migration 0033: left {unparseable} empty or unparseable '
              'datetime value(s) unchanged.')


def chicago_to_utc(raw):
    """Naive Chicago text -> naive UTC text, or None if it needs no change."""
    value = datetime.fromisoformat(str(raw))
    if value.tzinfo is not None:
        return None
    return value.replace(tzinfo=CHICAGO, fold=0).astimezone(
        dt_timezone.utc).replace(tzinfo=None).isoformat(' ')


def utc_to_chicago(raw):
    """Naive UTC text -> naive Chicago text, or None if it needs no change."""
    value = datetime.fromisoformat(str(raw))
    if value.tzinfo is not None:
        return None
    return value.replace(tzinfo=dt_timezone.utc).astimezone(
        CHICAGO).replace(tzinfo=None).isoformat(' ')


def forwards(apps, schema_editor):
    _convert_all(apps, schema_editor, chicago_to_utc)


def backwards(apps, schema_editor):
    _convert_all(apps, schema_editor, utc_to_chicago)


class Migration(migrations.Migration):

    dependencies = [
        ('glidepath_app', '0032_encrypt_existing_secrets'),
        ('sessions', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
