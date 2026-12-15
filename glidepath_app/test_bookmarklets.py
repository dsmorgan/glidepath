"""Generic bookmarklet import endpoint and the Fidelity bookmarklet (#128).

Every account number, name and amount here is a made-up placeholder.
"""
import io
import json
import unittest
from datetime import timedelta
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import bookmarklet_testing, bookmarklets, import_tokens
from .account_services import import_etrade_csv, import_fidelity_csv, sync_accounts
from .bookmarklet_testing import code_string, page_code
from .import_sources import FIDELITY_FIELDS, NO_ACCOUNT_NUMBER
from .models import Account, AccountPosition, AccountUpload, ImportToken, User
from .test_auth import BASE_URL, PASSWORD, local_user
from .views import import_token_rejected

NYSAVES = ImportToken.SCOPE_NYSAVES_IMPORT
FIDELITY = ImportToken.SCOPE_FIDELITY_IMPORT

FIDELITY_ACCOUNTS = [
    {"account_number": "X00000001", "account_name": "Individual", "positions": [
        {"symbol": "FXAIX", "description": "SAMPLE 500 INDEX", "quantity": "10.5",
         "last_price": "200.00", "current_value": "2100.00", "cost_basis_total": "1800.00"},
        {"symbol": "SPAXX**", "description": "SAMPLE MONEY MARKET", "current_value": "50.25"},
    ]},
    {"account_number": "X00000002", "account_name": "Roth IRA", "positions": [
        {"symbol": "VTI", "description": "SAMPLE TOTAL MARKET", "quantity": 3,
         "last_price": 250, "current_value": 750},
    ]},
]


def post(client, source, body):
    return client.post(reverse("bookmarklet_import_submit", kwargs={"source": source}),
                       content_type="text/plain", data=json.dumps(body))


class BuildTests(TestCase):
    def test_committed_urls_match_their_sources(self):
        names = bookmarklets.names()
        self.assertEqual(names, ["fidelity-send", "nysaves-copy-csv", "nysaves-send"])
        for name in names:
            with self.subTest(name=name):
                source = bookmarklets.source_path(name).read_text(encoding="utf-8")
                built = bookmarklets.built_path(name).read_text(encoding="utf-8")
                self.assertEqual(built, bookmarklets.build(source) + "\n",
                                 "Run: python manage.py build_bookmarklets")
        built_names = sorted(p.stem for p in bookmarklets.BUILT_DIR.glob("*.txt"))
        self.assertEqual(built_names, names)

    def test_check_command(self):
        call_command("build_bookmarklets", "--check", stdout=io.StringIO())
        with mock.patch.object(bookmarklets, "build", return_value="javascript:changed"), \
                self.assertRaisesMessage(CommandError, "Out of date"):
            call_command("build_bookmarklets", "--check", stdout=io.StringIO())

    def test_build_is_reproducible_and_encodes_percent_and_newlines(self):
        source = '// comment\n(function () {\n  var a = "100%";  // trailing\n\n  b();\n})();\n'
        url = bookmarklets.build(source)
        self.assertEqual(url, bookmarklets.build(source))
        self.assertEqual(url, 'javascript:(function () {%0Avar a = "100%25";  // trailing'
                              '%0Ab();%0A})();')

    def test_build_refuses_unsafe_sources(self):
        for source in ("(function () { var a = `x`; })();",
                       '(function () { var a = "x\\\n y"; })();',
                       "alert(1);",
                       "(function () { var T = __GLIDEPATH_TOKEN__; })();"):
            with self.subTest(source=source), self.assertRaises(bookmarklets.BookmarkletSourceError):
                bookmarklets.build(source)

    def test_render_escapes_values_for_a_javascript_string(self):
        odd = 'https://x.example/a%20b"</textarea><script>-\\'
        code = bookmarklets.render("fidelity-send", token="gpi_abc-123", submit_url=odd)
        self.assertEqual(code_string(code, "T"), "gpi_abc-123")
        self.assertEqual(code_string(code, "U"), odd)
        self.assertNotIn("</textarea", code)
        self.assertNotIn("%20", code)  # the URL's own % is encoded, so it survives decoding
        with self.assertRaises(ValueError):
            bookmarklets.render("fidelity-send", submit_url="https://x.example/")
        self.assertTrue(bookmarklets.render("nysaves-copy-csv").startswith("javascript:(function"))


class EndpointTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="bm", email="bm@example.com")
        _row, self.fidelity_token = import_tokens.issue(self.user, self.user, scope=FIDELITY)
        _row, self.nysaves_token = import_tokens.issue(self.user, self.user, scope=NYSAVES)

    def fidelity(self, accounts=FIDELITY_ACCOUNTS, **extra):
        return post(self.client, "fidelity", {"token": self.fidelity_token, "accounts": accounts, **extra})

    def test_fidelity_import_stores_every_account(self):
        resp = self.fidelity()
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual((body["ok"], body["accounts"], body["matched"], body["replaced"]),
                         (True, 2, 3, 0))
        self.assertEqual(resp["Access-Control-Allow-Origin"], "*")
        upload = AccountUpload.objects.get(id=body["upload_id"])
        self.assertEqual((upload.user, upload.upload_type, upload.as_of_source, upload.entry_count),
                         (self.user, "fidelity", "upload", 3))
        self.assertEqual(upload.file_datetime, "Bookmarklet import")
        self.assertNotIn("X0000000", upload.filename)
        self.assertEqual(set(Account.objects.filter(user=self.user).values_list("account_number", "institution")),
                         {("X00000001", "fidelity"), ("X00000002", "fidelity")})
        vti = AccountPosition.objects.get(upload=upload, symbol="VTI")
        self.assertEqual((vti.quantity, vti.current_value, vti.account_name), ("3", "750", "Roth IRA"))
        self.assertEqual(str(vti.current_value_decimal), "750.000000")

    def test_positions_match_a_csv_upload_of_the_same_data(self):
        """The bookmarklet path stores what import_fidelity_csv stores from
        the positions CSV with the same columns."""
        columns = ["Account Number", "Account Name", *FIDELITY_FIELDS.values()]
        lines = [",".join(f'"{c}"' for c in columns)]
        for account in FIDELITY_ACCOUNTS:
            for p in account["positions"]:
                values = [account["account_number"], account["account_name"],
                          *(str(p.get(field, "")) for field in FIDELITY_FIELDS)]
                lines.append(",".join(f'"{v}"' for v in values))
        lines += ["", '"Date downloaded Nov-08-2025 7:54 p.m ET"']
        csv_upload = import_fidelity_csv(
            SimpleUploadedFile("f.csv", "\n".join(lines).encode()), self.user, "f.csv")
        bm_upload = AccountUpload.objects.get(id=self.fidelity().json()["upload_id"])

        fields = ["account_number", "account_name", "symbol", "description", "quantity", "last_price",
                  "current_value", "cost_basis_total", "type", "quantity_decimal",
                  "last_price_decimal", "current_value_decimal"]

        def stored(upload):
            return sorted(AccountPosition.objects.filter(upload=upload).values_list(*fields))
        self.assertEqual(stored(bm_upload), stored(csv_upload))
        # A dated CSV upload is a different snapshot; the bookmarklet doesn't replace it.
        self.assertTrue(AccountUpload.objects.filter(id=csv_upload.id).exists())

    def test_tokens_work_only_for_their_source(self):
        resp = post(self.client, "fidelity", {"token": self.nysaves_token, "accounts": FIDELITY_ACCOUNTS})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json()["error"], import_token_rejected("Fidelity"))
        resp = post(self.client, "nysaves", {"token": self.fidelity_token, "account_number": "N-1",
                                             "positions": [{"portfolio_name": "Income Portfolio",
                                                            "units": "1", "unit_price": "1"}]})
        self.assertEqual(resp.status_code, 401)
        self.assertFalse(AccountUpload.objects.exists())

    def test_old_nysaves_url_and_shape_still_work(self):
        self.assertEqual(reverse("nysaves_import_submit"), "/import/nysaves/submit/")
        self.assertEqual(reverse("bookmarklet_import_submit", kwargs={"source": "nysaves"}),
                         "/import/nysaves/submit/")
        positions = [{"portfolio_name": "Income Portfolio", "units": "1", "unit_price": "1"}]
        legacy = self.client.post("/import/nysaves/submit/", content_type="text/plain", data=json.dumps(
            {"token": self.nysaves_token, "account_number": "N-1", "account_name": "Kid A",
             "positions": positions})).json()
        self.assertTrue(legacy["ok"], legacy)
        self.assertEqual((legacy["accounts"], legacy["matched"]), (1, 1))
        generic = post(self.client, "nysaves", {"token": self.nysaves_token, "accounts": [
            {"account_number": "N-1", "positions": positions},
            {"account_number": "N-2", "positions": positions}]}).json()
        self.assertTrue(generic["ok"], generic)
        self.assertEqual((generic["accounts"], generic["matched"]), (2, 2))

    def test_unknown_source_options_and_get(self):
        resp = post(self.client, "etrade", {"token": self.fidelity_token})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json(), {"ok": False, "error": "Unknown import source."})
        self.assertEqual(resp["Access-Control-Allow-Origin"], "*")
        url = reverse("bookmarklet_import_submit", kwargs={"source": "fidelity"})
        resp = self.client.options(url)
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(resp["Access-Control-Allow-Methods"], "POST, OPTIONS")
        self.assertEqual(self.client.get(url).status_code, 405)

    def test_payloads_that_are_refused_store_nothing(self):
        one = FIDELITY_ACCOUNTS[0]
        cases = [
            ({"accounts": []}, "No accounts provided."),
            ({"accounts": "x"}, "No accounts provided."),
            ({"accounts": ["x"]}, "Each account must be an object."),
            ({"accounts": [one, {**one, "account_number": "  "}]}, NO_ACCOUNT_NUMBER),
            ({"accounts": [{**one, "account_number": 12345678}]}, NO_ACCOUNT_NUMBER),
            ({"accounts": [one, dict(one)]}, "An account number appears more than once."),
            ({"accounts": [{**one, "account_number": "X" * 51}]}, "An account number is too long."),
            ({"accounts": [{**one, "positions": []}]}, "No positions provided."),
            ({"accounts": [{**one, "positions": ["x"]}]}, "Each position must be an object."),
            # The single-account body is only for NYSaves' pre-#128 bookmarklets.
            ({"account_number": "X00000001", "positions": one["positions"]}, "No accounts provided."),
            ({"accounts": [{"account_number": f"X{i:08}", "positions": [{"symbol": "A"}]}
                           for i in range(51)]}, "Too many accounts: send at most 50 at a time."),
            ({"accounts": [{"account_number": f"X{i:08}", "positions": [{"symbol": "A"}] * 250}
                           for i in range(4)] + [{"account_number": "X99999999",
                                                  "positions": [{"symbol": "A"}]}]},
             "Too many positions: send at most 1000 at a time."),
        ]
        for body, error in cases:
            with self.subTest(body=body):
                resp = post(self.client, "fidelity", {"token": self.fidelity_token, **body})
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json(), {"ok": False, "error": error})
                self.assertFalse(AccountUpload.objects.exists())

    def test_malformed_bodies(self):
        url = reverse("bookmarklet_import_submit", kwargs={"source": "fidelity"})
        for data in ("{", "[1]", "[" * 5000 + "]" * 5000, b"\xff"):
            with self.subTest(data=str(data)[:10]):
                resp = self.client.post(url, content_type="text/plain", data=data)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json()["error"], "Invalid JSON body.")

    def test_size_cap(self):
        resp = self.fidelity(padding="x" * (64 * 1024))
        self.assertEqual(resp.status_code, 413)
        self.assertFalse(AccountUpload.objects.exists())
        url = reverse("bookmarklet_import_submit", kwargs={"source": "fidelity"})
        # Over Django's own 2.5 MB limit: still a 413 with CORS, not a bare 400.
        resp = self.client.post(url, content_type="text/plain", data="x" * (3 * 1024 * 1024))
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(resp["Access-Control-Allow-Origin"], "*")
        # The declared length is checked before the body is read.
        resp = self.client.post(url, content_type="text/plain", data="{}", CONTENT_LENGTH=str(10 ** 7))
        self.assertEqual(resp.status_code, 413)

    def test_at_the_caps(self):
        accounts = [{"account_number": f"X{i:08}", "positions": [{"symbol": "A", "quantity": "1"}] * 20}
                    for i in range(50)]
        body = self.fidelity(accounts).json()
        self.assertTrue(body["ok"], body)
        self.assertEqual((body["accounts"], body["matched"]), (50, 1000))

    def test_format_and_control_characters_are_removed_from_numbers(self):
        accounts = [{**FIDELITY_ACCOUNTS[1], "account_number": "\u202eX0000\u200b0002\t"}]
        body = self.fidelity(accounts).json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(AccountPosition.objects.get().account_number, "X00000002")

    def test_preview_stores_nothing(self):
        with self.assertLogs("glidepath_app.views", "INFO") as logs:
            body = self.fidelity(preview=True).json()
        self.assertEqual(len(logs.output), 1)
        self.assertIn(f"Bookmarklet preview (fidelity): user {self.user.pk}, 2 account(s), 3 position(s), 0 omitted",
                      logs.output[0])
        for private in ("X0000", "FXAIX", "Individual"):
            self.assertNotIn(private, logs.output[0])
        self.assertEqual(body, {"ok": True, "preview": True, "accounts": 2, "positions": 3,
                                "omitted": [], "omitted_note": ""})
        self.assertFalse(AccountUpload.objects.exists())
        self.assertFalse(Account.objects.exists())

    def test_rows_without_a_symbol(self):
        accounts = [{**FIDELITY_ACCOUNTS[1], "positions": [
            *FIDELITY_ACCOUNTS[1]["positions"], {"symbol": " ", "current_value": "1"}]}]
        body = self.fidelity(accounts).json()
        self.assertEqual(body["matched"], 1)
        self.assertEqual(body["warnings"], ["1 position(s) had no symbol and were skipped."])
        resp = self.fidelity([{**FIDELITY_ACCOUNTS[1], "positions": [{"symbol": ""}]}])
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(AccountUpload.objects.count(), 1)

    def test_unvalued_positions_are_warned_about(self):
        accounts = [{"account_number": "X00000001", "positions": [
            {"symbol": "FXAIX", "quantity": "1", "current_value": "--"}]}]
        body = self.fidelity(accounts).json()
        self.assertIn("1 position(s) have a blank or unreadable value", body["warnings"][0])

    def test_a_same_day_import_replaces_the_earlier_one(self):
        first = self.fidelity().json()
        second = self.fidelity().json()
        self.assertEqual(second["replaced"], 1)
        self.assertEqual(second["replaced_note"], "Replaced 1 earlier upload of the same data.")
        self.assertFalse(AccountUpload.objects.filter(id=first["upload_id"]).exists())
        # One account alone doesn't replace an import that also held another.
        third = self.fidelity(FIDELITY_ACCOUNTS[:1]).json()
        self.assertEqual(third["replaced"], 0)

    def test_disabled_user_and_expired_token_are_refused(self):
        ImportToken.objects.filter(scope=FIDELITY).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.fidelity().status_code, 401)
        _row, self.fidelity_token = import_tokens.issue(self.user, self.user, scope=FIDELITY)
        self.user.disabled = True
        self.user.save(update_fields=["disabled"])
        self.assertEqual(self.fidelity().status_code, 401)
        self.assertFalse(AccountUpload.objects.exists())

    def test_logs_carry_ids_only(self):
        with self.assertLogs("glidepath_app", "INFO") as logs:
            body = self.fidelity().json()
        output = "\n".join(logs.output)
        self.assertIn(f"Bookmarklet import (fidelity): user {self.user.pk}, upload {body['upload_id']}", output)
        for private in ("X0000000", "Individual", "Roth", "bm@example.com", self.fidelity_token[4:10]):
            self.assertNotIn(private, output)


class TokenScopeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="bm", email="bm@example.com")

    def test_one_token_per_source(self):
        _row, nysaves = import_tokens.issue(self.user, self.user, scope=NYSAVES)
        _row, fidelity = import_tokens.issue(self.user, self.user, scope=FIDELITY)
        _row, fidelity2 = import_tokens.issue(self.user, self.user, scope=FIDELITY)
        self.assertEqual(import_tokens.authenticate(nysaves, NYSAVES), self.user)
        self.assertIsNone(import_tokens.authenticate(fidelity, FIDELITY))
        self.assertEqual(import_tokens.authenticate(fidelity2, FIDELITY), self.user)
        self.assertIsNone(import_tokens.authenticate(fidelity2, NYSAVES))
        self.assertEqual(ImportToken.objects.filter(user=self.user).count(), 2)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ImportToken.objects.create(user=self.user, scope=FIDELITY, token_hash="0" * 64,
                                       hint="x", expires_at=timezone.now())

    def test_scope_is_required(self):
        for call in (lambda: import_tokens.issue(self.user, self.user),
                     lambda: import_tokens.revoke(self.user, self.user),
                     lambda: import_tokens.current(self.user)):
            with self.assertRaises(TypeError):
                call()

    def test_revoke_is_per_source_and_a_password_change_ends_all(self):
        _row, nysaves = import_tokens.issue(self.user, self.user, scope=NYSAVES)
        _row, fidelity = import_tokens.issue(self.user, self.user, scope=FIDELITY)
        import_tokens.revoke(self.user, self.user, scope=FIDELITY)
        self.assertEqual(import_tokens.authenticate(nysaves, NYSAVES), self.user)
        self.assertIsNone(import_tokens.authenticate(fidelity, FIDELITY))
        _row, fidelity = import_tokens.issue(self.user, self.user, scope=FIDELITY)
        self.user.set_password("another-placeholder-pass")
        self.user.save()
        self.assertIsNone(import_tokens.authenticate(nysaves, NYSAVES))
        self.assertIsNone(import_tokens.authenticate(fidelity, FIDELITY))


def fidelity_csv(accounts, date_line='"Date downloaded Nov-08-2025 7:54 p.m ET"'):
    """A dated Fidelity positions CSV: accounts are (number, symbol) pairs."""
    lines = ["Account Number,Account Name,Symbol,Description,Quantity,Last Price,Current Value"]
    lines += [f"{a},Acct,{s},{s} FUND,10,$1.00,$10.00" for a, s in accounts]
    lines += ["", date_line]
    return SimpleUploadedFile("f.csv", "\n".join(lines).encode())


NYSAVES_POSITIONS = [{"portfolio_name": "Income Portfolio", "units": "1", "unit_price": "1"}]


class InstitutionTests(TestCase):
    """A token for one source can't touch another institution's accounts (M1)."""

    def setUp(self):
        self.user = User.objects.create(username="bm", email="bm@example.com")
        _row, self.fidelity_token = import_tokens.issue(self.user, self.user, scope=FIDELITY)
        _row, self.nysaves_token = import_tokens.issue(self.user, self.user, scope=NYSAVES)

    def snapshot(self):
        return (sorted(AccountUpload.objects.values_list("id", flat=True)),
                sorted(Account.objects.values_list("account_number", "institution")))

    def assertRefused(self, resp, ending, before):
        self.assertEqual(resp.status_code, 400)
        self.assertIn(f"account(s) ending {ending} from another institution", resp.json()["error"])
        self.assertEqual(resp["Access-Control-Allow-Origin"], "*")
        self.assertEqual(self.snapshot(), before)

    def test_fidelity_token_cant_take_a_nysaves_account(self):
        post(self.client, "nysaves", {"token": self.nysaves_token, "account_number": "N-0001",
                                      "positions": NYSAVES_POSITIONS})
        before = self.snapshot()
        for preview in (False, True):
            with self.subTest(preview=preview):
                resp = post(self.client, "fidelity", {
                    "token": self.fidelity_token, "preview": preview, "accounts": [
                        FIDELITY_ACCOUNTS[0],
                        {"account_number": "N-0001", "positions": [{"symbol": "VTI", "current_value": "1"}]}]})
                self.assertRefused(resp, "0001", before)
        self.assertEqual(Account.objects.get(account_number="N-0001").institution, "nysaves")

    def test_nysaves_token_cant_take_a_fidelity_account(self):
        import_fidelity_csv(fidelity_csv([("X00000001", "VTI")]), self.user, "f.csv")
        before = self.snapshot()
        resp = post(self.client, "nysaves", {"token": self.nysaves_token, "account_number": "X00000001",
                                             "positions": NYSAVES_POSITIONS})
        self.assertRefused(resp, "0001", before)

    def test_positions_of_another_upload_type_count_without_an_account_row(self):
        import_fidelity_csv(fidelity_csv([("X00000001", "VTI")]), self.user, "f.csv")
        Account.objects.all().delete()
        before = self.snapshot()
        resp = post(self.client, "nysaves", {"token": self.nysaves_token, "accounts": [
            {"account_number": "X00000001", "positions": NYSAVES_POSITIONS}]})
        self.assertRefused(resp, "0001", before)

    def test_an_account_whose_uploads_were_deleted_is_free(self):
        post(self.client, "nysaves", {"token": self.nysaves_token, "account_number": "N-0001",
                                      "positions": NYSAVES_POSITIONS})
        # What the Accounts page's delete does: the row stays with last_as_of cleared.
        AccountUpload.objects.get().delete()
        sync_accounts(self.user)
        self.assertIsNone(Account.objects.get(account_number="N-0001").last_as_of)
        resp = post(self.client, "fidelity", {"token": self.fidelity_token, "accounts": [
            {"account_number": "N-0001", "positions": [{"symbol": "VTI", "current_value": "1"}]}]})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(Account.objects.get(account_number="N-0001").institution, "fidelity")

    def test_another_users_accounts_dont_count(self):
        other = User.objects.create(username="other", email="other@example.com")
        import_fidelity_csv(fidelity_csv([("N-0001", "VTI")]), other, "f.csv")
        resp = post(self.client, "nysaves", {"token": self.nysaves_token, "account_number": "N-0001",
                                             "positions": NYSAVES_POSITIONS})
        self.assertEqual(resp.status_code, 200, resp.content)


class TokenOwnerTests(TestCase):
    """An import lands only in the token owner's data (L2)."""

    def test_two_users_with_the_same_account_number(self):
        a = User.objects.create(username="a", email="a@example.com")
        b = User.objects.create(username="b", email="b@example.com")
        a_upload = import_fidelity_csv(fidelity_csv([("X00000001", "VTI")]), a, "f.csv")
        a_before = (list(AccountUpload.objects.filter(user=a).values_list("id", "as_of")),
                    list(AccountPosition.objects.filter(upload__user=a).values()),
                    list(Account.objects.filter(user=a).values()))
        _row, b_token = import_tokens.issue(b, b, scope=FIDELITY)
        accounts = [{"account_number": "X00000001", "positions": [{"symbol": "FXAIX", "current_value": "5"}]}]
        first = post(self.client, "fidelity", {"token": b_token, "accounts": accounts}).json()
        second = post(self.client, "fidelity", {"token": b_token, "accounts": accounts}).json()
        self.assertEqual((first["replaced"], second["replaced"]), (0, 1))
        self.assertEqual((first["omitted"], second["omitted"]), ([], []))  # A's export isn't B's
        self.assertEqual(AccountUpload.objects.get(id=second["upload_id"]).user, b)
        self.assertEqual((list(AccountUpload.objects.filter(user=a).values_list("id", "as_of")),
                          list(AccountPosition.objects.filter(upload__user=a).values()),
                          list(Account.objects.filter(user=a).values())), a_before)
        self.assertTrue(AccountUpload.objects.filter(id=a_upload.id).exists())


class OmittedAccountsTests(TestCase):
    """A send that leaves out accounts of the latest dated export says so (L4)."""

    def setUp(self):
        self.user = User.objects.create(username="bm", email="bm@example.com")
        _row, self.token = import_tokens.issue(self.user, self.user, scope=FIDELITY)
        import_fidelity_csv(fidelity_csv([("X00000001", "VTI"), ("X00000002", "VTI")]),
                            self.user, "old.csv")
        import_fidelity_csv(fidelity_csv([("X00000001", "VTI"), ("X00000003", "VTI")],
                                         '"Date downloaded Dec-01-2025 9:00 a.m ET"'), self.user, "new.csv")

    def test_preview_and_import_name_the_left_out_accounts(self):
        accounts = [FIDELITY_ACCOUNTS[0]]
        note = ("Your latest Fidelity export (Dec 1, 2025) also has account(s) ending 0003; "
                "this import leaves them out, so they keep their earlier holdings.")
        preview = post(self.client, "fidelity", {"token": self.token, "accounts": accounts,
                                                 "preview": True}).json()
        self.assertEqual((preview["omitted"], preview["omitted_note"]), (["0003"], note))
        body = post(self.client, "fidelity", {"token": self.token, "accounts": accounts}).json()
        self.assertTrue(body["ok"], body)  # not blocked
        self.assertEqual((body["omitted"], body["omitted_note"]), (["0003"], note))
        self.assertNotIn("X00000003", json.dumps(body))

    def test_nothing_left_out(self):
        accounts = [FIDELITY_ACCOUNTS[0], {**FIDELITY_ACCOUNTS[1], "account_number": "X00000003"}]
        body = post(self.client, "fidelity", {"token": self.token, "accounts": accounts}).json()
        self.assertEqual((body["omitted"], body["omitted_note"]), ([], ""))


class CsvAccountNumberTests(TestCase):
    """CSV imports clean account numbers the same way."""

    def setUp(self):
        self.user = User.objects.create(username="csv", email="csv@example.com")

    def test_fidelity_csv(self):
        import_fidelity_csv(fidelity_csv([("\u202eX0000\u200b0001\ufeff", "VTI"),
                                          ("\u200b", "VTI")]), self.user, "f.csv")
        self.assertEqual(list(AccountPosition.objects.values_list("account_number", flat=True)),
                         ["X00000001"])

    def test_etrade_csv(self):
        text = "\n".join([
            "Account Summary", "Account,Net Account Value", '"\u202eRollover IRA -5250\u200b",1000.00',
            "", "", "", "", "", "", "View Summary - All Positions",
            "Symbol,Last Price $,Change $,Change %,Quantity,Price Paid $,Day's Gain $,"
            "Total Gain $,Total Gain %,Value $",
            "VTI,100.00,1.00,1.00,5,90.00,5.00,50.00,11.1,500.00",
            "", "Generated at Nov 12 2025 05:44 PM ET"])
        import_etrade_csv(SimpleUploadedFile("e.csv", text.encode()), self.user, "e.csv")
        position = AccountPosition.objects.get()
        self.assertEqual((position.account_number, position.account_name),
                         ("Rollover IRA -5250", "Rollover IRA -5250"))


@override_settings(BASE_URL=BASE_URL)
class FidelityPageTests(TestCase):
    def setUp(self):
        self.user = local_user()
        self.client.force_login(self.user)
        self.url = reverse("bookmarklet_import", kwargs={"source": "fidelity"})

    def create(self):
        return self.client.post(self.url, {"create": "1", "current_password": PASSWORD})

    def test_page_and_token(self):
        page = self.client.get(self.url)
        self.assertContains(page, "No token yet.")
        self.assertContains(page, 'id="fidelity-unverified"')
        self.assertContains(page, 'id="bm-post-missing"')
        resp = self.create()
        self.assertIn("no-store", resp["Cache-Control"])
        code = page_code(resp.content.decode(), "bm-post-code")
        token = code_string(code, "T")
        self.assertEqual(code_string(code, "U"), BASE_URL + "/import/fidelity/submit/")
        self.assertEqual(import_tokens.authenticate(token, FIDELITY), self.user)
        self.assertIsNone(import_tokens.authenticate(token, NYSAVES))
        self.assertNotIn(token[4:], self.client.get(self.url).content.decode())

    def test_revoke_leaves_the_nysaves_token(self):
        _row, nysaves = import_tokens.issue(self.user, self.user, scope=NYSAVES)
        self.create()
        resp = self.client.post(self.url, {"revoke": "1"})
        self.assertRedirects(resp, self.url)
        self.assertIsNotNone(ImportToken.objects.get(scope=FIDELITY).revoked_at)
        self.assertEqual(import_tokens.authenticate(nysaves, NYSAVES), self.user)
        self.assertContains(self.client.get(reverse("nysaves_import")), "Active")

    def test_unknown_source_page_is_404(self):
        self.assertEqual(self.client.get("/import/etrade/").status_code, 404)

    def test_no_inline_handlers(self):
        self.create()
        import_tokens.issue(self.user, self.user, scope=NYSAVES)
        for url in (self.url, reverse("nysaves_import")):
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                self.assertNotIn("onclick", html)
                self.assertIn("data-confirm=", html)

    def test_accounts_page_links_both_bookmarklets(self):
        html = self.client.get(reverse("accounts")).content.decode()
        self.assertIn('href="/import/fidelity/"', html)
        self.assertIn('href="/import/nysaves/"', html)


def cell(text, colindex=None, tag="td", role=None):
    spec = {"tag": tag, "text": text}
    if role:
        spec["role"] = role
    if colindex:
        spec["attrs"] = {"aria-colindex": colindex}
    return spec


def table_page():
    """A plain table with account rows above their positions."""
    head = ["Symbol", "Description", "Quantity", "Last Price", "Last Price Change",
            "Current Value", "Cost Basis Total"]
    return [{"tag": "table", "children": [
        {"tag": "thead", "children": [{"tag": "tr", "children": [cell(h, tag="th") for h in head]}]},
        {"tag": "tbody", "children": [
            {"tag": "tr", "children": [cell("Individual - TOD X00000001")]},
            {"tag": "tr", "children": [cell(t) for t in (
                "FXAIX", "SAMPLE 500 INDEX", "10.5", "$200.00", "+$1.00", "$2,100.00", "$1,800.00")]},
            {"tag": "tr", "children": [cell(t) for t in (
                "SPAXX**", "SAMPLE MONEY MARKET", "", "", "", "$50.25", "")]},
            {"tag": "tr", "children": [cell(t) for t in (
                "Account Total", "", "", "", "", "$2,150.25", "")]},
            {"tag": "tr", "children": [cell("ROTH IRA (X00000002)")]},
            {"tag": "tr", "children": [cell(t) for t in (
                "VTI", "SAMPLE TOTAL MARKET", "3", "$250.00", "-$2.00", "$750.00", "$600.00")]},
        ]},
    ]}]


def grid_page():
    """An ARIA grid that renders pinned and scrolling columns as separate row
    elements, out of display order."""
    def row(index, cells):
        return {"tag": "div", "role": "row", "attrs": {"aria-rowindex": index}, "children": cells}
    return [{"tag": "div", "role": "grid", "children": [
        {"tag": "div", "role": "rowgroup", "children": [
            row(1, [cell("Symbol", 1, "div", "columnheader")]),
            row(1, [cell(h, i, "div", "columnheader")
                    for i, h in ((2, "Quantity"), (3, "Current Value"), (4, "Last Price"))]),
        ]},
        {"tag": "div", "role": "rowgroup", "children": [  # pinned symbol column
            row(3, [cell("AAPL Sample Inc", 1, "div", "gridcell")]),
            row(2, [cell("Brokerage X00000003", 1, "div", "gridcell")]),
        ]},
        {"tag": "div", "role": "rowgroup", "children": [  # scrolling columns
            row(2, [cell(t, i, "div", "gridcell") for i, t in ((2, ""), (3, "$600.00"), (4, ""))]),
            row(3, [cell(t, i, "div", "gridcell")
                    for i, t in ((2, "3"), (3, "$600.00 +$5.00 +0.84%"), (4, "$200.00"))]),
        ]},
    ]}]


@unittest.skipUnless(bookmarklet_testing.NODE, "needs Node.js to run the bookmarklets")
class FidelityBookmarkletTests(TestCase):
    """The bookmarklet against stand-in pages. These show the logic works on
    the shapes it expects; they say nothing about Fidelity's real page."""

    code = bookmarklets.render("fidelity-send", token="gpi_placeholder",
                               submit_url="https://glidepath.example/import/fidelity/submit/")

    def test_reads_a_table_with_account_rows(self):
        out = bookmarklet_testing.run(self.code, table_page())
        self.assertEqual(len(out["confirms"]), 1)
        self.assertIn("Found 2 Fidelity accounts and 3 positions", out["confirms"][0])
        self.assertIn("...0001 Individual - TOD: 2 positions", out["confirms"][0])
        self.assertEqual(out["urls"], ["https://glidepath.example/import/fidelity/submit/"] * 2)
        preview, body = out["posts"]
        self.assertEqual(preview, {**body, "preview": True})
        self.assertNotIn("preview", body)
        self.assertEqual(body["token"], "gpi_placeholder")
        self.assertEqual(body["accounts"], [
            {"account_number": "X00000001", "account_name": "Individual - TOD", "positions": [
                {"symbol": "FXAIX", "description": "SAMPLE 500 INDEX", "quantity": "10.5",
                 "last_price": "200.00", "last_price_change": "1.00", "current_value": "2100.00",
                 "cost_basis_total": "1800.00"},
                {"symbol": "SPAXX**", "description": "SAMPLE MONEY MARKET", "quantity": "",
                 "last_price": "", "last_price_change": "", "current_value": "50.25",
                 "cost_basis_total": ""}]},
            {"account_number": "X00000002", "account_name": "ROTH IRA", "positions": [
                {"symbol": "VTI", "description": "SAMPLE TOTAL MARKET", "quantity": "3",
                 "last_price": "250.00", "last_price_change": "-2.00", "current_value": "750.00",
                 "cost_basis_total": "600.00"}]},
        ])

    def test_reads_a_split_aria_grid(self):
        out = bookmarklet_testing.run(self.code, grid_page())
        self.assertEqual(out["posts"][1]["accounts"], [
            {"account_number": "X00000003", "account_name": "Brokerage", "positions": [
                {"symbol": "AAPL", "quantity": "3", "last_price": "200.00", "current_value": "600.00"}]},
        ])

    def test_cancel_sends_only_the_preview(self):
        out = bookmarklet_testing.run(self.code, table_page(), confirms=[False])
        self.assertEqual([p.get("preview") for p in out["posts"]], [True])

    def test_confirmation_lists_accounts_the_latest_export_had(self):
        note = "Your latest Fidelity export (Nov 8, 2025) also has account(s) ending 0009; ..."
        out = bookmarklet_testing.run(self.code, table_page(), responses=[
            {"ok": True, "preview": True, "omitted": ["0009"], "omitted_note": note},
            {"ok": True, "accounts": 2, "matched": 3, "omitted_note": note}])
        self.assertIn(note, out["confirms"][0])
        self.assertEqual(len(out["posts"]), 2)  # not blocked
        self.assertIn(note, out["alerts"][0])

    def test_a_refused_preview_stops_before_the_confirmation(self):
        out = bookmarklet_testing.run(self.code, table_page(), responses=[
            {"ok": False, "error": "Nothing was imported: ..."}])
        self.assertEqual(out["confirms"], [])
        self.assertEqual(len(out["posts"]), 1)
        self.assertIn("Glidepath refused the import: Nothing was imported", out["alerts"][0])

    def test_zero_width_and_control_characters_are_removed(self):
        page = table_page()
        page[0]["children"][1]["children"][0] = {"tag": "tr", "children": [
            cell("Individual \u200bX0000\u200b0001\u202e")]}
        out = bookmarklet_testing.run(self.code, page)
        self.assertEqual(out["posts"][1]["accounts"][0]["account_number"], "X00000001")
        self.assertEqual(out["posts"][1]["accounts"][0]["account_name"], "Individual")

    def test_no_table_fails_loudly_and_offers_an_outline(self):
        page = [{"tag": "pvd-page", "children": [
            {"tag": "div", "attrs": {"class": "card-123"}, "text": "Kid A X00000009 $1,234.56"}]}]
        out = bookmarklet_testing.run(self.code, page, confirms=[True], path="/ftgw/9123/positions")
        self.assertEqual(out["posts"], [])
        self.assertIn("No positions table found", out["confirms"][0])
        self.assertIn("Nothing was sent.", out["confirms"][0])
        outline = json.loads(out["copied"][0])
        self.assertEqual(outline["path"], "/ftgw/9999/positions")
        self.assertEqual(outline["customTags"], {"pvd-page": 1})
        self.assertNotIn("Kid", out["copied"][0])
        self.assertNotIn("1234", out["copied"][0])

    def test_outline_keeps_headers_and_hides_cell_text(self):
        page = table_page()
        page[0]["children"][1]["children"].insert(0, {"tag": "tr", "children": [
            cell(t) for t in ("FXAIX", "x", "1", "1", "1", "1", "1")]})  # before any account row
        out = bookmarklet_testing.run(self.code, page, confirms=[True])
        self.assertEqual(out["posts"], [])
        self.assertIn("1 position rows before any row naming an account number", out["confirms"][0])
        outline = json.loads(out["copied"][0])
        self.assertIn("Current Value", outline["grids"][0]["headers"])
        copied = out["copied"][0]
        for private in ("FXAIX", "X00000001", "Individual", "2,100"):
            self.assertNotIn(private, copied)

    def test_outline_shapes_row_headers_in_the_body(self):
        page = table_page()
        page[0]["children"][1]["children"].insert(0, {"tag": "tr", "children": [
            cell("Kid A Trust", tag="th"), *(cell("1") for _ in range(6))]})
        out = bookmarklet_testing.run(self.code, page, confirms=[True])
        self.assertEqual(out["posts"], [])
        outline = json.loads(out["copied"][0])
        self.assertIn("Symbol", outline["grids"][0]["headers"])
        self.assertIn("aaa a aaaaa", outline["grids"][0]["headers"])
        self.assertNotIn("Kid", out["copied"][0])
        self.assertNotIn("Trust", out["copied"][0])

    def test_declining_the_outline_copies_nothing(self):
        out = bookmarklet_testing.run(self.code, [], confirms=[False])
        self.assertEqual((out["posts"], out["copied"]), ([], []))

    @override_settings(BASE_URL=BASE_URL)
    def test_end_to_end_from_the_page_to_stored_positions(self):
        user = local_user()
        self.client.force_login(user)
        page = self.client.post(reverse("bookmarklet_import", kwargs={"source": "fidelity"}),
                                {"create": "1", "current_password": PASSWORD}).content.decode()
        out = bookmarklet_testing.run(page_code(page, "bm-post-code"), table_page())
        self.assertEqual(out["urls"], [BASE_URL + "/import/fidelity/submit/"] * 2)
        anonymous = self.client_class()  # no session cookie
        preview = anonymous.post("/import/fidelity/submit/", content_type="text/plain",
                                 data=json.dumps(out["posts"][0])).json()
        self.assertEqual(preview, {"ok": True, "preview": True, "accounts": 2, "positions": 3,
                                   "omitted": [], "omitted_note": ""})
        self.assertFalse(AccountUpload.objects.exists())
        resp = anonymous.post("/import/fidelity/submit/", content_type="text/plain",
                              data=json.dumps(out["posts"][1]))
        body = resp.json()
        self.assertTrue(body["ok"], body)
        self.assertEqual((body["accounts"], body["matched"]), (2, 3))
        upload = AccountUpload.objects.get(id=body["upload_id"])
        self.assertEqual(upload.user, user)
        self.assertEqual(str(AccountPosition.objects.get(upload=upload, symbol="FXAIX").current_value_decimal),
                         "2100.000000")
