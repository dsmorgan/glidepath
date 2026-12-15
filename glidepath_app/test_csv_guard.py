"""CSV formula guard on the funds and rules exports; NYSaves value warnings (#181).

All fixtures are synthetic.
"""

import csv
from decimal import Decimal
from io import StringIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from .account_services import ingest_nysaves_rows
from .models import (
    AssetCategory, AssetClass, ClassAllocation, CategoryAllocation, Fund,
    GlidepathRule, RuleSet, User, VirtualFund,
)
from .test_rebalance import _login

EVIL = '=HYPERLINK("http://example.com")'


def _rows(resp):
    return list(csv.reader(StringIO(resp.content.decode())))


class FundsCsvGuardTests(TestCase):
    def test_funds_export_guards_text_cells(self):
        user = User.objects.create(username="fg", email="fg@example.com")
        _login(self.client, user)
        stocks = AssetClass.objects.get(name="Stocks")
        cat = AssetCategory.objects.create(name="@evil", asset_class=stocks)
        Fund.objects.create(ticker="+AAA", name=EVIL, category=cat, preference=3)
        rows = _rows(self.client.get(reverse("download_funds_csv")))
        row = next(r for r in rows if r[0].endswith("AAA"))
        self.assertEqual(row, ["'+AAA", "'" + EVIL, "Stocks:@evil", "3"])


    def test_guarded_category_class_and_round_trip(self):
        user = User.objects.create(username="fg2", email="fg2@example.com", role=0)
        _login(self.client, user)
        cls = AssetClass.objects.create(name="=Cls")
        cat = AssetCategory.objects.create(name="+Cat", asset_class=cls)
        Fund.objects.create(ticker="-BBB", name="@Name", category=cat, preference=2)
        Fund.objects.create(ticker="QQQ", name="'quoted", preference=5)  # not guarded
        resp = self.client.get(reverse("download_funds_csv"))
        rows = _rows(resp)
        row = next(r for r in rows if r[0] == "'-BBB")
        self.assertEqual(row[2], "'=Cls:+Cat")
        # Re-import into an empty catalog returns the original values.
        Fund.objects.all().delete()
        AssetCategory.objects.filter(asset_class=cls).delete()
        cls.delete()
        r = self.client.post(reverse("upload_funds_csv"), {
            "file": SimpleUploadedFile("funds.csv", resp.content, content_type="text/csv")})
        self.assertEqual(r.status_code, 302)
        self.assertNotIn("funds_upload_error", self.client.session)
        fund = Fund.objects.get(ticker="-BBB")
        self.assertEqual(fund.name, "@Name")
        self.assertEqual((fund.category.asset_class.name, fund.category.name), ("=Cls", "+Cat"))
        self.assertEqual(Fund.objects.get(ticker="QQQ").name, "'quoted")


class RulesCsvGuardTests(TestCase):
    def test_rules_export_guards_header_names(self):
        user = User.objects.create(username="rg", email="rg@example.com")
        _login(self.client, user)
        cls = AssetClass.objects.create(name="=Cls")
        cat = AssetCategory.objects.create(name="Cat", asset_class=cls)
        rs = RuleSet.objects.create(name="guard-rs")
        rule = GlidepathRule.objects.create(ruleset=rs, gt_retire_age=-100, lt_retire_age=100)
        ClassAllocation.objects.create(rule=rule, asset_class=cls, percentage=Decimal("100"))
        CategoryAllocation.objects.create(rule=rule, asset_category=cat, percentage=Decimal("100"))
        rows = _rows(self.client.get(reverse("export_rules"), {"ruleset": rs.id}))
        self.assertEqual(rows[0][2:], ["'=Cls", "'=Cls:Cat"])
        self.assertEqual(rows[1][2:], ["100.00%", "100.00%"])


class NysavesValueWarningTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="nv", email="nv@example.com")
        self.fund = VirtualFund.objects.get(provider__slug="nysaves",
                                            name="Moderate Growth Portfolio")

    def _row(self, units="10", price="2", value=""):
        return {"Account Number": "N-1", "Account Name": "Kid",
                "Portfolio Name": self.fund.name, "Units": units,
                "Unit Price": price, "Current Value": value}

    def _ingest(self, **kw):
        return ingest_nysaves_rows([self._row(**kw)], self.user, "w.csv")

    def test_unreadable_value_warns_with_symbol_and_fallback(self):
        result = self._ingest(value="n/a")
        self.assertEqual(result["matched"], 1)
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn(self.fund.slug, result["warnings"][0])
        self.assertIn("10 × 2", result["warnings"][0])
        self.assertEqual(result["upload"].positions.get().current_value_decimal, Decimal("20"))

    def test_blank_or_valid_value_does_not_warn(self):
        self.assertEqual(self._ingest(value="")["warnings"], [])
        self.assertEqual(self._ingest(value="$25.00")["warnings"], [])

    def test_computed_value_over_limit_is_rejected(self):
        other = {"Account Number": "N-2", "Account Name": "Kid",
                 "Portfolio Name": self.fund.name, "Units": "5", "Unit Price": "1",
                 "Current Value": ""}
        result = ingest_nysaves_rows(
            [self._row(units="1000000000", price="1000000000"), other], self.user, "w.csv")
        self.assertEqual(result["matched"], 1)
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("too large", result["errors"][0])
        self.assertEqual(result["upload"].positions.count(), 1)

    def test_only_over_limit_row_raises(self):
        with self.assertRaises(ValueError):
            self._ingest(units="1000000000", price="1000000000")


class NysavesWarningDetailTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="nv2", email="nv2@example.com")
        self.fund = VirtualFund.objects.get(provider__slug="nysaves",
                                            name="Moderate Growth Portfolio")

    def _ingest(self, **kw):
        row = {"Account Number": "N-1", "Account Name": "Kid",
               "Portfolio Name": self.fund.name, "Units": "10", "Unit Price": "2",
               "Current Value": kw["value"]}
        return ingest_nysaves_rows([row], self.user, "w.csv")

    def test_warning_names_the_account(self):
        result = self._ingest(value="n/a")
        self.assertIn("acct N-1", result["warnings"][0])

    def test_csv_page_advice_for_unstorable_value(self):
        _login(self.client, self.user)
        csv_text = (
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            f"N-1,Kid,{self.fund.name},1000000000,1000000000,\n"
            f"N-2,Kid,{self.fund.name},5,1,\n")
        resp = self.client.post(reverse("accounts"), {
            "upload_type": "nysaves",
            "file": SimpleUploadedFile("n.csv", csv_text.encode(), content_type="text/csv")})
        self.assertContains(resp, "Correct Units or Unit Price")
        self.assertNotContains(resp, "Refresh prices")
