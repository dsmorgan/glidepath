"""CSV uploads and accounts another institution holds (#198). Synthetic data only.

A file with an account number the user already holds under another
institution is not imported until the upload confirms that account's move.
Once an account's current snapshot is a source's own, that source updates it
without asking.
"""
import json
import re

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import import_sources, import_tokens
from .models import Account, AccountUpload, ImportToken, User
from .test_multi_upload import ETRADE, f
from .test_reupload import NYSAVES_FUND
from .upload_batch import move_key

NUMBER = "ZQ98761234"   # only "1234" may ever be shown
OTHER = "ZQ00004321"
ROTH = "Roth -1111"     # the E-Trade fixture's account


def fidelity(*numbers, day="08"):
    rows = "".join(f"{n},Acct,VTI,VTI FUND,10,$1.00,$10.00\n" for n in (numbers or [NUMBER]))
    return ("Account Number,Account Name,Symbol,Description,Quantity,Last Price,"
            f"Current Value\n{rows}\n"
            f'"Date downloaded Nov-{day}-2025 7:54 p.m ET"\n')


def nysaves(number=NUMBER, name="Kid A"):
    return ("Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            f"{number},{name},{NYSAVES_FUND},10,1,10\n")


class MoveTestBase(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="mv", email="mv@example.com")
        self.client.force_login(self.user)

    def key(self, source, number=NUMBER, user=None):
        return move_key(user or self.user, source, number)

    def post(self, *files, confirm=()):
        return self.client.post(reverse("accounts"),
                                {"files": list(files), "confirm_move": list(confirm)})

    def report(self):
        html = self.client.get(reverse("accounts")).content.decode()
        start = html.index('id="upload-report"')
        return html[start:html.index("Upload Account Positions", start)]

    def filenames(self):
        return sorted(AccountUpload.objects.filter(user=self.user).values_list("filename", flat=True))

    def types(self):
        return sorted(AccountUpload.objects.filter(user=self.user)
                      .values_list("upload_type", flat=True))

    def institution(self, number=NUMBER):
        return Account.objects.get(user=self.user, account_number=number).institution

    def bookmarklet(self, source, *numbers):
        scope = {"fidelity": ImportToken.SCOPE_FIDELITY_IMPORT,
                 "nysaves": ImportToken.SCOPE_NYSAVES_IMPORT}[source]
        _row, token = import_tokens.issue(self.user, self.user, scope=scope)
        position = ({"symbol": "VTI", "current_value": "5"} if source == "fidelity" else
                    {"portfolio_name": NYSAVES_FUND, "units": "1", "unit_price": "1"})
        body = {"token": token,
                "accounts": [{"account_number": n, "positions": [position]} for n in numbers]}
        return self.client.post(reverse("bookmarklet_import_submit", kwargs={"source": source}),
                                data=json.dumps(body), content_type="application/json")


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
        self.assertIn(f'value="{self.key("fidelity")}"', report)
        self.assertIn('id="confirm-move-form"', report)
        self.assertNotIn("ZQ9876", report)  # masked to the last 4
        self.assertNotIn("Kid A", report)   # names only tell apart shared endings
        self.assertNotIn("checked", report)  # never pre-confirmed

    def test_refused_in_both_directions(self):
        self.post(f("a.csv", fidelity()))
        self.post(f("n.csv", nysaves()))
        self.assertEqual(self.types(), ["fidelity"])
        self.assertEqual(self.institution(), "fidelity")

    def test_wrong_or_other_source_confirmation_does_not_count(self):
        other_user = User.objects.create(username="o2", email="o2@example.com")
        self.post(f("n.csv", nysaves()))
        self.post(f("a.csv", fidelity()), confirm=[
            "fidelity:1234", self.key("etrade"), self.key("fidelity", OTHER),
            self.key("fidelity", user=other_user), "x" * 500])
        self.assertEqual(self.types(), ["nysaves"])

    def test_every_conflicting_account_in_a_file_needs_confirming(self):
        other = "ZQ55555678"
        self.post(f("n1.csv", nysaves()), f("n2.csv", nysaves(other)))
        self.post(f("a.csv", fidelity(NUMBER, other)), confirm=[self.key("fidelity")])
        self.assertNotIn("fidelity", self.types())
        report = self.report()
        self.assertIn("ending 1234 from NYSaves", report)
        self.assertIn("ending 5678 from NYSaves", report)
        self.assertIn(f'value="{self.key("fidelity", other)}"', report)

    def test_accounts_sharing_an_ending_get_one_checkbox_each(self):
        twin = "ZQ22221234"
        self.post(f("n1.csv", nysaves(name="Kid A")), f("n2.csv", nysaves(twin, name="Kid B")))
        self.post(f("a.csv", fidelity(NUMBER, twin)))
        report = self.report()
        first, second = self.key("fidelity"), self.key("fidelity", twin)
        self.assertNotEqual(first, second)
        self.assertIn(f'value="{first}"', report)
        self.assertIn(f'value="{second}"', report)
        self.assertIn("ending 1234 (Kid A)", report)
        self.assertIn("ending 1234 (Kid B)", report)
        self.assertNotIn("ZQ2222", report)
        # Ticking one leaves the other unconfirmed, so nothing is stored.
        self.post(f("a.csv", fidelity(NUMBER, twin)), confirm=[first])
        self.assertNotIn("fidelity", self.types())
        self.post(f("a.csv", fidelity(NUMBER, twin)), confirm=[first, second])
        self.assertIn("fidelity", self.types())

    def test_refused_file_keeps_upload_it_would_have_replaced(self):
        self.post(f("a.csv", fidelity(OTHER)))
        self.post(f("n.csv", nysaves()))
        # Same file date and a superset of a.csv's accounts: it would replace a.csv (#120).
        self.post(f("b.csv", fidelity(OTHER, NUMBER)))
        self.assertEqual(self.filenames(), ["a.csv", "n.csv"])

    def test_account_row_alone_counts(self):
        Account.objects.create(user=self.user, account_number=NUMBER, institution="etrade",
                               last_as_of=timezone.now())
        self.assertEqual(import_sources.institution_holders(self.user, "fidelity", [NUMBER]),
                         {NUMBER: ["etrade"]})
        self.post(f("a.csv", fidelity()))
        self.assertEqual(self.types(), [])
        self.assertIn("ending 1234 from E-Trade", self.report())

    def test_unconfirmed_newer_file_still_refused(self):
        """The importer's sync_accounts would make E-Trade current; the check
        must use the institutions from before the import."""
        self.post(f("a.csv", fidelity(ROTH)))
        self.post(f("e.csv", ETRADE))  # Nov 12, newer than Nov 8
        self.assertEqual(self.types(), ["fidelity"])
        self.assertEqual(self.institution(ROTH), "fidelity")
        self.assertIn("moved from Fidelity to E-Trade", self.report())


class ConfirmedImportTests(MoveTestBase):
    def test_confirmed_newer_file_moves_the_account(self):
        self.post(f("a.csv", fidelity()))
        with self.assertLogs("glidepath_app.upload_batch", "INFO") as logs:
            self.post(f("n.csv", nysaves()), confirm=[self.key("nysaves")])
        self.assertEqual(self.types(), ["fidelity", "nysaves"])
        # NYSaves holdings are as of the import, newer than the Fidelity file.
        self.assertEqual(self.institution(), "nysaves")
        upload = AccountUpload.objects.get(user=self.user, upload_type="nysaves")
        self.assertIn(f"user={self.user.pk} upload={upload.pk} accounts=1", "\n".join(logs.output))
        report = self.report()
        self.assertIn("Account(s) ending 1234 now come from NYSaves, so later NYSaves "
                      "uploads update them without asking.", report)
        self.assertNotIn('id="confirm-move-form"', report)

    def test_confirmed_older_file_keeps_newer_snapshot(self):
        self.post(f("n.csv", nysaves()))
        self.post(f("a.csv", fidelity()), confirm=[self.key("fidelity")])
        self.assertEqual(self.types(), ["fidelity", "nysaves"])
        self.assertEqual(self.institution(), "nysaves")  # ADR-0012: newest as-of wins
        self.assertIn("keep their newer NYSaves holdings, because this file is older, "
                      "so a later Fidelity upload of them asks again.", self.report())
        self.post(f("a2.csv", fidelity(day="09")))
        self.assertNotIn("a2.csv", self.filenames())

    def test_confirmation_does_not_persist(self):
        self.post(f("a.csv", fidelity()))
        self.post(f("n.csv", nysaves()), confirm=[self.key("nysaves")])
        other = "ZQ11112222"
        self.post(f("n2.csv", nysaves(other)))
        self.post(f("a2.csv", fidelity(other, day="09")))
        self.assertNotIn("a2.csv", self.filenames())

    def test_after_a_move_the_new_source_updates_without_asking(self):
        self.post(f("e.csv", ETRADE))                              # Nov 12, E-Trade
        self.post(f("a.csv", fidelity(ROTH, OTHER, day="20")), confirm=[self.key("fidelity", ROTH)])
        self.assertEqual(self.institution(ROTH), "fidelity")
        # A re-upload, a newer export and the bookmarklet, moved and other accounts alike.
        self.post(f("a.csv", fidelity(ROTH, OTHER, day="20")))
        self.assertNotIn("confirm-move-form", self.report())
        self.post(f("b.csv", fidelity(ROTH, OTHER, day="21")))
        self.assertIn("b.csv", self.filenames())
        resp = self.bookmarklet("fidelity", ROTH, OTHER)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(import_sources.institution_conflicts(self.user, "fidelity", [ROTH]), [])

    def test_after_a_move_the_old_source_is_still_refused(self):
        self.post(f("a.csv", fidelity()))
        self.post(f("n.csv", nysaves()), confirm=[self.key("nysaves")])
        self.assertEqual(self.institution(), "nysaves")
        # The new source's bookmarklet works; the old source's is refused.
        resp = self.bookmarklet("nysaves", NUMBER)
        self.assertEqual(resp.status_code, 200, resp.content)
        before = self.filenames()
        resp = self.bookmarklet("fidelity", NUMBER, OTHER)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("ending 1234 from another institution", resp.json()["error"])
        self.assertEqual(self.filenames(), before)
        # And the old source's CSV asks first.
        self.post(f("a3.csv", fidelity(day="10")))
        self.assertNotIn("a3.csv", self.filenames())
        self.assertIn("ending 1234 from NYSaves", self.report())


class BatchAndScopeTests(MoveTestBase):
    def test_mixed_batch_imports_clean_file(self):
        self.post(f("n.csv", nysaves()))
        self.post(f("bad.csv", fidelity()), f("good.csv", fidelity(OTHER)))
        self.assertEqual(self.filenames(), ["good.csv", "n.csv"])
        report = self.report()
        self.assertIn("good.csv", report)
        self.assertIn("Imported 1 positions.", report)
        self.assertIn("bad.csv", report)
        self.assertIn(f'value="{self.key("fidelity")}"', report)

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
        self.assertEqual(self.filenames(), ["b.csv", "n.csv"])
        self.post(f("a.csv", fidelity()), confirm=[self.key("fidelity")])
        self.assertIn("a.csv", self.filenames())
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
    def test_etrade_move_confirmed(self):
        self.post(f("a.csv", fidelity(ROTH)))
        self.post(f("e.csv", ETRADE), confirm=[self.key("etrade", ROTH)])
        self.assertEqual(self.types(), ["etrade", "fidelity"])
        self.assertEqual(self.institution(ROTH), "etrade")  # Nov 12 beats Nov 8
        self.assertIn("now come from E-Trade", self.report())
