"""Re-upload replacement (#120, ADR-0012).

An upload replaces an earlier one only when it is the same snapshot of the
same accounts: same user, same source, same data date, and no account dropped.
The filename never decides. Synthetic data only.
"""
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from .account_services import (
    import_etrade_csv, import_fidelity_csv, ingest_nysaves_rows,
)
from .models import AccountPosition, AccountUpload, User

NYSAVES_FUND = "Growth Stock Index Portfolio"


def fidelity(rows, date_line='"Date downloaded Nov-08-2025 7:54 p.m ET"'):
    """rows: (account_number, symbol)."""
    lines = ["Account Number,Account Name,Symbol,Description,Quantity,Last Price,"
             "Current Value"]
    lines += [f"{a},Acct {a},{s},{s} FUND,10,$1.00,$10.00" for a, s in rows]
    lines += ["", '"Synthetic footer text."', ""]
    if date_line:
        lines.append(date_line)
    return SimpleUploadedFile("f.csv", "\n".join(lines).encode())


def etrade(account, generated="Generated at Nov 12 2025 05:44 PM ET", symbol="VTI"):
    text = "\n".join([
        "Account Summary",
        "Account,Net Account Value",
        f'"{account}",1000.00',
        "", "", "", "", "", "",
        "View Summary - All Positions",
        "Symbol,Last Price $,Change $,Change %,Quantity,Price Paid $,Day's Gain $,"
        "Total Gain $,Total Gain %,Value $",
        f"{symbol},100.00,1.00,1.00,5,90.00,5.00,50.00,11.1,500.00",
        "TOTAL,,,,,,,,,500.00",
        "",
        f'"{generated}"',
    ])
    return SimpleUploadedFile("e.csv", text.encode())


def nysaves(user, account, filename, units="10"):
    return ingest_nysaves_rows([{
        "Account Number": account, "Account Name": "Kid",
        "Portfolio Name": NYSAVES_FUND, "Units": units,
        "Unit Price": "1", "Current Value": units,
    }], user, filename)["upload"]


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
        nysaves(self.user, "N-1", "one")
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
