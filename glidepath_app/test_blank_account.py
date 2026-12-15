"""A blank account number never reaches storage (#188).

The bookmarklet submit endpoint answers 400 before ingest, the bookmarklets
stop before they post or copy, and a NYSaves CSV row with a blank Account
Number refuses the whole import. Every value here is a made-up placeholder.
"""
import html
import json
import re
import shutil
import subprocess
import unittest

from django.test import TestCase, override_settings
from django.urls import reverse

from . import import_tokens
from .account_services import parse_nysaves_csv
from .models import Account, AccountPosition, AccountUpload, User
from .test_auth import BASE_URL, PASSWORD, local_user
from .tests import _csv_file
from .views import NO_ACCOUNT_NUMBER

POSITIONS = [{"portfolio_name": "Income Portfolio", "units": "1",
              "unit_price": "10", "current_value": "10"}]
HEADER = "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"


def nothing_stored(test):
    test.assertFalse(AccountUpload.objects.exists())
    test.assertFalse(AccountPosition.objects.exists())
    test.assertFalse(Account.objects.exists())


class SubmitBlankAccountTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="bm", email="bm@example.com")
        _row, self.token = import_tokens.issue(self.user, created_by=self.user)

    def post(self, body):
        return self.client.post(reverse("nysaves_import_submit"), content_type="text/plain",
                                data=json.dumps(body))

    def test_blank_or_missing_account_number_is_refused(self):
        for account_number in ("", "   ", " \t\n ", "\u00a0", "\u200b", "\ufeff", " \u200b ",
                               "\u2060\u200d", None, 123, ["A1"], {"a": 1}):
            with self.subTest(account_number=account_number):
                resp = self.post({"token": self.token, "account_number": account_number,
                                  "account_name": "Kid A", "positions": POSITIONS})
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json(), {"ok": False, "error": NO_ACCOUNT_NUMBER})
                self.assertEqual(resp["Access-Control-Allow-Origin"], "*")
                nothing_stored(self)
        resp = self.post({"token": self.token, "positions": POSITIONS})  # no key at all
        self.assertEqual(resp.status_code, 400)
        nothing_stored(self)

    def test_the_token_is_checked_first(self):
        resp = self.post({"token": "not-a-token", "account_number": "", "positions": POSITIONS})
        self.assertEqual(resp.status_code, 401)

    def test_a_non_string_account_name_is_ignored(self):
        resp = self.post({"token": self.token, "account_number": "X1234",
                          "account_name": 5, "positions": POSITIONS})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(AccountPosition.objects.get().account_number, "X1234")

    def test_a_number_is_stripped(self):
        resp = self.post({"token": self.token, "account_number": "  X1234 ",
                          "account_name": "Kid A", "positions": POSITIONS})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(AccountPosition.objects.get().account_number, "X1234")

    def test_zero_width_characters_are_removed_before_storing(self):
        resp = self.post({"token": self.token, "account_number": "\u200bX12\u200d34\ufeff",
                          "account_name": "Kid A", "positions": POSITIONS})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(AccountPosition.objects.get().account_number, "X1234")
        self.assertEqual(Account.objects.get().account_number, "X1234")


class CsvBlankAccountTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="csv", email="csv@example.com")

    def test_a_blank_account_number_refuses_the_import(self):
        for blank in ("", "   "):
            with self.subTest(blank=blank):
                text = (HEADER + "X1234,Kid A,Income Portfolio,10,5.00,\n"
                        f"{blank},Kid B,Income Portfolio,3,5.00,\n")
                with self.assertRaises(ValueError) as cm:
                    parse_nysaves_csv(_csv_file(text), self.user, "n.csv")
                self.assertIn("Income Portfolio row has no Account Number", str(cm.exception))
                nothing_stored(self)

    def test_a_zero_width_account_number_is_blank(self):
        text = HEADER + "\u200b\ufeff,Kid A,Income Portfolio,10,5.00,\n"
        with self.assertRaisesMessage(ValueError, "Income Portfolio row has no Account Number"):
            parse_nysaves_csv(_csv_file(text), self.user, "n.csv")
        nothing_stored(self)
        text = HEADER + "\u200bX1234,Kid A,Income Portfolio,10,5.00,\n"
        parse_nysaves_csv(_csv_file(text), self.user, "n.csv")
        self.assertEqual(AccountPosition.objects.get().account_number, "X1234")

    def test_header_names_are_stripped(self):
        text = ("Account Number ,Account Name, Portfolio Name ,Units,Unit Price,Current Value\n"
                "X1234,Kid A,Income Portfolio,10,5.00,\n")
        result = parse_nysaves_csv(_csv_file(text), self.user, "n.csv")
        self.assertEqual(result["matched"], 1)
        self.assertEqual(AccountPosition.objects.get().account_number, "X1234")

    def test_blank_footer_rows_are_still_skipped(self):
        text = HEADER + "X1234,Kid A,Income Portfolio,10,5.00,\n,,,,,\n"
        result = parse_nysaves_csv(_csv_file(text), self.user, "n.csv")
        self.assertEqual(result["matched"], 1)

    def test_the_accounts_page_shows_the_error(self):
        self.client.force_login(self.user)
        text = HEADER + ",Kid A,Income Portfolio,10,5.00,\n"
        resp = self.client.post(reverse("accounts"), {
            "upload_type": "nysaves", "file": _csv_file(text, "n.csv")})
        self.assertContains(resp, "row has no Account Number")
        nothing_stored(self)


# Runs a bookmarklet in Node with a stand-in for the NYSaves page: the account
# number element, the Knockout component comment, and alert/fetch/clipboard.
HARNESS = r"""
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const out = {alerts: [], posts: [], copied: []};
globalThis.alert = m => out.alerts.push(String(m));
globalThis.NodeFilter = {SHOW_COMMENT: 128};
const comments = input.comments.map(v => ({nodeValue: v}));
globalThis.document = {
  body: {},
  querySelector(sel) {
    if (sel === '.unite-header-account-number' && input.account !== null) {
      return {textContent: input.account};
    }
    return null;
  },
  createNodeIterator() { let i = 0; return {nextNode() { return comments[i++] || null; }}; },
};
globalThis.fetch = (url, opts) => {
  out.posts.push(JSON.parse(opts.body));
  return Promise.resolve({json: () => Promise.resolve({ok: true, matched: 1})});
};
Object.defineProperty(globalThis, 'navigator', {value: {clipboard: {writeText: t => {
  out.copied.push(t); return Promise.resolve(); }}}});
globalThis.window = {prompt: (_m, t) => out.copied.push(t)};
(0, eval)(input.code);
setTimeout(() => process.stdout.write(JSON.stringify(out)), 50);
"""

COMPONENT = "ko component: " + json.dumps({
    "name": "UniteAccordion",
    "params": {"list": [{"item": {"toggleTitle": "Income Portfolio", "values": [
        {"type": "Units", "definition": ["1.5"]},
        {"type": "Price", "definition": ["$10.00"]},
        {"type": "Current Value", "definition": ["$15.00"]}]}}]},
}, separators=(",", ":"))


def run_bookmarklet(code, account):
    proc = subprocess.run(["node", "-e", HARNESS], input=json.dumps({
        "code": code, "account": account, "comments": [COMPONENT]}),
        capture_output=True, text=True, timeout=30, check=True)
    return json.loads(proc.stdout)


@unittest.skipUnless(shutil.which("node"), "needs Node.js to run the bookmarklets")
@override_settings(BASE_URL=BASE_URL)
class BookmarkletBlankAccountTests(TestCase):
    def setUp(self):
        self.user = local_user()
        self.client.force_login(self.user)
        page = self.client.post(reverse("nysaves_import"),
                                {"create": "1", "current_password": PASSWORD}).content.decode()
        # What a browser takes from the textarea: its text, entities decoded.
        self.code = {
            name: html.unescape(re.search(
                rf'id="{name}"[^>]*>(.*?)</textarea>', page, re.S).group(1))
            for name in ("bm-post-code", "bm-csv-code")
        }

    def test_send_stops_on_a_blank_account_number(self):
        for account in (None, "", "   \n  ", "\u200b", " \ufeff\u2060 "):
            with self.subTest(account=account):
                out = run_bookmarklet(self.code["bm-post-code"], account)
                self.assertEqual(out["posts"], [])
                self.assertEqual(out["alerts"], [NO_ACCOUNT_NUMBER])

    def test_send_posts_the_account_number(self):
        out = run_bookmarklet(self.code["bm-post-code"], "  \u200bX1234 ")
        self.assertEqual(len(out["posts"]), 1)
        self.assertEqual(out["posts"][0]["account_number"], "X1234")
        self.assertEqual(out["posts"][0]["positions"][0]["units"], "1.5")

    def test_copy_as_csv_stops_on_a_blank_account_number(self):
        for account in ("", "\u200b"):
            out = run_bookmarklet(self.code["bm-csv-code"], account)
            self.assertEqual(out["copied"], [])
            self.assertEqual(out["alerts"], [NO_ACCOUNT_NUMBER])
        out = run_bookmarklet(self.code["bm-csv-code"], "X1234")
        self.assertIn("X1234,", out["copied"][0])
