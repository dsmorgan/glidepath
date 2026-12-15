"""Holdings revalued from refreshed 529 unit prices (#112, ADR-0014).

All fixtures are synthetic.
"""

import io
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import scraper_service
from .account_services import (
    PRICE_IMPORTED, PRICE_REFRESHED, analyze_portfolio, calculate_rebalance_recommendations,
    parse_nysaves_csv, value_position,
)
from .education_projection import calculate_education_projection
from .models import (
    AccountPosition, AccountUpload, Portfolio, PortfolioItem, User, VirtualFund,
)
from .timeutil import current_calendar_year

GROWTH = "Growth Stock Index Portfolio"
GROWTH_SLUG = "growth-stock-index"
BOND = "Bond Market Index Portfolio"


def _csv(text):
    f = io.BytesIO(text.encode("utf-8"))
    f.name = "n.csv"
    return f


def _days_ago(days):
    return timezone.now() - timedelta(days=days)


class RevalueTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="rv", email="rv@example.com")
        self.growth = VirtualFund.objects.get(slug=GROWTH_SLUG)
        # No price on file until a test sets one.
        VirtualFund.objects.update(unit_price=None, price_as_of=None)

    def _import(self, rows, held_days_ago=10):
        """Import NYSaves rows (account, fund name, units, unit price, value)
        and date the upload `held_days_ago` days back."""
        text = "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
        for account, fund, units, price, value in rows:
            text += f"{account},Kid A,{fund},{units},{price},{value}\n"
        upload = parse_nysaves_csv(_csv(text), self.user, "n.csv")["upload"]
        AccountUpload.objects.filter(pk=upload.pk).update(as_of=_days_ago(held_days_ago))
        return upload

    def _portfolio(self, pairs, account_type="education"):
        year = current_calendar_year()
        pf = Portfolio.objects.create(
            user=self.user, name=f"pf{Portfolio.objects.count()}", account_type=account_type,
            year_born=year - 8, enrollment_age=18, retirement_age=65,
            annual_withdrawal=Decimal("1000"), return_assumption=Decimal("5"))
        for account, symbol in pairs:
            PortfolioItem.objects.create(portfolio=pf, account_number=account, symbol=symbol)
        return pf

    def _price(self, fund, price, days_ago):
        fund.unit_price = Decimal(price)
        fund.price_as_of = timezone.localdate() - timedelta(days=days_ago)
        fund.save()

    def _position(self, account="NYS-1"):
        return (AccountPosition.objects.select_related("upload", "virtual_fund")
                .get(account_number=account, symbol=GROWTH_SLUG))


class ValuePositionTests(RevalueTestCase):
    def test_newer_price_revalues_exactly(self):
        self._import([("NYS-1", GROWTH, "12.345678", "10.00", "")])
        self._price(self.growth, "10.1235", days_ago=1)
        v = value_position(self._position())
        # Exact Decimal product: no rounding until display.
        self.assertEqual(v.value, Decimal("12.345678") * Decimal("10.1235"))
        self.assertEqual(v.value, Decimal("124.9814712330"))
        self.assertEqual(v.source, PRICE_REFRESHED)
        self.assertEqual(v.priced_as_of, timezone.localdate() - timedelta(days=1))
        self.assertEqual(v.price, Decimal("10.1235"))

    def test_older_price_keeps_imported_value(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        self._price(self.growth, "25.00", days_ago=30)
        v = value_position(self._position())
        self.assertEqual(v.value, Decimal("200"))
        self.assertEqual(v.source, PRICE_IMPORTED)
        self.assertEqual(v.priced_as_of, timezone.localdate() - timedelta(days=10))

    def test_same_day_price_keeps_imported_value(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")], held_days_ago=0)
        self._price(self.growth, "25.00", days_ago=0)
        self.assertEqual(value_position(self._position()).source, PRICE_IMPORTED)

    def test_no_price_date_keeps_imported_value(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        self.growth.unit_price = Decimal("25")
        self.growth.save()
        self.assertEqual(value_position(self._position()).value, Decimal("200"))

    def test_unreadable_units_keep_imported_value_with_note(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        AccountPosition.objects.filter(symbol=GROWTH_SLUG).update(
            quantity="n/a", quantity_decimal=None)
        self._price(self.growth, "25.00", days_ago=1)
        v = value_position(self._position())
        self.assertEqual(v.value, Decimal("200"))
        self.assertEqual(v.source, PRICE_IMPORTED)
        self.assertIn("units couldn't be read", v.note)

    def test_real_ticker_keeps_imported_value(self):
        upload = AccountUpload.objects.create(
            user=self.user, file_datetime="x", upload_type="fidelity", filename="f.csv",
            as_of=_days_ago(3))
        AccountPosition.objects.create(upload=upload, account_number="F1", symbol="VTI",
                                       description="", quantity="2", last_price="100",
                                       current_value="200")
        v = value_position(AccountPosition.objects.get(symbol="VTI"))
        self.assertEqual((v.value, v.source), (Decimal("200"), PRICE_IMPORTED))
        self.assertEqual(v.priced_as_of, timezone.localdate() - timedelta(days=3))


class AnalysisRevalueTests(RevalueTestCase):
    def test_analysis_totals_and_dates_follow_refreshed_price(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        pf = self._portfolio([("NYS-1", GROWTH_SLUG)])
        self.assertEqual(analyze_portfolio(pf)["total_value"], Decimal("200.00"))
        self.assertIsNone(analyze_portfolio(pf)["priced_as_of"])

        self._price(self.growth, "25.005", days_ago=1)
        a = analyze_portfolio(pf)
        # 10 x 25.005 = 250.05 exactly; drift and totals use it.
        self.assertEqual(a["total_value"], Decimal("250.05"))
        self.assertEqual(a["invested_total"], Decimal("250.05"))
        price_day = timezone.localdate() - timedelta(days=1)
        self.assertEqual(a["priced_as_of"], price_day)
        row = a["holdings_as_of"][0]
        self.assertEqual(row["priced_as_of"], price_day)
        self.assertFalse(row["priced_partly"])
        symbols = [s for c in a["category_details"] for s in c["symbols"]]
        self.assertTrue(symbols)
        self.assertTrue(all(s["price_source"] == PRICE_REFRESHED for s in symbols))
        self.assertTrue(all(s["priced_as_of"] == price_day for s in symbols))
        self.assertEqual(sum(c["subtotal"] for c in a["category_details"]), Decimal("250.05"))

    def test_fresh_price_does_not_clear_stale_holdings_flag(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")], held_days_ago=45)
        self._price(self.growth, "25.00", days_ago=1)
        a = analyze_portfolio(self._portfolio([("NYS-1", GROWTH_SLUG)]))
        self.assertEqual(a["total_value"], Decimal("250.00"))
        self.assertTrue(a["as_of_stale"])
        self.assertTrue(a["holdings_as_of"][0]["stale"])

    def test_unreadable_units_warn_and_keep_imported_value(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        AccountPosition.objects.filter(symbol=GROWTH_SLUG).update(
            quantity="n/a", quantity_decimal=None)
        self._price(self.growth, "25.00", days_ago=1)
        a = analyze_portfolio(self._portfolio([("NYS-1", GROWTH_SLUG)]))
        self.assertEqual(a["total_value"], Decimal("200.00"))
        self.assertIsNone(a["priced_as_of"])
        self.assertTrue(any("units couldn't be read" in w for w in a["warnings"]))

    def test_mixed_portfolio(self):
        """A ticker keeps its imported value; one 529 fund is repriced and
        another in the same account (no newer price) isn't."""
        self._import([("NYS-1", GROWTH, "10", "20.00", ""),
                      ("NYS-1", BOND, "4", "50.00", "")])
        bond = VirtualFund.objects.get(name=BOND)
        self._price(bond, "55.00", days_ago=20)  # older than the holdings
        self._price(self.growth, "21.00", days_ago=2)
        fidelity = AccountUpload.objects.create(
            user=self.user, file_datetime="x", upload_type="fidelity", filename="f.csv",
            as_of=_days_ago(5))
        AccountPosition.objects.create(upload=fidelity, account_number="F1", symbol="VTI",
                                       description="", quantity="3", last_price="100",
                                       current_value="300")
        pf = self._portfolio([("NYS-1", GROWTH_SLUG), ("NYS-1", bond.slug), ("F1", "VTI")],
                             account_type="retirement")
        a = analyze_portfolio(pf)
        self.assertEqual(a["total_value"], Decimal("210.00") + Decimal("200.00") + Decimal("300.00"))
        rows = {r["account_number"]: r for r in a["holdings_as_of"]}
        self.assertEqual(rows["NYS-1"]["priced_as_of"], timezone.localdate() - timedelta(days=2))
        self.assertTrue(rows["NYS-1"]["priced_partly"])
        self.assertIsNone(rows["F1"]["priced_as_of"])
        by_ticker = {}
        for c in a["category_details"]:
            for s in c["symbols"]:
                by_ticker.setdefault(s["ticker"], set()).add(s["price_source"])
        self.assertEqual(by_ticker[GROWTH_SLUG], {PRICE_REFRESHED})
        self.assertEqual(by_ticker[bond.slug], {PRICE_IMPORTED})
        self.assertEqual(by_ticker["VTI"], {PRICE_IMPORTED})

    def test_rebalance_and_projection_start_use_revalued_total(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        pf = self._portfolio([("NYS-1", GROWTH_SLUG)])
        self._price(self.growth, "30.00", days_ago=1)
        projection = calculate_education_projection(pf)
        self.assertTrue(projection["available"])
        self.assertEqual(projection["current_balance"], 300.0)
        self.assertEqual(projection["balances"][0], 300.0)
        rb = calculate_rebalance_recommendations(pf, 2.0)
        self.assertEqual(rb["message"], "No glidepath rule assigned or retirement age not set")


class RevalueDisplayTests(RevalueTestCase):
    def setUp(self):
        super().setUp()
        self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        self.pf = self._portfolio([("NYS-1", GROWTH_SLUG)])
        self.client.force_login(self.user)

    def _dashboard(self):
        return self.client.get(reverse("education_dashboard", args=[self.pf.id]))

    def test_refresh_then_dashboard_shows_new_value_and_price_date(self):
        before = self._dashboard()
        self.assertContains(before, "$200.00")
        self.assertContains(before, "(imported)")

        price_day = timezone.localdate() - timedelta(days=1)
        feed = {GROWTH: (Decimal("23.4500"), price_day)}
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            self.client.post(reverse("refresh_education_prices", args=[self.pf.id]))

        after = self._dashboard()
        self.assertContains(after, "$234.50")
        self.assertNotContains(after, "$200.00")
        self.assertContains(after, "23.4500")
        day = f"{price_day:%b} {price_day.day}, {price_day.year}"
        self.assertContains(after, f"{day} <span class=\"text-xs\">(refreshed price)</span>",
                            html=False)
        self.assertContains(after, f"priced as of {day}")
        self.assertEqual(after.context["projection"]["current_balance"], 234.5)

    def test_portfolio_page_and_csv_show_price_dates(self):
        self._price(self.growth, "22.00", days_ago=1)
        price_day = timezone.localdate() - timedelta(days=1)
        day = f"{price_day:%b} {price_day.day}, {price_day.year}"
        page = self.client.get(reverse("portfolios"), {"portfolio": str(self.pf.id)})
        self.assertContains(page, "Priced As Of")
        self.assertContains(page, "(refreshed price)")
        self.assertContains(page, f"priced as of {day} (refreshed unit prices)")
        csv = self.client.get(reverse("download_portfolio_csv", args=[self.pf.id]))
        self.assertIn(f"priced as of {price_day.isoformat()} (refreshed unit prices)",
                      csv.content.decode())

    def test_imported_value_shows_holdings_date_as_price_date(self):
        held = timezone.localdate() - timedelta(days=10)
        page = self.client.get(reverse("portfolios"), {"portfolio": str(self.pf.id)})
        self.assertNotContains(page, "(refreshed price)")
        self.assertContains(
            page, f'<td class="px-6 py-3 text-gray-700">{held:%b} {held.day}, {held.year}</td>')
