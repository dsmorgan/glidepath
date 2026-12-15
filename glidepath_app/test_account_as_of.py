"""Account entity and holdings ordered by file date (#109, ADR-0012).

Fixtures are synthetic. Expected datetimes go through as_of_for_storage, so the
tests hold with USE_TZ on or off (ADR-0011).
"""
import csv
import importlib
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from django.apps import apps as django_apps
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import file_dates
from .account_services import (
    current_uploads, get_portfolio_analysis, import_etrade_csv,
    import_fidelity_csv, ingest_nysaves_rows, missing_from_newer_exports,
    sync_accounts,
)
from .file_dates import as_of_for_storage, file_as_of, parse_file_datetime
from .models import (
    Account, AccountPosition, AccountUpload, HistoricalValue, Portfolio,
    PortfolioItem, User,
)

ET = ZoneInfo("America/New_York")
CAPTURE = "glidepath_app.management.commands.capture_year_end_values"
SAMPLE_FIDELITY = (Path(settings.BASE_DIR) / "sample_input"
                   / "Portfolio_Positions_Nov-08-2025.csv")


def et(*args):
    """A wall-clock time in Eastern time, as the database stores it."""
    return as_of_for_storage(datetime(*args, tzinfo=ET))


def fidelity_csv(rows, date_line='"Date downloaded Nov-08-2025 7:54 p.m ET"'):
    """rows: (account_number, account_name, symbol, value)."""
    lines = ["Account Number,Account Name,Symbol,Description,Quantity,Last Price,"
             "Current Value"]
    lines += [f"{a},{n},{s},{s} FUND,10,$1.00,${v}" for a, n, s, v in rows]
    lines += ["", '"Synthetic footer text."', ""]
    if date_line:
        lines.append(date_line)
    return SimpleUploadedFile("f.csv", "\n".join(lines).encode(), content_type="text/csv")


def etrade_csv(account="Rollover IRA -0001", generated="Generated at Nov 12 2025 05:44 PM ET"):
    text = "\n".join([
        "Account Summary",
        "Account,Net Account Value",
        f'"{account}",1000.00',
        "", "", "", "", "", "",
        "View Summary - All Positions",
        "Symbol,Last Price $,Change $,Change %,Quantity,Price Paid $,Day's Gain $,"
        "Total Gain $,Total Gain %,Value $",
        "VTI,100.00,1.00,1.00,5,90.00,5.00,50.00,11.1,500.00",
        "CASH,,,,,,,,,500.00",
        "TOTAL,,,,,,,,,1000.00",
        "",
        f'"{generated}"',
    ])
    return SimpleUploadedFile("e.csv", text.encode(), content_type="text/csv")


def _login(client, user):
    session = client.session
    session["user_id"] = str(user.id)
    session.save()


class ParseFileDatetimeTests(TestCase):
    def test_fidelity_format(self):
        self.assertEqual(parse_file_datetime("Date downloaded Nov-08-2025 7:54 p.m ET"),
                         datetime(2025, 11, 8, 19, 54, tzinfo=ET))

    def test_fidelity_morning_and_noon(self):
        self.assertEqual(parse_file_datetime("Date downloaded Jan-02-2026 9:05 a.m. ET").hour, 9)
        self.assertEqual(parse_file_datetime("Date downloaded Jan-02-2026 12:30 p.m ET").hour, 12)
        self.assertEqual(parse_file_datetime("Date downloaded Jan-02-2026 12:30 a.m ET").hour, 0)

    def test_etrade_format(self):
        self.assertEqual(parse_file_datetime("Generated at Nov 12 2025 05:44 PM ET"),
                         datetime(2025, 11, 12, 17, 44, tzinfo=ET))

    def test_numeric_date_and_other_zone(self):
        self.assertEqual(parse_file_datetime("As of 12/31/2025 4:00 PM CT"),
                         datetime(2025, 12, 31, 16, 0, tzinfo=ZoneInfo("America/Chicago")))

    def test_date_only_is_midnight_eastern(self):
        self.assertEqual(parse_file_datetime("Statement date December 31, 2025"),
                         datetime(2025, 12, 31, tzinfo=ET))

    def test_non_month_word_before_the_date_is_skipped(self):
        self.assertEqual(parse_file_datetime("Period 12 2025 ended, generated Nov 12 2025 9:00 AM"),
                         datetime(2025, 11, 12, 9, 0, tzinfo=ET))

    def test_unrecognized_text(self):
        for text in ("", None, "Date not found in file", "Bookmarklet import",
                     "Manual NYSaves entry", "Date downloaded Feb-30-2025 1:00 p.m ET",
                     "Date downloaded Nov-08-2025 13:00 p.m ET"):
            self.assertIsNone(parse_file_datetime(text), text)

    def test_file_as_of_falls_back_and_flags(self):
        now = timezone.now()
        self.assertEqual(file_as_of("Date not found in file", now), (now, "unparsed"))

    def test_file_date_after_upload_is_rejected(self):
        upload_time = et(2025, 11, 1, 12, 0)
        self.assertEqual(
            file_as_of("Date downloaded Nov-08-2025 7:54 p.m ET", upload_time),
            (upload_time, "unparsed"))

    def test_storage_form_follows_use_tz(self):
        value = datetime(2025, 11, 8, 19, 54, tzinfo=ET)
        with override_settings(USE_TZ=True):
            self.assertEqual(as_of_for_storage(value), value)
            self.assertTrue(timezone.is_aware(as_of_for_storage(value)))
        with override_settings(USE_TZ=False, TIME_ZONE="America/Chicago"):
            self.assertEqual(as_of_for_storage(value), datetime(2025, 11, 8, 18, 54))


class ImportAsOfTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="asof", email="asof@example.com")

    def test_sample_fidelity_export(self):
        with open(SAMPLE_FIDELITY, "rb") as fh:
            upload = import_fidelity_csv(fh, self.user, SAMPLE_FIDELITY.name)
        self.assertEqual(upload.as_of_source, "file")
        self.assertEqual(upload.as_of, et(2025, 11, 8, 19, 54))
        self.assertTrue(Account.objects.filter(user=self.user, institution="fidelity").exists())

    def test_etrade_export(self):
        upload = import_etrade_csv(etrade_csv(), self.user, "e.csv")
        self.assertEqual((upload.as_of, upload.as_of_source),
                         (et(2025, 11, 12, 17, 44), "file"))
        account = Account.objects.get(user=self.user)
        self.assertEqual((account.account_number, account.institution, account.last_as_of),
                         ("Rollover IRA -0001", "etrade", upload.as_of))

    def test_missing_date_line_uses_upload_time_and_is_flagged(self):
        upload = import_fidelity_csv(
            fidelity_csv([("X1", "IRA", "VTI", 100)], date_line=None), self.user, "f.csv")
        self.assertEqual(upload.file_datetime, "Date not found in file")
        self.assertEqual(upload.as_of_source, "unparsed")
        self.assertLess(abs((upload.as_of - upload.upload_datetime).total_seconds()), 5)

    def test_nysaves_is_as_of_the_import(self):
        result = ingest_nysaves_rows([{
            "Account Number": "N-1", "Account Name": "Kid A",
            "Portfolio Name": "Growth Stock Index Portfolio",
            "Units": "10", "Unit Price": "20", "Current Value": "200",
        }], self.user, "n.csv")
        upload = result["upload"]
        self.assertEqual(upload.as_of_source, "upload")
        self.assertLess(abs((timezone.now() - upload.as_of).total_seconds()), 5)
        account = Account.objects.get(user=self.user, account_number="N-1")
        self.assertEqual((account.institution, account.account_type, account.tax_type,
                          account.beneficiary), ("nysaves", "education", "529", "Kid A"))


class CurrentHoldingsByFileDateTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="order", email="order@example.com")
        self.portfolio = Portfolio.objects.create(user=self.user, name="pf")
        for account in ("A1", "B2"):
            PortfolioItem.objects.create(portfolio=self.portfolio, account_number=account,
                                         symbol="VTI")

    def _import(self, filename, date_line, rows):
        return import_fidelity_csv(fidelity_csv(rows, date_line), self.user, filename)

    def test_older_export_uploaded_later_does_not_become_current(self):
        newer = self._import("new.csv", '"Date downloaded Nov-10-2025 9:00 a.m ET"',
                             [("A1", "IRA", "VTI", 2000)])
        self._import("old.csv", '"Date downloaded Oct-01-2025 9:00 a.m ET"',
                     [("A1", "IRA", "VTI", 1000)])
        self.assertEqual(current_uploads(self.user, ["A1"])["A1"].id, newer.id)
        analysis = get_portfolio_analysis(self.portfolio)
        self.assertEqual(analysis["total_value"], 2000.0)
        self.assertEqual(Account.objects.get(account_number="A1").last_as_of, newer.as_of)

    def test_same_file_date_prefers_the_later_upload(self):
        first = self._import("a.csv", '"Date downloaded Nov-10-2025 9:00 a.m ET"',
                             [("A1", "IRA", "VTI", 1000)])
        second = self._import("b.csv", '"Date downloaded Nov-10-2025 9:00 a.m ET"',
                              [("A1", "IRA", "VTI", 1500)])
        AccountUpload.objects.filter(id=first.id).update(
            upload_datetime=second.upload_datetime - timedelta(minutes=5))
        self.assertEqual(current_uploads(self.user, ["A1"])["A1"].id, second.id)

    def test_account_missing_from_newer_export_keeps_dated_old_snapshot(self):
        old = self._import("old.csv", '"Date downloaded Sep-01-2025 9:00 a.m ET"',
                           [("A1", "IRA", "VTI", 1000), ("B2", "ROTH", "VTI", 500)])
        new = self._import("new.csv", '"Date downloaded Nov-10-2025 9:00 a.m ET"',
                           [("A1", "IRA", "VTI", 3000)])
        now = as_of_for_storage(datetime(2025, 11, 12, 12, 0, tzinfo=ET))
        with mock.patch("django.utils.timezone.now", return_value=now):
            analysis = get_portfolio_analysis(self.portfolio)
        self.assertEqual(analysis["total_value"], 3500.0)
        rows = {r["account_number"]: r for r in analysis["holdings_as_of"]}
        self.assertEqual(rows["A1"]["as_of"], new.as_of)
        self.assertFalse(rows["A1"]["stale"])
        self.assertEqual(rows["B2"]["as_of"], old.as_of)
        self.assertTrue(rows["B2"]["stale"])
        self.assertEqual(analysis["as_of"], old.as_of)  # the oldest snapshot
        self.assertTrue(analysis["as_of_stale"])

    def test_account_without_uploads_is_listed_without_a_date(self):
        self._import("a.csv", '"Date downloaded Nov-10-2025 9:00 a.m ET"',
                     [("A1", "IRA", "VTI", 1000)])
        rows = {r["account_number"]: r for r in
                get_portfolio_analysis(self.portfolio)["holdings_as_of"]}
        self.assertIsNone(rows["B2"]["as_of"])

    def test_deleting_the_current_upload_falls_back_and_resyncs(self):
        old = self._import("old.csv", '"Date downloaded Oct-01-2025 9:00 a.m ET"',
                           [("A1", "IRA", "VTI", 1000)])
        new = self._import("new.csv", '"Date downloaded Nov-10-2025 9:00 a.m ET"',
                           [("A1", "IRA", "VTI", 2000)])
        _login(self.client, self.user)
        self.client.post(reverse("delete_account_upload", args=[new.id]))
        self.assertEqual(Account.objects.get(account_number="A1").last_as_of, old.as_of)
        self.client.post(reverse("delete_account_upload", args=[old.id]))
        account = Account.objects.get(account_number="A1")
        self.assertIsNone(account.last_as_of)

    def test_sync_keeps_tax_type_and_beneficiary_edits(self):
        self._import("a.csv", '"Date downloaded Oct-01-2025 9:00 a.m ET"',
                     [("A1", "IRA", "VTI", 1000)])
        Account.objects.filter(account_number="A1").update(tax_type="roth",
                                                           beneficiary="someone")
        self._import("b.csv", '"Date downloaded Nov-01-2025 9:00 a.m ET"',
                     [("A1", "IRA 2", "VTI", 1000)])
        account = Account.objects.get(account_number="A1")
        self.assertEqual((account.name, account.tax_type, account.beneficiary),
                         ("IRA 2", "roth", "someone"))


class AsOfDisplayTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="disp", email="disp@example.com")
        _login(self.client, self.user)
        self.upload = import_fidelity_csv(
            fidelity_csv([("A1", "IRA", "VTI", 1000)],
                         '"Date downloaded Sep-01-2025 9:00 a.m ET"'),
            self.user, "f.csv")
        self.portfolio = Portfolio.objects.create(user=self.user, name="pf")
        PortfolioItem.objects.create(portfolio=self.portfolio, account_number="A1",
                                     symbol="VTI")

    def test_accounts_page_lists_accounts_with_as_of_and_stale_badge(self):
        content = self.client.get(reverse("accounts")).content.decode()
        self.assertIn('id="accounts-table"', content)
        self.assertIn("Sep 1, 2025", content)
        self.assertIn("stale", content)

    def test_upload_detail_shows_as_of_and_source(self):
        content = self.client.get(
            reverse("view_account_upload", args=[self.upload.id])).content.decode()
        self.assertIn("Holdings as of:", content)
        self.assertIn("File date", content)

    def test_portfolio_page_shows_per_account_as_of(self):
        content = self.client.get(
            reverse("portfolios") + f"?portfolio={self.portfolio.id}").content.decode()
        self.assertIn('id="holdings-as-of"', content)
        self.assertIn("Sep 1, 2025", content)
        self.assertIn("Upload a newer export", content)

    def test_csv_download_has_as_of_table(self):
        content = self.client.get(
            reverse("download_portfolio_csv", args=[self.portfolio.id])).content.decode()
        self.assertIn("Account,Holdings As Of,Status", content)
        self.assertRegex(content, r"A1,2025-09-01,stale \(\d+ days old\)")

    def test_csv_download_neutralizes_formula_cells(self):
        for number in ("=HYPERLINK(1)", "+1", "-1", "@SUM(1)", "\tx"):
            AccountPosition.objects.create(
                upload=self.upload, account_number=number, account_name="x",
                symbol="VTI", description="", current_value="1")
            PortfolioItem.objects.create(portfolio=self.portfolio,
                                         account_number=number, symbol="VTI")
        content = self.client.get(
            reverse("download_portfolio_csv", args=[self.portfolio.id])).content.decode()
        rows = list(csv.reader(StringIO(content)))
        first_cells = [row[0] for row in rows if row]
        for number in ("=HYPERLINK(1)", "+1", "-1", "@SUM(1)", "\tx"):
            self.assertIn("'" + number, first_cells)
            self.assertNotIn(number, first_cells)

    def test_unparsed_upload_is_flagged_on_accounts_page(self):
        import_fidelity_csv(fidelity_csv([("C3", "IRA", "VTI", 1)], date_line=None),
                            self.user, "nodate.csv")
        content = self.client.get(reverse("accounts")).content.decode()
        self.assertIn("File date not recognized", content)


class EducationDashboardAsOfTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="edu", email="edu@example.com")
        _login(self.client, self.user)
        self.portfolio = Portfolio.objects.create(
            user=self.user, name="529", account_type="education",
            year_born=2015, enrollment_age=18)
        slug = None
        for name, units, filename, as_of in (
                ("Growth Stock Index Portfolio", "10", "new", et(2025, 11, 1, 12, 0)),
                ("Growth Stock Index Portfolio", "99", "old", et(2025, 6, 1, 12, 0))):
            upload = ingest_nysaves_rows([{
                "Account Number": "N-1", "Account Name": "Kid",
                "Portfolio Name": name, "Units": units,
                "Unit Price": "1", "Current Value": units,
            }], self.user, filename)["upload"]
            # Give the snapshot a file date, as a dated export has, so the next
            # import doesn't supersede it as an import-time snapshot.
            AccountUpload.objects.filter(id=upload.id).update(
                as_of=as_of, as_of_source='file')
            slug = upload.positions.first().symbol
        PortfolioItem.objects.create(portfolio=self.portfolio, account_number="N-1",
                                     symbol=slug)

    def test_holdings_come_from_the_latest_file_date(self):
        response = self.client.get(reverse("education_dashboard", args=[self.portfolio.id]))
        holdings = response.context["holdings"]
        self.assertEqual([h["units"] for h in holdings], ["10"])
        self.assertEqual(holdings[0]["as_of"], et(2025, 11, 1, 12, 0))
        self.assertContains(response, "Holdings As Of")


class CaptureUsesFileDateTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="cap", email="cap@example.com")

    def test_year_end_export_uploaded_late_counts_as_year_end(self):
        upload = import_fidelity_csv(
            fidelity_csv([("A1", "IRA", "VTI", 1234)],
                         '"Date downloaded Dec-31-2025 4:30 p.m ET"'),
            self.user, "dec31.csv")
        # Uploaded three weeks into January: by upload time it would be 24 days
        # from the year end and wait; by file date it is 7.5 hours away.
        AccountUpload.objects.filter(id=upload.id).update(
            upload_datetime=et(2026, 1, 24, 10, 0))
        out = StringIO()
        with mock.patch(CAPTURE + "._today", return_value=datetime(2026, 1, 10).date()):
            call_command("capture_year_end_values", stdout=out)
        value = HistoricalValue.objects.get(user=self.user, year=2025, account_number="A1")
        self.assertEqual(str(value.value), "1234.00")

    def test_export_dated_after_the_window_is_skipped(self):
        import_fidelity_csv(
            fidelity_csv([("A1", "IRA", "VTI", 1234)],
                         '"Date downloaded Mar-02-2026 4:30 p.m ET"'),
            self.user, "mar.csv")
        out = StringIO()
        with mock.patch(CAPTURE + "._today", return_value=datetime(2026, 3, 10).date()):
            call_command("capture_year_end_values", "--year", "2025", stdout=out)
        self.assertFalse(HistoricalValue.objects.filter(user=self.user).exists())
        self.assertIn("no upload in 2025 window", out.getvalue())


class BackfillMigrationTests(TestCase):
    migration = importlib.import_module(
        "glidepath_app.migrations.0037_backfill_upload_as_of_and_accounts")

    def setUp(self):
        self.user = User.objects.create(username="mig", email="mig@example.com")

    def _upload(self, upload_type, file_datetime, account, name, uploaded):
        upload = AccountUpload.objects.create(
            user=self.user, upload_type=upload_type, file_datetime=file_datetime,
            filename=f"{file_datetime}.csv",
            account_type="education" if upload_type == "nysaves" else "retirement")
        AccountUpload.objects.filter(id=upload.id).update(upload_datetime=uploaded)
        AccountPosition.objects.create(upload=upload, account_number=account,
                                       account_name=name, symbol="VTI", description="")
        return upload

    def test_backfill(self):
        newer = self._upload("fidelity", "Date downloaded Nov-10-2025 9:00 a.m ET",
                             "A1", "IRA new", et(2025, 11, 10, 10, 0))
        older = self._upload("fidelity", "Date downloaded Oct-01-2025 9:00 a.m ET",
                             "A1", "IRA old", et(2025, 12, 1, 10, 0))
        junk = self._upload("etrade", "Date not found in file", "E1", "Brokerage",
                            et(2025, 12, 2, 10, 0))
        future = self._upload("fidelity", "Date downloaded Dec-25-2025 9:00 a.m ET",
                              "F1", "IRA", et(2025, 12, 2, 10, 0))
        nysaves = self._upload("nysaves", "Bookmarklet import", "N1", "Kid",
                               et(2025, 12, 3, 10, 0))

        self.migration.backfill(django_apps, None)

        def stamp(upload):
            upload.refresh_from_db()
            return upload.as_of, upload.as_of_source
        self.assertEqual(stamp(newer), (et(2025, 11, 10, 9, 0), "file"))
        self.assertEqual(stamp(older), (et(2025, 10, 1, 9, 0), "file"))
        self.assertEqual(stamp(junk), (et(2025, 12, 2, 10, 0), "unparsed"))
        self.assertEqual(stamp(future), (et(2025, 12, 2, 10, 0), "unparsed"))
        self.assertEqual(stamp(nysaves), (et(2025, 12, 3, 10, 0), "upload"))

        accounts = {a.account_number: a for a in Account.objects.filter(user=self.user)}
        self.assertEqual(set(accounts), {"A1", "E1", "F1", "N1"})
        # The newer file wins even though it was uploaded first.
        self.assertEqual((accounts["A1"].name, accounts["A1"].last_as_of),
                         ("IRA new", et(2025, 11, 10, 9, 0)))
        self.assertEqual((accounts["N1"].tax_type, accounts["N1"].beneficiary,
                          accounts["N1"].institution), ("529", "Kid", "nysaves"))
        self.assertEqual(accounts["E1"].institution, "etrade")
        # Running it again (as a sync would) changes nothing.
        self.migration.backfill(django_apps, None)
        self.assertEqual(Account.objects.filter(user=self.user).count(), 4)

    def test_rerun_keeps_tax_type_and_beneficiary_edits(self):
        self._upload("nysaves", "Bookmarklet import", "N1", "Kid", et(2025, 12, 3, 10, 0))
        self.migration.backfill(django_apps, None)
        Account.objects.filter(account_number="N1").update(tax_type="", beneficiary="Edited")
        self.migration.backfill(django_apps, None)
        account = Account.objects.get(account_number="N1")
        self.assertEqual((account.tax_type, account.beneficiary), ("", "Edited"))

    def test_backfill_uses_the_unparsed_ranking(self):
        self._upload("fidelity", "Date not found in file", "A1", "unparsed",
                     et(2025, 11, 20, 9, 0))
        self._upload("fidelity", "Date downloaded Nov-15-2025 9:00 a.m ET", "A1", "dated",
                     et(2025, 11, 25, 9, 0))
        self.migration.backfill(django_apps, None)
        self.assertEqual(Account.objects.get(account_number="A1").name, "dated")

    def test_refuses_under_use_tz_before_the_time_zone_migration(self):
        with override_settings(USE_TZ=True), \
                mock.patch.object(self.migration, "MigrationRecorder") as rec:
            rec.return_value.applied_migrations.return_value = {
                ("glidepath_app", "0032_encrypt_existing_secrets"): None}
            with self.assertRaisesMessage(RuntimeError, "time-zone conversion migration"):
                self.migration._require_utc_conversion(None)
            rec.return_value.applied_migrations.return_value = {
                ("glidepath_app", "0033_convert_naive_datetimes_to_utc"): None}
            self.migration._require_utc_conversion(None)  # no error
        with override_settings(USE_TZ=False):
            self.migration._require_utc_conversion(None)  # naive storage: nothing to wait for

    def test_backfill_matches_sync_accounts(self):
        self._upload("fidelity", "Date downloaded Nov-10-2025 9:00 a.m ET",
                     "A1", "IRA", et(2025, 11, 10, 10, 0))
        self.migration.backfill(django_apps, None)
        migrated = Account.objects.get(user=self.user, account_number="A1")
        Account.objects.all().delete()
        sync_accounts(self.user)
        synced = Account.objects.get(user=self.user, account_number="A1")
        for field in ("name", "institution", "account_type", "tax_type",
                      "beneficiary", "last_as_of"):
            self.assertEqual(getattr(migrated, field), getattr(synced, field), field)


class StaleThresholdTests(TestCase):
    def test_threshold(self):
        now = timezone.now()
        days = file_dates.STALE_AFTER_DAYS
        self.assertFalse(file_dates.is_stale(now - timedelta(days=days), now))
        self.assertTrue(file_dates.is_stale(now - timedelta(days=days + 1), now))
        self.assertFalse(file_dates.is_stale(None, now))


class UnparsedRankingTests(TestCase):
    """An unparsed upload's as_of is only its upload time, so it is compared
    with dated uploads by upload time (ADR-0012)."""

    def setUp(self):
        self.user = User.objects.create(username="rank", email="rank@example.com")

    def _upload(self, date_line, uploaded, value):
        upload = import_fidelity_csv(
            fidelity_csv([("A1", "IRA", "VTI", value)], date_line), self.user,
            f"{uploaded}.csv")
        AccountUpload.objects.filter(id=upload.id).update(upload_datetime=uploaded)
        if upload.as_of_source == "unparsed":
            AccountUpload.objects.filter(id=upload.id).update(as_of=uploaded)
        upload.refresh_from_db()
        return upload

    def test_dated_export_uploaded_later_beats_unparsed(self):
        unparsed = self._upload(None, et(2025, 11, 20, 9, 0), 1)
        dated = self._upload('"Date downloaded Nov-15-2025 9:00 a.m ET"',
                             et(2025, 11, 25, 9, 0), 2)
        self.assertEqual(unparsed.as_of_source, "unparsed")
        self.assertEqual(current_uploads(self.user, ["A1"])["A1"].id, dated.id)

    def test_unparsed_uploaded_after_the_dated_export_wins(self):
        self._upload('"Date downloaded Nov-15-2025 9:00 a.m ET"', et(2025, 11, 16, 9, 0), 2)
        unparsed = self._upload(None, et(2025, 11, 20, 9, 0), 1)
        self.assertEqual(current_uploads(self.user, ["A1"])["A1"].id, unparsed.id)

    def test_mixed_order_is_resolved_against_the_newest_dated_export(self):
        # Dated: Nov 10 data uploaded Nov 11, Nov 1 data uploaded Dec 1 (a late
        # backfill). Unparsed uploaded Nov 20. The newest dated data is Nov 10,
        # uploaded Nov 11, and the unparsed upload came after it.
        self._upload('"Date downloaded Nov-01-2025 9:00 a.m ET"', et(2025, 12, 1, 9, 0), 1)
        self._upload('"Date downloaded Nov-10-2025 9:00 a.m ET"', et(2025, 11, 11, 9, 0), 2)
        unparsed = self._upload(None, et(2025, 11, 20, 9, 0), 3)
        self.assertEqual(current_uploads(self.user, ["A1"])["A1"].id, unparsed.id)


class MissingFromNewerExportTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="miss", email="miss@example.com")
        _login(self.client, self.user)
        self.portfolio = Portfolio.objects.create(user=self.user, name="pf")
        for account in ("A1", "B2", "C3"):
            PortfolioItem.objects.create(portfolio=self.portfolio, account_number=account,
                                         symbol="VTI")

    def _fidelity(self, filename, date_line, rows):
        return import_fidelity_csv(fidelity_csv(rows, date_line), self.user, filename)

    def _rollover(self):
        # A1 rolls over into C3: the next export lists B2 and C3 only.
        self._fidelity("sep.csv", '"Date downloaded Nov-01-2025 9:00 a.m ET"',
                       [("A1", "IRA", "VTI", 1000), ("B2", "ROTH", "VTI", 500)])
        return self._fidelity("nov.csv", '"Date downloaded Nov-10-2025 9:00 a.m ET"',
                              [("B2", "ROTH", "VTI", 500), ("C3", "IRA 2", "VTI", 1000)])

    def test_left_out_account_is_flagged_at_once_but_still_counted(self):
        newer = self._rollover()
        now = et(2025, 11, 11, 9, 0)
        with mock.patch("django.utils.timezone.now", return_value=now):
            analysis = get_portfolio_analysis(self.portfolio)
        self.assertEqual(analysis["total_value"], 2500.0)
        rows = {r["account_number"]: r for r in analysis["holdings_as_of"]}
        self.assertEqual(rows["A1"]["missing_from"].id, newer.id)
        self.assertFalse(rows["A1"]["stale"])
        self.assertIsNone(rows["B2"]["missing_from"])
        self.assertTrue(analysis["as_of_missing"])

    def test_pages_show_the_missing_note(self):
        self._rollover()
        for url in (reverse("portfolios") + f"?portfolio={self.portfolio.id}",
                    reverse("accounts")):
            content = self.client.get(url).content.decode()
            self.assertIn("ot in the newest Fidelity export of Nov 10, 2025", content, url)
        content = self.client.get(
            reverse("download_portfolio_csv", args=[self.portfolio.id])).content.decode()
        self.assertIn('A1,2025-11-01,"not in the newest Fidelity export of Nov 10, 2025', content)

    def test_separate_exports_without_shared_accounts_are_not_flagged(self):
        # Two Fidelity logins (or one-account E-Trade files) never list the
        # same account, so neither leaves the other's accounts out.
        self._fidelity("a.csv", '"Date downloaded Nov-01-2025 9:00 a.m ET"',
                       [("A1", "IRA", "VTI", 1000)])
        self._fidelity("b.csv", '"Date downloaded Nov-10-2025 9:00 a.m ET"',
                       [("B2", "401K", "VTI", 500)])
        import_etrade_csv(etrade_csv("Brokerage -0002", "Generated at Nov 12 2025 05:44 PM ET"),
                          self.user, "e2.csv")
        import_etrade_csv(etrade_csv("Brokerage -0003", "Generated at Nov 14 2025 05:44 PM ET"),
                          self.user, "e3.csv")
        snapshots = current_uploads(self.user, ["A1", "B2", "Brokerage -0002", "Brokerage -0003"])
        self.assertEqual(missing_from_newer_exports(self.user, snapshots), {})

    def test_an_older_export_without_the_account_does_not_flag_it(self):
        self._fidelity("old.csv", '"Date downloaded Oct-01-2025 9:00 a.m ET"',
                       [("B2", "ROTH", "VTI", 500)])
        self._fidelity("new.csv", '"Date downloaded Nov-10-2025 9:00 a.m ET"',
                       [("A1", "IRA", "VTI", 1000), ("B2", "ROTH", "VTI", 500)])
        snapshots = current_uploads(self.user, ["A1", "B2"])
        self.assertEqual(missing_from_newer_exports(self.user, snapshots), {})

    def test_capture_skips_left_out_account_unless_final(self):
        self._fidelity("dec.csv", '"Date downloaded Dec-31-2025 4:00 p.m ET"',
                       [("A1", "IRA", "VTI", 1000), ("B2", "ROTH", "VTI", 500)])
        self._fidelity("jan.csv", '"Date downloaded Jan-02-2026 4:00 p.m ET"',
                       [("B2", "ROTH", "VTI", 510), ("C3", "IRA 2", "VTI", 1000)])
        out = StringIO()
        with mock.patch(CAPTURE + "._today", return_value=datetime(2026, 1, 10).date()):
            call_command("capture_year_end_values", stdout=out)
        recorded = set(HistoricalValue.objects.filter(user=self.user)
                       .values_list("account_number", flat=True))
        self.assertEqual(recorded, {"B2", "C3"})
        self.assertIn("not in the newest Fidelity export of Jan 2, 2026", out.getvalue())
        self.assertIn("1 not in their institution's newest export", out.getvalue())
        with mock.patch(CAPTURE + "._today", return_value=datetime(2026, 1, 10).date()):
            call_command("capture_year_end_values", "--final", stdout=StringIO())
        self.assertTrue(HistoricalValue.objects.filter(
            user=self.user, account_number="A1", year=2025).exists())

    def test_export_after_the_window_does_not_block_capture(self):
        self._fidelity("dec.csv", '"Date downloaded Dec-31-2025 4:00 p.m ET"',
                       [("A1", "IRA", "VTI", 1000), ("B2", "ROTH", "VTI", 500)])
        self._fidelity("mar.csv", '"Date downloaded Mar-02-2026 4:00 p.m ET"',
                       [("B2", "ROTH", "VTI", 510)])
        with mock.patch(CAPTURE + "._today", return_value=datetime(2026, 3, 10).date()):
            call_command("capture_year_end_values", "--year", "2025", stdout=StringIO())
        self.assertTrue(HistoricalValue.objects.filter(
            user=self.user, account_number="A1", year=2025).exists())


class NysavesStaleWordingTests(TestCase):
    def test_stale_529_says_reimport(self):
        user = User.objects.create(username="nyw", email="nyw@example.com")
        _login(self.client, user)
        upload = ingest_nysaves_rows([{
            "Account Number": "N-9", "Account Name": "Kid",
            "Portfolio Name": "Growth Stock Index Portfolio",
            "Units": "1", "Unit Price": "1", "Current Value": "1",
        }], user, "n.csv")["upload"]
        AccountUpload.objects.filter(id=upload.id).update(
            as_of=timezone.now() - timedelta(days=60))
        portfolio = Portfolio.objects.create(user=user, name="529", account_type="education")
        PortfolioItem.objects.create(portfolio=portfolio, account_number="N-9",
                                     symbol=upload.positions.first().symbol)
        content = self.client.get(
            reverse("portfolios") + f"?portfolio={portfolio.id}").content.decode()
        self.assertIn("Re-import it from NYSaves", content)
        self.assertNotIn("Upload a newer export", content)
