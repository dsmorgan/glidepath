"""CSV uploads and accounts another institution holds (#198). Synthetic data only.

A file with an account number the user already holds under another
institution is not imported until the upload confirms that account's move.
"""
import re

from django.test import TestCase
from django.urls import reverse

from . import import_sources
from .models import Account, AccountUpload, User
from .test_multi_upload import f
from .test_reupload import NYSAVES_FUND

NUMBER = "ZQ98761234"   # only "1234" may ever be shown


def fidelity(number=NUMBER, day="08"):
    return ("Account Number,Account Name,Symbol,Description,Quantity,Last Price,"
            f"Current Value\n{number},Acct,VTI,VTI FUND,10,$1.00,$10.00\n\n"
            f'"Date downloaded Nov-{day}-2025 7:54 p.m ET"\n')


def nysaves(number=NUMBER):
    return ("Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            f"{number},Kid A,{NYSAVES_FUND},10,1,10\n")


class MoveTestBase(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="mv", email="mv@example.com")
        self.client.force_login(self.user)

    def post(self, *files, confirm=()):
        return self.client.post(reverse("accounts"),
                                {"files": list(files), "confirm_move": list(confirm)})

    def report(self):
        html = self.client.get(reverse("accounts")).content.decode()
        start = html.index('id="upload-report"')
        return html[start:html.index("Upload Account Positions", start)]

    def types(self):
        return sorted(AccountUpload.objects.filter(user=self.user)
                      .values_list("upload_type", flat=True))

    def institution(self, number=NUMBER):
        return Account.objects.get(user=self.user, account_number=number).institution


class RefusedWithoutConfirmationTests(MoveTestBase):
    def test_conflicting_file_stores_nothing(self):
        self.post(f("n.csv", nysaves()))
        with self.assertLogs("glidepath_app.upload_batch", "WARNING") as logs:
            self.post(f("secret-name.csv", fidelity()))
        self.assertEqual(self.types(), ["nysaves"])
        self.assertEqual(self.institution(), "nysaves")
        text = "\n".join(logs.output)
        self.assertIn(f"user={self.user.pk} source=fidelity other_institution_accounts=1", text)
        self.assertNotIn("secret-name", text)
        self.assertNotIn("1234", text)

    def test_warning_names_file_masked_number_and_institutions(self):
        self.post(f("n.csv", nysaves()))
        self.post(f("positions.csv", fidelity()))
        report = self.report()
        self.assertIn("positions.csv", report)
        self.assertIn("Nothing was stored", report)
        self.assertIn("ending 1234 from NYSaves", report)
        self.assertIn("moved from NYSaves to Fidelity", report)
        self.assertIn('value="fidelity:1234"', report)
        self.assertIn('id="confirm-move-form"', report)
        self.assertNotIn("ZQ9876", report)  # masked to the last 4
        self.assertNotIn("checked", report)  # never pre-confirmed

    def test_refused_in_both_directions(self):
        self.post(f("a.csv", fidelity()))
        self.post(f("n.csv", nysaves()))
        self.assertEqual(self.types(), ["fidelity"])
        self.assertEqual(self.institution(), "fidelity")

    def test_wrong_or_other_source_confirmation_does_not_count(self):
        self.post(f("n.csv", nysaves()))
        self.post(f("a.csv", fidelity()), confirm=["fidelity:9999", "etrade:1234", "x" * 500])
        self.assertEqual(self.types(), ["nysaves"])

    def test_every_conflicting_account_in_a_file_needs_confirming(self):
        other = "ZQ55555678"
        self.post(f("n1.csv", nysaves()), f("n2.csv", nysaves(other)))
        both = fidelity().replace(
            "VTI FUND,10,$1.00,$10.00\n",
            f"VTI FUND,10,$1.00,$10.00\n{other},Acct,VTI,VTI FUND,1,$1.00,$1.00\n")
        self.post(f("a.csv", both), confirm=["fidelity:1234"])
        self.assertNotIn("fidelity", self.types())
        report = self.report()
        self.assertIn("ending 1234 from NYSaves", report)
        self.assertIn("ending 5678 from NYSaves", report)
        self.assertIn('value="fidelity:5678"', report)


class ConfirmedImportTests(MoveTestBase):
    def test_confirmed_newer_file_moves_the_account(self):
        self.post(f("a.csv", fidelity()))
        with self.assertLogs("glidepath_app.upload_batch", "INFO") as logs:
            self.post(f("n.csv", nysaves()), confirm=["nysaves:1234"])
        self.assertEqual(self.types(), ["fidelity", "nysaves"])
        # NYSaves holdings are as of the import, newer than the Fidelity file.
        self.assertEqual(self.institution(), "nysaves")
        upload = AccountUpload.objects.get(user=self.user, upload_type="nysaves")
        self.assertIn(f"user={self.user.pk} upload={upload.pk} accounts=1", "\n".join(logs.output))
        report = self.report()
        self.assertIn("Account(s) ending 1234 now come from NYSaves.", report)
        self.assertIn("NYSaves bookmarklet refuses it", report)
        self.assertNotIn('id="confirm-move-form"', report)

    def test_confirmed_older_file_keeps_newer_snapshot(self):
        self.post(f("n.csv", nysaves()))
        self.post(f("a.csv", fidelity()), confirm=["fidelity:1234"])
        self.assertEqual(self.types(), ["fidelity", "nysaves"])
        self.assertEqual(self.institution(), "nysaves")  # ADR-0012: newest as-of wins
        self.assertIn("keep their newer NYSaves holdings", self.report())

    def test_confirmation_does_not_persist(self):
        self.post(f("a.csv", fidelity()))
        self.post(f("n.csv", nysaves()), confirm=["nysaves:1234"])
        self.client.get(reverse("accounts"))
        other = "ZQ11112222"
        self.post(f("n2.csv", nysaves(other)))
        self.post(f("a2.csv", fidelity(other, day="09")))
        self.assertEqual(AccountUpload.objects.filter(user=self.user, filename="a2.csv").count(), 0)
        # And the moved account itself asks again on its next upload.
        self.post(f("a3.csv", fidelity(day="10")))
        self.assertFalse(AccountUpload.objects.filter(user=self.user, filename="a3.csv").exists())

    def test_old_uploads_block_bookmarklet_until_deleted(self):
        self.post(f("a.csv", fidelity()))
        self.post(f("n.csv", nysaves()), confirm=["nysaves:1234"])
        self.assertEqual(import_sources.institution_conflicts(self.user, "nysaves", [NUMBER]), [NUMBER])
        old = AccountUpload.objects.get(user=self.user, upload_type="fidelity")
        self.client.post(reverse("delete_account_upload", args=[old.pk]))
        self.assertEqual(import_sources.institution_conflicts(self.user, "nysaves", [NUMBER]), [])
        self.assertEqual(self.institution(), "nysaves")


class BatchAndScopeTests(MoveTestBase):
    def test_mixed_batch_imports_clean_file(self):
        self.post(f("n.csv", nysaves()))
        self.post(f("bad.csv", fidelity()), f("good.csv", fidelity("ZQ00004321")))
        self.assertEqual(
            sorted(AccountUpload.objects.filter(user=self.user).values_list("filename", flat=True)),
            ["good.csv", "n.csv"])
        report = self.report()
        self.assertIn("good.csv", report)
        self.assertIn("Imported 1 positions.", report)
        self.assertIn("bad.csv", report)
        self.assertIn('value="fidelity:1234"', report)

    def test_same_institution_reupload_unaffected(self):
        self.post(f("a.csv", fidelity()))
        self.post(f("b.csv", fidelity(day="09")))
        self.assertEqual(self.types(), ["fidelity", "fidelity"])
        self.assertNotIn("confirm-move-form", self.report())

    def test_other_users_accounts_never_count(self):
        other = User.objects.create(username="ot", email="ot@example.com")
        self.client.force_login(other)
        self.post(f("n.csv", nysaves()))
        self.client.force_login(self.user)
        self.post(f("a.csv", fidelity()))
        self.assertEqual(self.types(), ["fidelity"])
        self.assertEqual(Account.objects.get(user=other).institution, "nysaves")

    def test_admin_acting_as_user_checks_that_users_accounts(self):
        admin = User.objects.create(username="ad", email="ad@example.com", role=User.ROLE_ADMIN)
        self.post(f("n.csv", nysaves()))           # the user's NYSaves account
        self.client.force_login(admin)
        self.post(f("own.csv", nysaves("ZQ77770000")))  # the admin's own account
        session = self.client.session
        session["selected_user_id"] = str(self.user.pk)
        session.save()
        self.post(f("a.csv", fidelity()))          # conflicts with the user's
        self.post(f("b.csv", fidelity("ZQ77770000")))  # the admin's own doesn't count
        self.assertEqual(
            sorted(AccountUpload.objects.filter(user=self.user).values_list("filename", flat=True)),
            ["b.csv", "n.csv"])
        self.post(f("a.csv", fidelity()), confirm=["fidelity:1234"])
        self.assertTrue(AccountUpload.objects.filter(user=self.user, filename="a.csv").exists())
        self.assertFalse(AccountUpload.objects.filter(user=admin, upload_type="fidelity").exists())


class EscapingTests(MoveTestBase):
    def test_filename_and_number_escaped(self):
        number = "ZQ<b>1"   # last 4: "<b>1"
        self.post(f("n.csv", nysaves(number)))
        self.post(f("<img src=x>.csv", fidelity(number)))
        report = self.report()
        self.assertNotIn("<b>1", report)
        self.assertIn("&lt;b&gt;1", report)
        self.assertNotIn("<img", report)
        self.assertIn("&lt;img src=x&gt;.csv", report)

    def test_confirmation_form_has_no_inline_handlers(self):
        self.post(f("n.csv", nysaves()))
        self.post(f("a.csv", fidelity()))
        html = self.client.get(reverse("accounts")).content.decode()
        self.assertIn('id="confirm-move-form"', html)
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html.lower()))


class ETradeTests(MoveTestBase):
    def test_etrade_file_checked_and_note_names_no_bookmarklet(self):
        from .test_multi_upload import ETRADE
        self.post(f("a.csv", fidelity("Roth -1111")))
        self.post(f("e.csv", ETRADE))
        self.assertEqual(self.types(), ["fidelity"])
        self.assertIn("moved from Fidelity to E-Trade", self.report())
        self.post(f("e.csv", ETRADE), confirm=["etrade:1111"])
        self.assertEqual(self.types(), ["etrade", "fidelity"])
        self.assertEqual(self.institution("Roth -1111"), "etrade")  # Nov 12 beats Nov 8
        report = self.report()
        self.assertIn("now come from E-Trade", report)
        self.assertIn("Later E-Trade uploads will ask again for this account until you delete "
                      "the Fidelity uploads that hold it.", report)
        self.assertNotIn("bookmarklet", report)
