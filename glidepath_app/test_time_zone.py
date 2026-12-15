"""ADR-0011: Eastern time zone, aware datetimes stored in UTC (issue #115)."""
import warnings
from datetime import datetime, timezone as dt_timezone
from unittest import mock
from zoneinfo import ZoneInfo

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings
from glidepath_app import timeutil

# ADR-0011: Django's "naive datetime while time zone support is active"
# RuntimeWarning is an error for the whole test run (this module loads first
# enough that the filter applies to every test that runs after import).
warnings.filterwarnings('error', category=RuntimeWarning,
                        message='.*received a naive datetime')

EASTERN = ZoneInfo('America/New_York')


def eastern(*args):
    return datetime(*args, tzinfo=EASTERN)


class CurrentYearTests(TestCase):
    def test_new_years_eve_before_midnight_eastern(self):
        with mock.patch('django.utils.timezone.now',
                        return_value=eastern(2026, 12, 31, 23, 30)):
            self.assertEqual(timeutil.current_calendar_year(), 2026)

    def test_new_years_day_after_midnight_eastern(self):
        with mock.patch('django.utils.timezone.now',
                        return_value=eastern(2027, 1, 1, 0, 30)):
            self.assertEqual(timeutil.current_calendar_year(), 2027)

    def test_late_evening_eastern_is_next_day_in_utc_but_same_year(self):
        # 11:30 PM Eastern on Dec 31 is already Jan 1 in UTC.
        now = eastern(2026, 12, 31, 23, 30).astimezone(dt_timezone.utc)
        self.assertEqual(now.year, 2027)
        with mock.patch('django.utils.timezone.now', return_value=now):
            self.assertEqual(timeutil.current_calendar_year(), 2026)


class YearWindowTests(TestCase):
    def test_window_is_midnight_eastern_and_aware(self):
        from glidepath_app.management.commands.capture_year_end_values import _year_window
        start, year_end, end = _year_window(2026)
        self.assertEqual(start, eastern(2026, 1, 1))
        self.assertEqual(year_end, eastern(2027, 1, 1))
        self.assertEqual(end, eastern(2027, 2, 1))
        self.assertEqual(year_end.utcoffset().total_seconds(), -5 * 3600)

    def test_default_year_is_previous_eastern_year(self):
        from glidepath_app.management.commands import capture_year_end_values as cmd
        with mock.patch('django.utils.timezone.now',
                        return_value=eastern(2027, 1, 1, 0, 30)):
            self.assertEqual(cmd._today().year, 2027)
        with mock.patch('django.utils.timezone.now',
                        return_value=eastern(2026, 12, 31, 23, 30)):
            self.assertEqual(cmd._today().year, 2026)


class SchedulerClockTests(TestCase):
    def test_local_now_is_naive_eastern(self):
        from glidepath_app import scheduler
        now = eastern(2026, 7, 1, 1, 15).astimezone(dt_timezone.utc)
        with mock.patch('django.utils.timezone.now', return_value=now):
            got = scheduler.local_now()
        self.assertEqual(got, datetime(2026, 7, 1, 1, 15))
        self.assertIsNone(got.tzinfo)


class SettingsTests(TestCase):
    def test_settings(self):
        from django.conf import settings
        self.assertTrue(settings.USE_TZ)
        self.assertEqual(settings.TIME_ZONE, 'America/New_York')


class ConversionTests(TestCase):
    """The Chicago-to-UTC rule, on single values."""

    def setUp(self):
        import importlib
        self.m = importlib.import_module(
            'glidepath_app.migrations.0033_convert_naive_datetimes_to_utc')

    def test_standard_and_daylight_time(self):
        self.assertEqual(self.m.chicago_to_utc('2026-01-15 10:00:00'),
                         '2026-01-15 16:00:00')   # CST, +6
        self.assertEqual(self.m.chicago_to_utc('2026-07-15 10:00:00'),
                         '2026-07-15 15:00:00')   # CDT, +5

    def test_microseconds_preserved(self):
        self.assertEqual(self.m.chicago_to_utc('2026-07-15 10:00:00.123456'),
                         '2026-07-15 15:00:00.123456')

    def test_repeated_hour_takes_first_occurrence(self):
        # 2026-11-01 1:30 AM Chicago happens twice; fold=0 is CDT (+5).
        self.assertEqual(self.m.chicago_to_utc('2026-11-01 01:30:00'),
                         '2026-11-01 06:30:00')

    def test_skipped_hour_uses_offset_before_the_change(self):
        # 2026-03-08 2:30 AM Chicago doesn't exist; read as CST (+6).
        self.assertEqual(self.m.chicago_to_utc('2026-03-08 02:30:00'),
                         '2026-03-08 08:30:00')

    def test_already_offset_value_is_left_alone(self):
        self.assertIsNone(self.m.chicago_to_utc('2026-07-15 10:00:00+00:00'))

    def test_reverse_round_trips_outside_the_repeated_hour(self):
        for raw in ('2026-01-15 10:00:00', '2026-07-15 10:00:00.500000',
                    '2026-12-31 23:59:59'):
            self.assertEqual(
                self.m.utc_to_chicago(self.m.chicago_to_utc(raw)), raw)


class MigrationTests(TransactionTestCase):
    """Run 0033 with MigrationExecutor on synthetic rows."""

    before = [('glidepath_app', '0032_encrypt_existing_secrets'),
              ('sessions', '0001_initial')]
    after = [('glidepath_app', '0033_convert_naive_datetimes_to_utc')]

    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    def setUp(self):
        self.addCleanup(self.restore)
        self.old_apps = self.migrate(self.before)

    def restore(self):
        call_command('migrate', 'glidepath_app', verbosity=0)

    def raw(self, table, column, where='1=1'):
        with connection.cursor() as c:
            c.execute(f'SELECT CAST({column} AS TEXT) FROM {table} WHERE {where}')
            return [r[0] for r in c.fetchall()]

    def make_rows(self):
        User = self.old_apps.get_model('glidepath_app', 'User')
        Upload = self.old_apps.get_model('glidepath_app', 'AccountUpload')
        Provider = self.old_apps.get_model('glidepath_app', 'FundProvider')
        user = User.objects.create(username='synthetic', email='s@example.com')
        upload = Upload.objects.create(user=user, file_datetime='x', filename='f.csv')
        provider = Provider.objects.create(name='Synthetic', slug='synthetic')
        # Rewrite stamps with raw SQL so the values are exactly known.
        with connection.cursor() as c:
            c.execute("UPDATE glidepath_app_accountupload SET upload_datetime=%s",
                      ['2026-07-15 10:00:00.250000'])
            c.execute("UPDATE glidepath_app_user SET created_at=%s, updated_at=%s",
                      ['2026-01-15 10:00:00', '2026-11-01 01:30:00'])
            c.execute("UPDATE glidepath_app_fundprovider SET last_price_refresh=NULL")
            c.execute("INSERT INTO django_session (session_key, session_data, expire_date)"
                      " VALUES ('k', 'd', '2026-12-25 12:00:00')")
        return user, upload, provider

    def test_forward_converts_every_datetime_column_once(self):
        self.make_rows()
        self.migrate(self.after)
        self.assertEqual(self.raw('glidepath_app_accountupload', 'upload_datetime'),
                         ['2026-07-15 15:00:00.250000'])
        self.assertEqual(self.raw('glidepath_app_user', 'created_at'),
                         ['2026-01-15 16:00:00'])
        self.assertEqual(self.raw('glidepath_app_user', 'updated_at'),
                         ['2026-11-01 06:30:00'])   # auto_now not restamped
        self.assertEqual(self.raw('django_session', 'expire_date'),
                         ['2026-12-25 18:00:00'])
        self.assertEqual(self.raw('glidepath_app_fundprovider', 'last_price_refresh'),
                         [None])

        # Django now reads the converted text as aware UTC.
        from glidepath_app.models import AccountUpload
        got = AccountUpload.objects.get().upload_datetime
        self.assertEqual(got, datetime(2026, 7, 15, 15, 0, 0, 250000,
                                       tzinfo=dt_timezone.utc))
        self.assertEqual(got.astimezone(EASTERN).hour, 11)

    def test_every_datetime_column_in_the_registry_is_covered(self):
        from django.apps import apps
        from django.db import models
        columns = {
            (m._meta.db_table, f.column)
            for m in apps.get_models() if not m._meta.proxy and m._meta.managed
            for f in m._meta.local_concrete_fields
            if isinstance(f, models.DateTimeField)
        }
        old = {
            (m._meta.db_table, f.column)
            for m in self.old_apps.get_models()
            for f in m._meta.local_concrete_fields
            if isinstance(f, models.DateTimeField)
        }
        self.assertTrue(columns <= old, columns - old)
        self.assertIn(('django_session', 'expire_date'), old)

    def test_reverse_restores_the_original_text(self):
        self.make_rows()
        self.migrate(self.after)
        self.migrate(self.before)
        self.assertEqual(self.raw('glidepath_app_accountupload', 'upload_datetime'),
                         ['2026-07-15 10:00:00.250000'])
        self.assertEqual(self.raw('glidepath_app_user', 'updated_at'),
                         ['2026-11-01 01:30:00'])
        self.assertEqual(self.raw('django_session', 'expire_date'),
                         ['2026-12-25 12:00:00'])

    def test_refuses_wrong_settings(self):
        self.make_rows()
        with override_settings(TIME_ZONE='America/Chicago'):
            with self.assertRaises(RuntimeError):
                self.migrate(self.after)
        self.assertEqual(self.raw('glidepath_app_user', 'created_at'),
                         ['2026-01-15 10:00:00'])
