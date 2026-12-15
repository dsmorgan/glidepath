"""CSV formula-injection guard (csv_safe) and the portfolio-analysis export."""

import csv
from decimal import Decimal
from io import StringIO

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from .csv_safe import csv_safe
from .models import (
    AccountPosition, AccountUpload, AssetCategory, AssetClass, Fund, Portfolio,
    PortfolioItem, User,
)
from .test_rebalance import _login

HYPERLINK = '=HYPERLINK("http://example.com","x")'


class CsvSafeTests(SimpleTestCase):
    def test_formula_prefixes_are_quoted(self):
        for value in (HYPERLINK, "+1", "-cmd", "@SUM(A1:A2)", "\t=1", "\r=1"):
            with self.subTest(value=value):
                self.assertEqual(csv_safe(value), "'" + value)

    def test_plain_text_is_unchanged(self):
        for value in ("VTI", "Large Cap", "Z123", "", "a=b", "1+1", "(blank)"):
            with self.subTest(value=value):
                self.assertEqual(csv_safe(value), value)

    def test_numbers_and_none_are_unchanged(self):
        for value in (-5, -5.25, Decimal("-1500.00"), 0, None):
            with self.subTest(value=value):
                self.assertIs(csv_safe(value), value)


class PortfolioCsvExportInjectionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="csvx", email="csvx@example.com")
        stocks = AssetClass.objects.get(name="Stocks")
        category = AssetCategory.objects.create(name=HYPERLINK, asset_class=stocks)
        Fund.objects.create(ticker="AAA", name="Fund A", category=category)
        upload = AccountUpload.objects.create(
            user=self.user, file_datetime="x", upload_type="fidelity", filename="f.csv",
            entry_count=4)
        self.pf = Portfolio.objects.create(user=self.user, name="csv", account_type="retirement")
        for account, symbol, value in (
                ("ACC1", "AAA", "100.00"),                        # valued, crafted category
                ('=HYPERLINK("http://example.com")', "@SUM(A1:A2)", "-cmd"),  # unvalued
                ("ACC1", "+1", "n/a"),                            # unvalued
                ("ACC1", "PendingActivity", "-500.00")):          # negative amount
            AccountPosition.objects.create(upload=upload, account_number=account, symbol=symbol,
                                           description="", quantity="1", current_value=value)
            PortfolioItem.objects.create(portfolio=self.pf, account_number=account, symbol=symbol)
        _login(self.client, self.user)

    def _rows(self):
        resp = self.client.get(reverse("download_portfolio_csv", args=[self.pf.id]))
        self.assertEqual(resp.status_code, 200)
        return list(csv.reader(StringIO(resp.content.decode())))

    def test_user_derived_cells_are_quoted(self):
        rows = self._rows()
        self.assertIn("'" + HYPERLINK, [r[0] for r in rows if r])
        self.assertIn(["Unvalued", "'=HYPERLINK(\"http://example.com\")", "'@SUM(A1:A2)",
                       "'-cmd", "", ""], rows)
        self.assertIn(["Unvalued", "ACC1", "'+1", "n/a", "", ""], rows)
        # No cell a spreadsheet would run as a formula, apart from amounts.
        for row in rows:
            for cell in row:
                if cell.startswith(("=", "+", "@", "\t", "\r")):
                    self.fail(f"unescaped formula cell: {cell!r}")

    def test_amounts_are_not_quoted(self):
        totals = {r[0]: r for r in self._rows() if r}
        self.assertEqual(totals["Pending Activity (not allocated)"][2], "-$500.00")
        self.assertEqual(totals["Invested Total"][2], "$100.00")
        self.assertEqual(totals["Total Portfolio Value"][2], "-$400.00")
