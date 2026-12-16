"""ADR-0011: Eastern time zone, aware datetimes stored in UTC (issue #115)."""
from datetime import datetime, timezone as dt_timezone
from unittest import mock
from zoneinfo import ZoneInfo

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings
from glidepath_app import timeutil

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
        new_apps = self.migrate(self.after)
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

        # Django now reads the converted text as aware UTC. The model comes
        # from the 0033 state: later migrations add columns this table lacks.
        AccountUpload = new_apps.get_model('glidepath_app', 'AccountUpload')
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
        # Columns created by migrations after 0033 never held naive Chicago
        # values, so 0033 doesn't need to see them. List each one here by
        # hand: a later AlterField that turns an old text column into a
        # DateTimeField must fail this test, not pass as "added later".
        added_later = {
            ('glidepath_app_account', 'created_at'),
            ('glidepath_app_account', 'updated_at'),
            ('glidepath_app_account', 'last_as_of'),
            ('glidepath_app_accountupload', 'as_of'),
            # 0039 (ADR-0008) and the django-axes tables.
            ('glidepath_app_user', 'last_login'),
            ('glidepath_app_signindevicefailure', 'attempt_time'),
            ('glidepath_app_stepupfailure', 'last_attempt'),
            ('axes_accessattempt', 'attempt_time'),
            ('axes_accessattemptexpiration', 'expires_at'),
            ('axes_accessfailurelog', 'attempt_time'),
            ('axes_accesslog', 'attempt_time'),
            ('axes_accesslog', 'logout_time'),
            # 0040 (#104).
            ('glidepath_app_importtoken', 'created_at'),
            ('glidepath_app_importtoken', 'expires_at'),
            ('glidepath_app_importtoken', 'last_used_at'),
            ('glidepath_app_importtoken', 'revoked_at'),
            # 0043 (#112, ADR-0014).
            ('glidepath_app_virtualfund', 'price_accepted_at'),
        }
        self.assertTrue(columns <= old | added_later, columns - old - added_later)
        self.assertTrue(added_later <= columns - old, added_later - (columns - old))
        self.assertIn(('django_session', 'expire_date'), old)

    def test_empty_and_unparseable_values_are_left_and_counted(self):
        self.make_rows()
        with connection.cursor() as c:
            c.execute("UPDATE glidepath_app_user SET created_at=''")
            c.execute("INSERT INTO django_session (session_key, session_data, expire_date)"
                      " VALUES ('bad', 'd', 'not a date')")
        from io import StringIO
        out = StringIO()
        with mock.patch('sys.stdout', out):
            self.migrate(self.after)
        self.assertIn('left 2 empty or unparseable', out.getvalue())
        self.assertEqual(self.raw('glidepath_app_user', 'created_at'), [''])
        self.assertEqual(self.raw('django_session', 'expire_date',
                                  "session_key='bad'"), ['not a date'])
        self.assertEqual(self.raw('django_session', 'expire_date',
                                  "session_key='k'"), ['2026-12-25 18:00:00'])

    def test_time_zone_setting_does_not_block_migration(self):
        self.make_rows()
        with override_settings(TIME_ZONE='America/Chicago'):
            self.migrate(self.after)
        self.assertEqual(self.raw('glidepath_app_user', 'created_at'),
                         ['2026-01-15 16:00:00'])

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

    def test_refuses_use_tz_false(self):
        self.make_rows()
        with override_settings(USE_TZ=False):
            with self.assertRaises(RuntimeError):
                self.migrate(self.after)
        self.assertEqual(self.raw('glidepath_app_user', 'created_at'),
                         ['2026-01-15 10:00:00'])


class NaiveDatetimeWarningTests(TestCase):
    def test_naive_datetime_save_is_an_error(self):
        from glidepath_app.models import FundProvider
        provider = FundProvider.objects.create(name='Synthetic', slug='synthetic')
        provider.last_price_refresh = datetime(2026, 1, 1)
        with self.assertRaises(RuntimeWarning):
            provider.save()


class CaptureLogDateTests(TestCase):
    def test_eight_pm_eastern_on_dec_31_logs_dec_31(self):
        from io import StringIO
        from glidepath_app.models import AccountPosition, AccountUpload, User
        user = User.objects.create(username='logger', email='l@example.com')
        up = AccountUpload.objects.create(
            user=user, file_datetime='x', upload_type='fidelity',
            filename='f.csv', entry_count=1)
        # 8 PM Eastern on Dec 31 is 01:00 UTC on Jan 1.
        AccountUpload.objects.filter(id=up.id).update(
            upload_datetime=eastern(2025, 12, 31, 20, 0),
            as_of=eastern(2025, 12, 31, 20, 0))
        AccountPosition.objects.create(
            upload=up, account_number='A1', symbol='VTI', description='',
            quantity='1', current_value='100')
        out = StringIO()
        with mock.patch('glidepath_app.management.commands.capture_year_end_values._today',
                        return_value=datetime(2026, 3, 1).date()):
            call_command('capture_year_end_values', '--year', '2025', stdout=out)
        self.assertIn('upload of 2025-12-31', out.getvalue())
