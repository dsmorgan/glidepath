"""NYSaves units-only imports warn when the fallback price is stale (#117)."""

import io
from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase

from .account_services import NYSAVES_STALE_PRICE_DAYS, parse_nysaves_csv
from .models import User, VirtualFund


def _csv(text):
    f = io.BytesIO(text.encode("utf-8"))
    f.name = "n.csv"
    return f


class StaleFallbackPriceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="sp", email="sp@example.com")
        self.fund = VirtualFund.objects.filter(provider__slug="nysaves").first()

    def _import(self, extra=""):
        return parse_nysaves_csv(_csv(
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            f"NYS-1,Kid,{self.fund.name},10,{extra},\n"
        ), self.user, "n.csv")

    def _set_price(self, as_of):
        self.fund.unit_price = Decimal("20.0000")
        self.fund.price_as_of = as_of
        self.fund.save()

    def test_old_fallback_price_warns(self):
        self._set_price(date.today() - timedelta(days=NYSAVES_STALE_PRICE_DAYS + 30))
        result = self._import()
        self.assertEqual(result["matched"], 1)  # not blocked
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn(self.fund.name, result["warnings"][0])
        self.assertIn("days old", result["warnings"][0])

    def test_unknown_price_date_warns(self):
        self._set_price(None)
        w = self._import()["warnings"]
        self.assertEqual(len(w), 1)
        self.assertIn("no recorded date", w[0])
        self.assertNotIn("days old", w[0])

    def test_seven_day_boundary(self):
        self._set_price(date.today() - timedelta(days=NYSAVES_STALE_PRICE_DAYS))
        self.assertEqual(self._import()["warnings"], [])
        self._set_price(date.today() - timedelta(days=NYSAVES_STALE_PRICE_DAYS + 1))
        self.assertEqual(len(self._import()["warnings"]), 1)

    def test_future_price_date_warns(self):
        self._set_price(date.today() + timedelta(days=3))
        w = self._import()["warnings"]
        self.assertEqual(len(w), 1)
        self.assertIn("in the future", w[0])

    def test_fresh_fallback_price_does_not_warn(self):
        self._set_price(date.today() - timedelta(days=1))
        self.assertEqual(self._import()["warnings"], [])

    def test_explicit_unit_price_does_not_warn(self):
        self._set_price(date.today() - timedelta(days=400))
        self.assertEqual(self._import(extra="21.50")["warnings"], [])

    def test_no_price_at_all_is_refused(self):
        self.fund.unit_price = None
        self.fund.save()
        with self.assertRaises(ValueError):
            self._import()
