"""Multi-file upload with source detection (#130). Synthetic data only."""
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from .models import (
    Account, AccountUpload, Portfolio, PortfolioAccount, PortfolioItem, User,
)
from .upload_batch import MAX_FILES, detect_upload_source
from .test_reupload import NYSAVES_FUND

FIDELITY = ("Account Number,Account Name,Symbol,Description,Quantity,Last Price,"
            "Current Value\nF1,Acct F1,VTI,VTI FUND,10,$1.00,$10.00\n\n"
            '"Date downloaded Nov-08-2025 7:54 p.m ET"\n')
ETRADE = "\n".join([
    "Account Summary", "Account,Net Account Value", '"Roth -1111",1000.00',
    "", "", "", "", "", "", "View Summary - All Positions",
    "Symbol,Last Price $,Change $,Change %,Quantity,Price Paid $,Day's Gain $,"
    "Total Gain $,Total Gain %,Value $",
    "VTI,100.00,1.00,1.00,5,90.00,5.00,50.00,11.1,500.00",
    "TOTAL,,,,,,,,,500.00", "", '"Generated at Nov 12 2025 05:44 PM ET"'])
NYSAVES = ("Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
           f"N1,Kid A,{NYSAVES_FUND},10,1,10\n")


def f(name, text):
    return SimpleUploadedFile(name, text.encode(), content_type="text/csv")


class UploadTestBase(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="mu", email="mu@example.com")
        self.client.force_login(self.user)

    def post(self, *files, follow=False):
        return self.client.post(reverse("accounts"), {"files": list(files)}, follow=follow)


class DetectionTests(UploadTestBase):
    def test_detects_from_content(self):
        self.assertEqual(detect_upload_source(FIDELITY), "fidelity")
        self.assertEqual(detect_upload_source(ETRADE), "etrade")
        self.assertEqual(detect_upload_source("﻿" + NYSAVES), "nysaves")
        self.assertIsNone(detect_upload_source("Name,Amount\nx,1\n"))
        self.assertIsNone(detect_upload_source(""))

    def test_misleading_filenames_do_not_matter(self):
        self.post(f("etrade.csv", FIDELITY), f("nysaves.csv", ETRADE),
                  f("fidelity.csv", NYSAVES))
        types = dict(AccountUpload.objects.values_list("filename", "upload_type"))
        self.assertEqual(types, {"etrade.csv": "fidelity", "nysaves.csv": "etrade",
                                 "fidelity.csv": "nysaves"})

    def test_mixed_batch_with_bad_file(self):
        resp = self.post(f("a.csv", FIDELITY), f("bad.csv", "Name,Amount\nx,1\n"),
                         f("c.csv", NYSAVES), follow=True)
        self.assertEqual(AccountUpload.objects.filter(user=self.user).count(), 2)
        self.assertContains(resp, "Imported 1 positions.")
        self.assertContains(resp, "Could not tell which source")
        self.assertContains(resp, "bad.csv")
        self.assertContains(resp, "(NYSaves)")

    def test_ambiguous_file_stores_nothing(self):
        both = ("Account Number,Symbol,Portfolio Name,Units\nX1,VTI,p,1\n")
        self.post(f("both.csv", both))
        self.assertFalse(AccountUpload.objects.exists())

    def test_importer_error_reported_per_file(self):
        header_only = ("Account Number,Account Name,Symbol,Description,Quantity,"
                       "Last Price,Current Value\n")
        resp = self.post(f("e.csv", header_only), f("a.csv", FIDELITY), follow=True)
        self.assertContains(resp, "e.csv")
        self.assertEqual(AccountUpload.objects.count(), 1)


class LimitAndRedirectTests(UploadTestBase):
    def test_too_many_files_refused(self):
        resp = self.post(*[f(f"{i}.csv", FIDELITY) for i in range(MAX_FILES + 1)],
                         follow=True)
        self.assertContains(resp, f"at most {MAX_FILES} files")
        self.assertFalse(AccountUpload.objects.exists())

    def test_max_files_accepted(self):
        self.post(*[f(f"{i}.csv", FIDELITY) for i in range(MAX_FILES)])
        self.assertEqual(AccountUpload.objects.count(), 1)  # identical re-exports replace

    def test_no_file(self):
        resp = self.client.post(reverse("accounts"), {}, follow=True)
        self.assertContains(resp, "Choose at least one")

    def test_post_redirects_and_results_show_once(self):
        resp = self.post(f("a.csv", FIDELITY))
        self.assertRedirects(resp, reverse("accounts"), fetch_redirect_response=False)
        first = self.client.get(reverse("accounts"))
        self.assertContains(first, "upload-report")
        self.assertContains(first, "Imported 1 positions.")
        self.assertNotContains(self.client.get(reverse("accounts")), "upload-report")

    def test_no_inline_handlers(self):
        self.post(f("a.csv", FIDELITY))
        html = self.client.get(reverse("accounts")).content.decode().lower()
        import re
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html))


class AffectedPortfoliosTests(UploadTestBase):
    def portfolio(self, name, user=None):
        return Portfolio.objects.create(user=user or self.user, name=name,
                                        year_born=1990, retirement_age=65)

    def test_whole_account_and_symbol_level_members_counted(self):
        self.post(f("a.csv", FIDELITY))  # creates account F1
        whole = self.portfolio("Whole")
        PortfolioAccount.objects.create(
            portfolio=whole, account=Account.objects.get(user=self.user, account_number="F1"))
        sym = self.portfolio("Symbols")
        PortfolioItem.objects.create(portfolio=sym, account_number="F1", symbol="VTI")
        self.portfolio("Unrelated")
        self.post(f("b.csv", FIDELITY.replace("Nov-08", "Nov-09")))
        html = self.client.get(reverse("accounts")).content.decode()
        self.assertIn("Review drift for 2 affected portfolios", html)
        self.assertIn(f"?portfolio={whole.id}", html)
        self.assertIn(f"?portfolio={sym.id}", html)
        self.assertNotIn("Unrelated", html)

    def test_failed_file_does_not_affect_portfolios(self):
        self.post(f("a.csv", FIDELITY))
        sym = self.portfolio("Symbols")
        PortfolioItem.objects.create(portfolio=sym, account_number="F1", symbol="VTI")
        self.post(f("bad.csv", "x,y\n1,2\n"))
        self.assertNotContains(self.client.get(reverse("accounts")), "affected portfolio")

    def test_other_users_portfolios_not_listed(self):
        other = User.objects.create(username="ot", email="ot@example.com")
        theirs = self.portfolio("Theirs", user=other)
        PortfolioItem.objects.create(portfolio=theirs, account_number="F1", symbol="VTI")
        self.post(f("a.csv", FIDELITY))
        html = self.client.get(reverse("accounts")).content.decode()
        self.assertNotIn("Theirs", html)
        self.assertNotIn("affected portfolio", html)
