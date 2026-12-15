"""Re-upload replacement (#120, ADR-0012).

An upload replaces an earlier one only when it is the same snapshot of the
same accounts: same user, same source, same data date, and no account dropped.
The filename never decides. Snapshots dated by import time (NYSaves, files with
no date line) replace only one from the same local calendar day. Synthetic
data only.
"""
import json
from datetime import datetime
from io import StringIO
from unittest import mock
from zoneinfo import ZoneInfo

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from .account_services import (
    import_etrade_csv, import_fidelity_csv, ingest_nysaves_rows,
)
from . import import_tokens
from .file_dates import as_of_for_storage
from .models import AccountPosition, AccountUpload, HistoricalValue, ImportToken, User

NYSAVES_FUND = "Growth Stock Index Portfolio"
NYSAVES_FUND_2 = "Bond Market Index Portfolio"
ET = ZoneInfo("America/New_York")
CAPTURE = "glidepath_app.management.commands.capture_year_end_values"
NO_DATE_LINE = '"Synthetic note with no date line"'


def et(*args):
    """A wall-clock time in Eastern time, as the database stores it."""
    return as_of_for_storage(datetime(*args, tzinfo=ET))


def at(*args):
    """Run the import at this Eastern wall-clock time."""
    return mock.patch("django.utils.timezone.now", return_value=et(*args))


def fail_on_second_position():
    """Make the second AccountPosition.objects.create of an import raise."""
    real = AccountPosition.objects.create
    calls = []

    def create(**kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("simulated failure")
        return real(**kwargs)
    return mock.patch.object(AccountPosition.objects, "create", side_effect=create)


def fidelity(rows, date_line='"Date downloaded Nov-08-2025 7:54 p.m ET"'):
    """rows: (account_number, symbol)."""
    lines = ["Account Number,Account Name,Symbol,Description,Quantity,Last Price,"
             "Current Value"]
    lines += [f"{a},Acct {a},{s},{s} FUND,10,$1.00,$10.00" for a, s in rows]
    lines += ["", '"Synthetic footer text."', ""]
    if date_line:
        lines.append(date_line)
    return SimpleUploadedFile("f.csv", "\n".join(lines).encode())


def etrade(account, generated="Generated at Nov 12 2025 05:44 PM ET",
           symbols=("VTI",)):
    text = "\n".join([
        "Account Summary",
        "Account,Net Account Value",
        f'"{account}",1000.00',
        "", "", "", "", "", "",
        "View Summary - All Positions",
        "Symbol,Last Price $,Change $,Change %,Quantity,Price Paid $,Day's Gain $,"
        "Total Gain $,Total Gain %,Value $",
        *[f"{symbol},100.00,1.00,1.00,5,90.00,5.00,50.00,11.1,500.00"
          for symbol in symbols],
        "TOTAL,,,,,,,,,500.00",
        "",
        f'"{generated}"',
    ])
    return SimpleUploadedFile("e.csv", text.encode())


def nysaves(user, account, filename, units="10", funds=(NYSAVES_FUND,)):
    return nysaves_result(user, account, filename, units, funds)["upload"]


def nysaves_result(user, account, filename, units="10", funds=(NYSAVES_FUND,)):
    return ingest_nysaves_rows([{
        "Account Number": account, "Account Name": "Kid",
        "Portfolio Name": fund, "Units": units,
        "Unit Price": "1", "Current Value": units,
    } for fund in funds], user, filename)


class ReuploadTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="re", email="re@example.com")
        self.other = User.objects.create(username="re2", email="re2@example.com")

    def uploads(self, upload_type, user=None):
        return AccountUpload.objects.filter(user=user or self.user,
                                            upload_type=upload_type)

    # E-Trade

    def test_etrade_two_accounts_same_filename_both_kept(self):
        import_etrade_csv(etrade("IRA -0001"), self.user, "PortfolioDownload.csv")
        import_etrade_csv(etrade("Brokerage -0002"), self.user, "PortfolioDownload.csv")
        self.assertEqual(self.uploads("etrade").count(), 2)

    def test_etrade_identical_reupload_replaces_under_a_new_filename(self):
        first = import_etrade_csv(etrade("IRA -0001"), self.user, "a.csv")
        second = import_etrade_csv(etrade("IRA -0001"), self.user, "b.csv")
        self.assertEqual(list(self.uploads("etrade")), [second])
        self.assertFalse(AccountUpload.objects.filter(pk=first.pk).exists())

    def test_etrade_same_account_new_date_keeps_the_older_snapshot(self):
        import_etrade_csv(etrade("IRA -0001"), self.user, "same.csv")
        import_etrade_csv(
            etrade("IRA -0001", generated="Generated at Dec 12 2025 05:44 PM ET"),
            self.user, "same.csv")
        self.assertEqual(self.uploads("etrade").count(), 2)

    # Fidelity

    def test_fidelity_identical_reupload_replaces(self):
        import_fidelity_csv(fidelity([("A1", "VTI"), ("A2", "VXUS")]), self.user, "x.csv")
        second = import_fidelity_csv(
            fidelity([("A1", "VTI"), ("A2", "VXUS")]), self.user, "y.csv")
        self.assertEqual(list(self.uploads("fidelity")), [second])

    def test_fidelity_other_accounts_same_filename_both_kept(self):
        import_fidelity_csv(fidelity([("A1", "VTI")]), self.user, "same.csv")
        import_fidelity_csv(fidelity([("B1", "VTI")]), self.user, "same.csv")
        self.assertEqual(self.uploads("fidelity").count(), 2)

    def test_fidelity_reupload_with_fewer_accounts_keeps_the_old_one(self):
        old = import_fidelity_csv(fidelity([("A1", "VTI"), ("A2", "VXUS")]),
                                  self.user, "same.csv")
        import_fidelity_csv(fidelity([("A1", "VTI")]), self.user, "same.csv")
        self.assertEqual(self.uploads("fidelity").count(), 2)
        self.assertTrue(AccountPosition.objects.filter(
            upload=old, account_number="A2").exists())

    def test_fidelity_reupload_with_more_accounts_replaces_the_subset(self):
        import_fidelity_csv(fidelity([("A1", "VTI")]), self.user, "same.csv")
        second = import_fidelity_csv(fidelity([("A1", "VTI"), ("A2", "VXUS")]),
                                     self.user, "same.csv")
        self.assertEqual(list(self.uploads("fidelity")), [second])

    def test_fidelity_new_date_keeps_the_older_snapshot(self):
        import_fidelity_csv(fidelity([("A1", "VTI")]), self.user, "same.csv")
        import_fidelity_csv(
            fidelity([("A1", "VTI")],
                     date_line='"Date downloaded Dec-08-2025 7:54 p.m ET"'),
            self.user, "same.csv")
        self.assertEqual(self.uploads("fidelity").count(), 2)

    def test_unparsed_date_matches_on_the_date_line_text(self):
        line = '"Date downloaded sometime"'
        import_fidelity_csv(fidelity([("A1", "VTI")], date_line=line),
                            self.user, "a.csv")
        second = import_fidelity_csv(fidelity([("A1", "VTI")], date_line=line),
                                     self.user, "b.csv")
        self.assertEqual(second.as_of_source, "unparsed")
        self.assertEqual(list(self.uploads("fidelity")), [second])
        import_fidelity_csv(
            fidelity([("A1", "VTI")], date_line='"Date downloaded other text"'),
            self.user, "c.csv")
        self.assertEqual(self.uploads("fidelity").count(), 2)

    # NYSaves

    def test_nysaves_other_account_same_filename_kept(self):
        nysaves(self.user, "N-1", "bookmarklet")
        nysaves(self.user, "N-2", "bookmarklet")
        self.assertEqual(self.uploads("nysaves").count(), 2)

    def test_nysaves_same_account_reimport_replaces_under_a_new_filename(self):
        with at(2025, 12, 30, 9, 0):
            nysaves(self.user, "N-1", "one")
        with at(2025, 12, 30, 10, 0):
            second = nysaves(self.user, "N-1", "two", units="12")
        self.assertEqual(list(self.uploads("nysaves")), [second])

    def test_nysaves_does_not_replace_a_dated_snapshot(self):
        old = nysaves(self.user, "N-1", "one")
        AccountUpload.objects.filter(pk=old.pk).update(as_of_source="file")
        nysaves(self.user, "N-1", "one")
        self.assertEqual(self.uploads("nysaves").count(), 2)

    # Scope

    def test_other_users_and_sources_are_never_replaced(self):
        mine = import_etrade_csv(etrade("IRA -0001"), self.user, "same.csv")
        import_etrade_csv(etrade("IRA -0001"), self.other, "same.csv")
        import_fidelity_csv(fidelity([("IRA -0001", "VTI")],
                                     date_line='"Generated at Nov 12 2025 05:44 PM ET"'),
                            self.user, "same.csv")
        self.assertTrue(AccountUpload.objects.filter(pk=mine.pk).exists())
        self.assertEqual(self.uploads("etrade", self.other).count(), 1)
        self.assertEqual(self.uploads("fidelity").count(), 1)

    # Files with no date line (finding: the "Date not found" text matched)

    def test_dateless_files_on_different_days_are_both_kept(self):
        for importer, make in (
                (import_fidelity_csv,
                 lambda: fidelity([("A1", "VTI")], date_line=NO_DATE_LINE)),
                (import_etrade_csv,
                 lambda: etrade("IRA -0001", generated="Synthetic note"))):
            with self.subTest(importer=importer.__name__):
                with at(2025, 12, 31, 16, 0):
                    dec = importer(make(), self.user, "same.csv")
                with at(2026, 1, 15, 9, 0):
                    jan = importer(make(), self.user, "same.csv")
                self.assertEqual(dec.file_datetime, "Date not found in file")
                self.assertEqual(dec.as_of_source, "unparsed")
                self.assertTrue(AccountUpload.objects.filter(pk=dec.pk).exists())
                self.assertEqual(jan.replaced_uploads, 0)

    def test_dateless_file_reuploaded_the_same_day_replaces(self):
        with at(2025, 12, 31, 9, 0):
            import_fidelity_csv(fidelity([("A1", "VTI")], date_line=None),
                                self.user, "a.csv")
        with at(2025, 12, 31, 20, 0):
            second = import_fidelity_csv(fidelity([("A1", "VTI")], date_line=None),
                                         self.user, "b.csv")
        self.assertEqual(list(self.uploads("fidelity")), [second])
        self.assertEqual(second.replaced_uploads, 1)
        with at(2025, 12, 31, 9, 0):
            import_etrade_csv(etrade("IRA -0001", generated="Synthetic note"),
                              self.user, "a.csv")
        with at(2025, 12, 31, 20, 0):
            second = import_etrade_csv(etrade("IRA -0001", generated="Synthetic note"),
                                       self.user, "b.csv")
        self.assertEqual(list(self.uploads("etrade")), [second])

    def test_dateless_files_either_side_of_local_midnight_are_both_kept(self):
        # 11:30 pm and 12:30 am Eastern are the same UTC day.
        with at(2025, 12, 30, 23, 30):
            import_fidelity_csv(fidelity([("A1", "VTI")], date_line=None),
                                self.user, "a.csv")
        with at(2025, 12, 31, 0, 30):
            import_fidelity_csv(fidelity([("A1", "VTI")], date_line=None),
                                self.user, "a.csv")
        self.assertEqual(self.uploads("fidelity").count(), 2)

    def test_dateless_file_never_replaces_an_unrecognized_date_line(self):
        with at(2025, 12, 31, 9, 0):
            import_fidelity_csv(fidelity([("A1", "VTI")],
                                         date_line='"Date downloaded sometime"'),
                                self.user, "a.csv")
        with at(2025, 12, 31, 10, 0):
            import_fidelity_csv(fidelity([("A1", "VTI")], date_line=None),
                                self.user, "a.csv")
        with at(2025, 12, 31, 11, 0):
            import_fidelity_csv(fidelity([("A1", "VTI")],
                                         date_line='"Date downloaded sometime"'),
                                self.user, "a.csv")
        self.assertEqual(
            sorted(u.file_datetime for u in self.uploads("fidelity")),
            ["Date downloaded sometime", "Date not found in file"])

    # NYSaves keeps one import-time snapshot per local day

    def test_nysaves_imports_on_different_days_are_kept_for_year_end(self):
        with at(2025, 12, 30, 12, 0):
            dec = nysaves(self.user, "N-1", "bookmarklet", units="10")
        with at(2026, 1, 5, 12, 0):
            jan = nysaves(self.user, "N-1", "bookmarklet", units="12")
        self.assertEqual(set(self.uploads("nysaves")), {dec, jan})
        with mock.patch(CAPTURE + "._today", return_value=datetime(2026, 1, 10).date()):
            call_command("capture_year_end_values", stdout=StringIO())
        value = HistoricalValue.objects.get(user=self.user, year=2025,
                                            account_number="N-1")
        self.assertEqual(str(value.value), "10.00")

    def test_nysaves_two_sends_the_same_day_replace(self):
        with at(2025, 12, 30, 9, 0):
            nysaves(self.user, "N-1", "bookmarklet", units="10")
        with at(2025, 12, 30, 21, 0):
            result = nysaves_result(self.user, "N-1", "bookmarklet", units="12")
        self.assertEqual(list(self.uploads("nysaves")), [result["upload"]])
        self.assertEqual(result["replaced"], 1)

    def test_nysaves_sends_either_side_of_local_midnight_are_both_kept(self):
        # 11:30 pm and 12:30 am Eastern are the same UTC day.
        with at(2025, 12, 30, 23, 30):
            nysaves(self.user, "N-1", "bookmarklet")
        with at(2025, 12, 31, 0, 30):
            nysaves(self.user, "N-1", "bookmarklet")
        self.assertEqual(self.uploads("nysaves").count(), 2)

    # A failed import keeps the earlier upload (atomicity)

    def assert_failed_reimport_keeps(self, earlier, importer):
        positions = set(earlier.positions.values_list("pk", flat=True))
        with fail_on_second_position(), self.assertRaises(RuntimeError):
            importer()
        self.assertEqual(list(AccountUpload.objects.all()), [earlier])
        self.assertEqual(set(earlier.positions.values_list("pk", flat=True)), positions)
        self.assertEqual(AccountPosition.objects.count(), len(positions))

    def test_fidelity_failed_reimport_keeps_the_earlier_upload(self):
        rows = [("A1", "VTI"), ("A1", "VXUS")]
        earlier = import_fidelity_csv(fidelity(rows), self.user, "a.csv")
        self.assert_failed_reimport_keeps(
            earlier, lambda: import_fidelity_csv(fidelity(rows), self.user, "b.csv"))

    def test_etrade_failed_reimport_keeps_the_earlier_upload(self):
        symbols = ("VTI", "VXUS")
        earlier = import_etrade_csv(etrade("IRA -0001", symbols=symbols),
                                    self.user, "a.csv")
        self.assert_failed_reimport_keeps(
            earlier, lambda: import_etrade_csv(etrade("IRA -0001", symbols=symbols),
                                               self.user, "b.csv"))

    def test_nysaves_failed_reimport_keeps_the_earlier_upload(self):
        funds = (NYSAVES_FUND, NYSAVES_FUND_2)
        with at(2025, 12, 30, 9, 0):
            earlier = nysaves(self.user, "N-1", "a", funds=funds)
        with at(2025, 12, 30, 10, 0):
            self.assert_failed_reimport_keeps(
                earlier, lambda: nysaves(self.user, "N-1", "b", funds=funds))


class ReplacedCountShownTests(TestCase):
    """The import result says how many earlier uploads it replaced."""

    def setUp(self):
        self.user = User.objects.create(username="rc", email="rc@example.com")

    def test_accounts_page_upload_reports_replacement(self):
        self.client.force_login(self.user)

        def post():
            return self.client.post(reverse("accounts"), {
                "upload_type": "fidelity",
                "file": fidelity([("A1", "VTI")])}).content.decode()
        self.assertNotIn("Replaced", post())
        self.assertIn("Replaced 1 earlier upload of the same data.", post())

    def test_bookmarklet_reports_replacement(self):
        with at(2025, 12, 30, 8, 0):
            _row, token = import_tokens.issue(self.user, created_by=self.user, scope=ImportToken.SCOPE_NYSAVES_IMPORT)

        def post():
            return self.client.post(
                reverse("nysaves_import_submit"), content_type="text/plain",
                data=json.dumps({
                    "token": token, "account_number": "N-1", "account_name": "Kid",
                    "positions": [{"portfolio_name": NYSAVES_FUND, "units": "3",
                                   "unit_price": "1"}]})).json()
        with at(2025, 12, 30, 9, 0):
            first = post()
        self.assertEqual((first["replaced"], first["replaced_note"]), (0, ""))
        with at(2025, 12, 30, 10, 0):
            second = post()
        self.assertEqual(second["replaced"], 1)
        self.assertEqual(second["replaced_note"],
                         "Replaced 1 earlier upload of the same data.")
