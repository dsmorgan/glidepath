"""Holdings revalued from refreshed 529 unit prices (#112, ADR-0014).

All fixtures are synthetic.
"""

import io
from datetime import datetime, time, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import scraper_service
from .account_services import (
    PRICE_CHANGE_LIMIT, PRICE_GAP_REIMPORT_DAYS, PRICE_IMPORTED, PRICE_REFRESHED,
    analyze_portfolio,
    calculate_rebalance_recommendations, parse_nysaves_csv, pending_price_changes,
    value_position,
)
from .scraper_service import refresh_virtual_fund_prices
from .services import import_glidepath_rules
from .education_projection import calculate_education_projection
from .models import (
    AccountPosition, AccountUpload, FundProvider, Portfolio, PortfolioItem, User, VirtualFund,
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
    """Noon local time, `days` local days ago (never near a day boundary)."""
    day = timezone.localdate() - timedelta(days=days)
    return timezone.make_aware(datetime.combine(day, time(12)))


def _day_text(day):
    return f"{day:%b} {day.day}, {day.year}"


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

    def test_eastern_day_decides_newer(self):
        """Holdings uploaded at 02:00 UTC are from the previous Eastern day, so
        a price dated the UTC day is newer and revalues them."""
        price_day = timezone.localdate() - timedelta(days=2)
        upload = self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        AccountUpload.objects.filter(pk=upload.pk).update(as_of=datetime(
            price_day.year, price_day.month, price_day.day, 2, 0, tzinfo=dt_timezone.utc))
        self._price(self.growth, "21.00", days_ago=2)
        v = value_position(self._position())
        self.assertEqual((v.source, v.value), (PRICE_REFRESHED, Decimal("210.00")))

    def test_future_dated_price_is_refused_with_note(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        self._price(self.growth, "21.00", days_ago=-1)
        v = value_position(self._position())
        self.assertEqual((v.source, v.value), (PRICE_IMPORTED, Decimal("200")))
        tomorrow = timezone.localdate() + timedelta(days=1)
        self.assertIn(f"dated {_day_text(tomorrow)}, after today", v.note)

    def test_price_far_from_imported_price_looks_wrong(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        self._price(self.growth, "200.00", days_ago=1)  # 10x: a typo or feed swap
        v = value_position(self._position())
        self.assertEqual((v.source, v.value), (PRICE_IMPORTED, Decimal("200")))
        held = timezone.localdate() - timedelta(days=10)
        priced = timezone.localdate() - timedelta(days=1)
        self.assertIn(
            f"price looks wrong: the {_day_text(priced)} unit price 200.0000 is 900% away "
            f"from the imported price 20.0000 of {_day_text(held)} (limit 25%)", v.note)

    def test_reference_is_value_over_units(self):
        """Value 205 for 10 units is a 20.50 price, though the file says 20.00:
        25.60 is within 25% of 20.50 (not of 20.00), so it revalues."""
        self._import([("NYS-1", GROWTH, "10", "20.00", "205")])
        self._price(self.growth, "25.60", days_ago=1)
        v = value_position(self._position())
        self.assertEqual((v.source, v.value), (PRICE_REFRESHED, Decimal("256.00")))

    def test_long_gap_asks_for_reimport_instead(self):
        """Holdings more than 90 days older than the price: a big move may be
        real, so the note asks for a re-import."""
        self.assertEqual(PRICE_GAP_REIMPORT_DAYS, 90)
        self._import([("NYS-1", GROWTH, "10", "20.00", "")],
                     held_days_ago=PRICE_GAP_REIMPORT_DAYS + 2)
        self._price(self.growth, "26.00", days_ago=1)  # 91 days later, 30% up
        v = value_position(self._position())
        self.assertEqual((v.source, v.value), (PRICE_IMPORTED, Decimal("200")))
        priced = _day_text(timezone.localdate() - timedelta(days=1))
        self.assertIn(f"the newer {priced} price 26.0000 is 30% from the imported one", v.note)
        self.assertIn("re-import to use it", v.note)
        self.assertNotIn("looks wrong", v.note)

    def test_gap_of_90_days_still_looks_wrong(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")],
                     held_days_ago=PRICE_GAP_REIMPORT_DAYS + 1)
        self._price(self.growth, "26.00", days_ago=1)  # exactly 90 days later
        self.assertIn("price looks wrong", value_position(self._position()).note)

    def test_absurd_ratio_formats_without_error(self):
        # The most extreme ratio the columns allow: a reference price of
        # 1e-18 against a unit price near 1e8 (a 28-digit percentage).
        self._import([("NYS-1", GROWTH, "999999999999", "", "0.000001")])
        self._price(self.growth, "99999999.9999", days_ago=1)
        v = value_position(self._position())
        self.assertEqual(v.source, PRICE_IMPORTED)
        self.assertIn("price looks wrong", v.note)

    def test_price_change_limit_boundary(self):
        self.assertEqual(PRICE_CHANGE_LIMIT, Decimal("0.25"))
        self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        for price, source in (("25.00", PRICE_REFRESHED), ("25.01", PRICE_IMPORTED),
                              ("15.00", PRICE_REFRESHED), ("14.99", PRICE_IMPORTED)):
            self._price(self.growth, price, days_ago=1)
            self.assertEqual(value_position(self._position()).source, source, price)

    def test_no_units_and_no_value_adds_no_units_note(self):
        """Only the "could not be valued" warning, not a units note too."""
        self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        AccountPosition.objects.filter(symbol=GROWTH_SLUG).update(
            quantity="", quantity_decimal=None, current_value="", current_value_decimal=None)
        self._price(self.growth, "21.00", days_ago=1)
        self.assertIsNone(value_position(self._position()).note)
        a = analyze_portfolio(self._portfolio([("NYS-1", GROWTH_SLUG)]))
        self.assertEqual(len(a["unvalued"]), 1)
        self.assertFalse(any("units couldn't be read" in w for w in a["warnings"]))

    def test_value_from_stored_price_carries_that_price_date(self):
        """A NYSaves row with no Unit Price was valued at the fund's stored
        price: its value is as of that price's date, and a newer price the
        same day as the import still revalues it."""
        self._price(self.growth, "20.00", days_ago=5)
        self._import([("NYS-1", GROWTH, "10", "", "")], held_days_ago=0)
        position = self._position()
        self.assertEqual(position.price_as_of, timezone.localdate() - timedelta(days=5))
        v = value_position(position)
        self.assertEqual((v.source, v.priced_as_of),
                         (PRICE_IMPORTED, timezone.localdate() - timedelta(days=5)))
        self._price(self.growth, "21.00", days_ago=0)
        v = value_position(self._position())
        self.assertEqual((v.source, v.value), (PRICE_REFRESHED, Decimal("210.00")))

    def test_row_with_its_own_unit_price_has_no_position_price_date(self):
        self._price(self.growth, "20.00", days_ago=5)
        self._import([("NYS-1", GROWTH, "10", "20.50", "")])
        self.assertIsNone(self._position().price_as_of)


class UndatedFeedPriceTests(RevalueTestCase):
    """A feed row without a price date stores no date and revalues nothing."""

    def test_undated_price_is_stored_without_a_date(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")], held_days_ago=1)
        feed = {GROWTH: (Decimal("19.00"), None)}
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            result = refresh_virtual_fund_prices("nysaves")
        self.growth.refresh_from_db()
        self.assertEqual(self.growth.unit_price, Decimal("19.00"))
        self.assertIsNone(self.growth.price_as_of)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["undated"], [GROWTH])
        # Still a retrieved price, so the cooldown starts.
        self.assertIsNotNone(FundProvider.objects.get(slug="nysaves").last_price_refresh)
        v = value_position(self._position())
        self.assertEqual((v.source, v.value), (PRICE_IMPORTED, Decimal("200")))

    def test_dashboard_refresh_says_undated_and_keeps_value(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")], held_days_ago=1)
        pf = self._portfolio([("NYS-1", GROWTH_SLUG)])
        self.client.force_login(self.user)
        feed = {GROWTH: (Decimal("19.00"), None)}
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            self.client.post(reverse("refresh_education_prices", args=[pf.id]))
        page = self.client.get(reverse("education_dashboard", args=[pf.id]))
        self.assertContains(page, "1 price(s) had no date, so they don&#x27;t revalue holdings.")
        self.assertContains(page, "$200.00")
        self.assertNotContains(page, "$190.00")
        funds = self.client.get(reverse("virtual_funds"))
        self.assertContains(funds, "no date")


class AnalysisRevalueTests(RevalueTestCase):
    def test_analysis_totals_and_dates_follow_refreshed_price(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        pf = self._portfolio([("NYS-1", GROWTH_SLUG)])
        self.assertEqual(analyze_portfolio(pf)["total_value"], Decimal("200.00"))
        self.assertIsNone(analyze_portfolio(pf)["priced_as_of"])

        self._price(self.growth, "24.005", days_ago=1)
        a = analyze_portfolio(pf)
        # 10 x 24.005 = 240.05 exactly; drift and totals use it.
        self.assertEqual(a["total_value"], Decimal("240.05"))
        self.assertEqual(a["invested_total"], Decimal("240.05"))
        self.assertFalse(a["priced_partly"])
        price_day = timezone.localdate() - timedelta(days=1)
        self.assertEqual(a["priced_as_of"], price_day)
        row = a["holdings_as_of"][0]
        self.assertEqual(row["priced_as_of"], price_day)
        self.assertFalse(row["priced_partly"])
        symbols = [s for c in a["category_details"] for s in c["symbols"]]
        self.assertTrue(symbols)
        self.assertTrue(all(s["price_source"] == PRICE_REFRESHED for s in symbols))
        self.assertTrue(all(s["priced_as_of"] == price_day for s in symbols))
        self.assertEqual(sum(c["subtotal"] for c in a["category_details"]), Decimal("240.05"))

    def test_fresh_price_does_not_clear_stale_holdings_flag(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")], held_days_ago=45)
        self._price(self.growth, "24.00", days_ago=1)
        a = analyze_portfolio(self._portfolio([("NYS-1", GROWTH_SLUG)]))
        self.assertEqual(a["total_value"], Decimal("240.00"))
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
        self.assertTrue(a["priced_partly"])
        by_ticker = {}
        for c in a["category_details"]:
            for s in c["symbols"]:
                by_ticker.setdefault(s["ticker"], set()).add(s["price_source"])
        self.assertEqual(by_ticker[GROWTH_SLUG], {PRICE_REFRESHED})
        self.assertEqual(by_ticker[bond.slug], {PRICE_IMPORTED})
        self.assertEqual(by_ticker["VTI"], {PRICE_IMPORTED})

    def test_projection_start_uses_revalued_total(self):
        self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        pf = self._portfolio([("NYS-1", GROWTH_SLUG)])
        self._price(self.growth, "24.00", days_ago=1)
        projection = calculate_education_projection(pf)
        self.assertTrue(projection["available"])
        self.assertEqual(projection["current_balance"], 240.0)
        self.assertEqual(projection["balances"][0], 240.0)

    def test_rebalance_trades_follow_refresh(self):
        """With a real 50/50 rule: balanced as imported; after Growth is
        repriced to 24 (240 vs 200), sell $20 of stocks and buy $20 of bonds."""
        self._import([("NYS-1", GROWTH, "10", "20.00", ""),
                      ("NYS-1", BOND, "4", "50.00", "")])
        rules = import_glidepath_rules(_csv(
            "gt-retire-age,lt-retire-age,Stocks,Bonds,"
            "Stocks:US Large-Cap,Bonds:US Investment Grade\n"
            "-100,100,50,50,50,50\n"))
        pf = self._portfolio([("NYS-1", GROWTH_SLUG), ("NYS-1", "bond-market-index")])
        pf.ruleset = rules
        pf.save()
        self.assertEqual(calculate_rebalance_recommendations(pf, 2.0)["recommendations"], [])

        self._price(self.growth, "24.00", days_ago=1)
        rb = calculate_rebalance_recommendations(pf, 2.0)
        trades = {(r["action"], r["category"]): r["amount"] for r in rb["recommendations"]}
        self.assertEqual(trades, {("Sell", "US Large-Cap"): 20.0,
                                  ("Buy", "US Investment Grade"): 20.0})
        self.assertTrue(rb["net_balanced"])

    def test_excluded_holding_warning_uses_revalued_value(self):
        """A fund in a member account that no portfolio includes is warned
        about at its revalued amount."""
        self._import([("NYS-1", GROWTH, "10", "20.00", ""),
                      ("NYS-1", BOND, "4", "50.00", "")])
        self._price(VirtualFund.objects.get(name=BOND), "55.00", days_ago=1)
        a = analyze_portfolio(self._portfolio([("NYS-1", GROWTH_SLUG)]))
        self.assertEqual(a["excluded_holdings"][0]["value"], Decimal("220.00"))
        self.assertTrue(any("bond-market-index ($220.00)" in w for w in a["warnings"]))

    def test_one_symbol_with_two_rows_shows_imported_and_older_date(self):
        """Two rows for one (account, symbol), one repriced and one not: the
        row reads as imported and carries the older date."""
        upload = self._import([("NYS-1", GROWTH, "10", "20.00", "")])
        AccountPosition.objects.create(
            upload=upload, virtual_fund=self.growth, account_number="NYS-1",
            account_name="Kid A", symbol=GROWTH_SLUG, description=GROWTH,
            quantity="n/a", last_price="20", current_value="100")
        self._price(self.growth, "22.00", days_ago=1)
        a = analyze_portfolio(self._portfolio([("NYS-1", GROWTH_SLUG)]))
        self.assertEqual(a["total_value"], Decimal("320.00"))  # 220 repriced + 100 imported
        [row] = [s for c in a["category_details"] for s in c["symbols"]]
        self.assertEqual(row["price_source"], PRICE_IMPORTED)
        self.assertEqual(row["priced_as_of"], timezone.localdate() - timedelta(days=10))
        self.assertTrue(a["holdings_as_of"][0]["priced_partly"])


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

    def test_mixed_total_says_some_holdings(self):
        self._import([("NYS-2", BOND, "4", "50.00", "")])
        PortfolioItem.objects.create(portfolio=self.pf, account_number="NYS-2",
                                     symbol="bond-market-index")
        self._price(self.growth, "22.00", days_ago=1)
        day = _day_text(timezone.localdate() - timedelta(days=1))
        self.assertContains(self._dashboard(), f"some holdings priced as of {day}")

    def test_modeling_page_shows_price_notes(self):
        self._price(self.growth, "200.00", days_ago=1)
        page = self.client.get(reverse("modeling"), {"portfolio": str(self.pf.id)})
        self.assertContains(page, "price looks wrong")
        self._price(self.growth, "21.00", days_ago=-1)
        page = self.client.get(reverse("modeling"), {"portfolio": str(self.pf.id)})
        self.assertContains(page, "after today")

    def test_imported_value_shows_holdings_date_as_price_date(self):
        held = timezone.localdate() - timedelta(days=10)
        page = self.client.get(reverse("portfolios"), {"portfolio": str(self.pf.id)})
        self.assertNotContains(page, "(refreshed price)")
        self.assertContains(
            page, f'<td class="px-6 py-3 text-gray-700">{held:%b} {held.day}, {held.year}</td>')


BOND_SLUG = "bond-market-index"


class PriceOverrideTests(RevalueTestCase):
    """An admin accepts a price that moved past PRICE_CHANGE_LIMIT (ADR-0014)."""

    def setUp(self):
        super().setUp()
        self.bond = VirtualFund.objects.get(slug=BOND_SLUG)
        self.admin = User.objects.create(username="rv-admin", email="rva@example.com",
                                         role=User.ROLE_ADMIN)
        # 10 units at 20.00 and 4 units at 50.00, held 10 days ago.
        self._import([("NYS-1", GROWTH, "10", "20.00", ""),
                      ("NYS-2", BOND, "4", "50.00", "")])

    def _refresh(self, prices, days_ago=1):
        day = timezone.localdate() - timedelta(days=days_ago)
        feed = {name: (Decimal(price), day) for name, price in prices.items()}
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            return refresh_virtual_fund_prices("nysaves")

    def _pending(self):
        return {e["fund"].slug: e for e in pending_price_changes(VirtualFund.objects.all())}

    def _accept_value(self, fund):
        fund.refresh_from_db()
        return f"{fund.id}|{fund.unit_price}|{fund.price_as_of.isoformat()}"

    def test_refusal_is_pending_with_both_prices(self):
        result = self._refresh({GROWTH: "30.00", BOND: "51.00"})
        self.assertEqual(result["over_limit"], [GROWTH])
        pending = self._pending()
        self.assertEqual(list(pending), [GROWTH_SLUG])
        entry = pending[GROWTH_SLUG]
        self.assertEqual((entry["price"], entry["reference"], entry["holdings"]),
                         (Decimal("30.00"), Decimal("20"), 1))
        self.assertEqual(entry["reference_day"], timezone.localdate() - timedelta(days=10))
        self.assertEqual(entry["price_as_of"], timezone.localdate() - timedelta(days=1))
        self.assertEqual(entry["percent"], "+50%")
        self.assertEqual(value_position(self._position()).value, Decimal("200"))

    def test_later_in_limit_refresh_clears_pending(self):
        self._refresh({GROWTH: "30.00"}, days_ago=2)
        result = self._refresh({GROWTH: "24.00"}, days_ago=1)
        self.assertEqual(result["over_limit"], [])
        self.assertEqual(self._pending(), {})
        self.assertEqual(value_position(self._position()).value, Decimal("240.00"))

    def test_later_out_of_limit_refresh_replaces_pending(self):
        self._refresh({GROWTH: "30.00"}, days_ago=2)
        self._refresh({GROWTH: "35.00"}, days_ago=1)
        entry = self._pending()[GROWTH_SLUG]
        self.assertEqual((entry["price"], entry["percent"]), (Decimal("35.00"), "+75%"))
        self.assertEqual(entry["price_as_of"], timezone.localdate() - timedelta(days=1))

    def test_falling_price_shows_negative_change(self):
        self._refresh({GROWTH: "10.00"})
        self.assertEqual(self._pending()[GROWTH_SLUG]["percent"], "-50%")

    def test_future_and_undated_prices_are_never_pending(self):
        self._refresh({GROWTH: "30.00"}, days_ago=-1)
        self.assertEqual(self._pending(), {})
        self.client.force_login(self.admin)
        self.client.post(reverse("accept_fund_prices"),
                         {"accept": [self._accept_value(self.growth)]})
        self.growth.refresh_from_db()
        self.assertIsNone(self.growth.accepted_unit_price)
        feed = {GROWTH: (Decimal("30.00"), None)}
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            self.assertEqual(refresh_virtual_fund_prices("nysaves")["over_limit"], [])

    def test_admin_accepts_selected_funds(self):
        self._refresh({GROWTH: "30.00", BOND: "80.00"})
        self.assertEqual(set(self._pending()), {GROWTH_SLUG, BOND_SLUG})
        self.client.force_login(self.admin)
        page = self.client.get(reverse("virtual_funds"))
        self.assertContains(page, "Price changes to accept")
        self.assertContains(page, "Accept selected prices")
        self.assertContains(page, f'value="{self._accept_value(self.growth)}"')

        response = self.client.post(reverse("accept_fund_prices"),
                                    {"accept": [self._accept_value(self.growth)]})
        self.assertRedirects(response, reverse("virtual_funds"),
                             fetch_redirect_response=False)
        self.growth.refresh_from_db()
        self.assertEqual(self.growth.accepted_unit_price, Decimal("30.00"))
        self.assertEqual(self.growth.accepted_price_as_of, self.growth.price_as_of)
        self.assertIsNotNone(self.growth.price_accepted_at)
        self.assertTrue(self.growth.price_accepted)
        # Holdings revalue through value_position; only the bond still waits.
        v = value_position(self._position())
        self.assertEqual((v.source, v.value), (PRICE_REFRESHED, Decimal("300.00")))
        self.assertEqual(set(self._pending()), {BOND_SLUG})
        a = analyze_portfolio(self._portfolio([("NYS-1", GROWTH_SLUG)]))
        self.assertEqual(a["total_value"], Decimal("300.00"))
        self.assertEqual(a["price_notes"], [])
        page = self.client.get(reverse("virtual_funds"))
        self.assertContains(page, f"Accepted 1 price(s): {GROWTH}.")
        self.assertContains(page, "(accepted by an admin)")

    def test_later_prices_follow_the_accepted_one(self):
        self._refresh({GROWTH: "30.00"}, days_ago=3)
        self.client.force_login(self.admin)
        self.client.post(reverse("accept_fund_prices"),
                         {"accept": [self._accept_value(self.growth)]})
        # Within 25% of the accepted 30.00, though 65% from the imported 20.00.
        self._refresh({GROWTH: "33.00"}, days_ago=1)
        self.assertEqual(value_position(self._position()).value, Decimal("330.00"))
        self.assertEqual(self._pending(), {})
        # Past 25% of the accepted price: refused and pending again.
        self._refresh({GROWTH: "45.00"}, days_ago=0)
        self.assertEqual(value_position(self._position()).source, PRICE_IMPORTED)
        self.assertIn(GROWTH_SLUG, self._pending())

    def test_accepted_price_does_not_cover_later_imports_or_older_prices(self):
        self._refresh({GROWTH: "30.00"}, days_ago=3)
        self.client.force_login(self.admin)
        self.client.post(reverse("accept_fund_prices"),
                         {"accept": [self._accept_value(self.growth)]})
        # _price saves the whole fund: reload it so the acceptance stays.
        self.growth.refresh_from_db()
        self.assertEqual(self.growth.accepted_unit_price, Decimal("30.00"))
        # A price dated before the accepted one doesn't use it, though it is
        # within 25% of it (and the holdings predate both).
        self._price(self.growth, "31.00", days_ago=5)
        self.assertEqual(value_position(self._position()).source, PRICE_IMPORTED)
        # A later price within 25% of the accepted one does (the control).
        self.growth.refresh_from_db()
        self._price(self.growth, "31.00", days_ago=1)
        self.assertEqual(value_position(self._position()).source, PRICE_REFRESHED)
        # Holdings imported after the accepted price check their own price:
        # 30.00 is 40% below the imported 50.00 and equal to the accepted one.
        upload = self._import([("NYS-1", GROWTH, "10", "50.00", "")], held_days_ago=2)
        self.growth.refresh_from_db()
        self._price(self.growth, "30.00", days_ago=1)
        self.growth.refresh_from_db()
        self.assertEqual(self.growth.accepted_unit_price, Decimal("30.00"))
        position = (AccountPosition.objects.select_related("upload", "virtual_fund")
                    .get(upload=upload, symbol=GROWTH_SLUG))
        self.assertEqual(value_position(position).source, PRICE_IMPORTED)

    def test_stale_posted_value_is_refused(self):
        self._refresh({GROWTH: "30.00"}, days_ago=2)
        shown = self._accept_value(self.growth)
        self._refresh({GROWTH: "35.00"}, days_ago=1)  # a refresh after the page loaded
        self.client.force_login(self.admin)
        self.client.post(reverse("accept_fund_prices"), {"accept": [shown]})
        self.growth.refresh_from_db()
        self.assertIsNone(self.growth.accepted_unit_price)
        self.assertIsNone(self.growth.price_accepted_at)
        page = self.client.get(reverse("virtual_funds"))
        self.assertContains(page, "1 price(s) weren&#x27;t accepted: the price changed")
        # The shown price with another date is refused too.
        self.growth.refresh_from_db()
        older = (self.growth.price_as_of - timedelta(days=1)).isoformat()
        self.client.post(reverse("accept_fund_prices"),
                         {"accept": [f"{self.growth.id}|{self.growth.unit_price}|{older}"]})
        self.growth.refresh_from_db()
        self.assertIsNone(self.growth.accepted_unit_price)
        # Malformed values are refused the same way, never a 500, also with
        # a valid date.
        day = self.growth.price_as_of.isoformat()
        for bad in ("x", f"{self.growth.id}|sNaN|x",
                    f"not-a-uuid|30|{day}",
                    *(f"{self.growth.id}|{price}|{day}"
                      for price in ("NaN", "sNaN", "Infinity", "-Infinity", "0", "-5"))):
            response = self.client.post(reverse("accept_fund_prices"), {"accept": [bad]})
            self.assertEqual(response.status_code, 302, bad)
        self.growth.refresh_from_db()
        self.assertIsNone(self.growth.accepted_unit_price)

    def test_zero_stored_price_is_not_accepted(self):
        self._price(self.growth, "0", days_ago=1)
        self.client.force_login(self.admin)
        self.client.post(reverse("accept_fund_prices"),
                         {"accept": [self._accept_value(self.growth)]})
        self.growth.refresh_from_db()
        self.assertIsNone(self.growth.accepted_unit_price)
        self.assertContains(self.client.get(reverse("virtual_funds")),
                            "1 price(s) weren&#x27;t accepted")

    def test_non_admin_post_is_forbidden(self):
        self._refresh({GROWTH: "30.00"})
        self.client.force_login(self.user)
        response = self.client.post(reverse("accept_fund_prices"),
                                    {"accept": [self._accept_value(self.growth)]})
        self.assertEqual(response.status_code, 403)
        self.growth.refresh_from_db()
        self.assertIsNone(self.growth.accepted_unit_price)

    def test_get_changes_nothing(self):
        self._refresh({GROWTH: "30.00"})
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accept_fund_prices"),
                                   {"accept": [self._accept_value(self.growth)]})
        self.assertEqual(response.status_code, 405)
        self.client.get(reverse("virtual_funds"))
        self.growth.refresh_from_db()
        self.assertIsNone(self.growth.accepted_unit_price)

    def test_owner_dashboard_refresh_says_waiting_for_admin(self):
        pf = self._portfolio([("NYS-1", GROWTH_SLUG)])
        self.client.force_login(self.user)
        day = timezone.localdate() - timedelta(days=1)
        feed = {GROWTH: (Decimal("30.00"), day)}
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            self.client.post(reverse("refresh_education_prices", args=[pf.id]))
        page = self.client.get(reverse("education_dashboard", args=[pf.id]))
        self.assertContains(page, "A price change over 25% for your holdings is waiting "
                                  "for an admin to accept it.")
        self.assertContains(page, "an admin can accept it on the Virtual Funds page")
        self.assertNotContains(page, "Accept selected prices")
        self.assertNotContains(page, "aren&#x27;t used yet")

    def test_owner_gets_no_notice_for_funds_only_others_hold(self):
        """The pending list comes from every user's holdings: an owner who
        doesn't hold the waiting fund hears nothing about it."""
        other = User.objects.create(username="rv-other", email="rvo@example.com")
        text = ("Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
                f"NYS-9,Kid B,{BOND},4,50.00,\n")
        upload = parse_nysaves_csv(_csv(text), other, "n.csv")["upload"]
        AccountUpload.objects.filter(pk=upload.pk).update(as_of=_days_ago(10))
        year = current_calendar_year()
        pf = Portfolio.objects.create(
            user=other, name="other", account_type="education", year_born=year - 8,
            enrollment_age=18, retirement_age=65, annual_withdrawal=Decimal("1000"),
            return_assumption=Decimal("5"))
        PortfolioItem.objects.create(portfolio=pf, account_number="NYS-9", symbol=BOND_SLUG)
        self.client.force_login(other)
        day = timezone.localdate() - timedelta(days=1)
        feed = {GROWTH: (Decimal("30.00"), day), BOND: (Decimal("51.00"), day)}
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            self.client.post(reverse("refresh_education_prices", args=[pf.id]))
        page = self.client.get(reverse("education_dashboard", args=[pf.id]))
        self.assertContains(page, "updated 2 of 2 scraped fund(s).")
        self.assertNotContains(page, "waiting for an admin")
        self.assertNotContains(page, GROWTH)

    def test_owner_within_limit_gets_no_notice_when_others_refuse(self):
        """Another holder (self.user, 20.00 ten days ago) refuses 30.00, but the
        owner's own holding (29.50 two days ago) uses it: no notice."""
        owner = User.objects.create(username="rv-owner", email="rvw@example.com")
        text = ("Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
                f"NYS-7,Kid C,{GROWTH},10,29.50,\n")
        upload = parse_nysaves_csv(_csv(text), owner, "n.csv")["upload"]
        AccountUpload.objects.filter(pk=upload.pk).update(as_of=_days_ago(2))
        year = current_calendar_year()
        pf = Portfolio.objects.create(
            user=owner, name="own", account_type="education", year_born=year - 8,
            enrollment_age=18, retirement_age=65, annual_withdrawal=Decimal("1000"),
            return_assumption=Decimal("5"))
        PortfolioItem.objects.create(portfolio=pf, account_number="NYS-7", symbol=GROWTH_SLUG)
        self.client.force_login(owner)
        day = timezone.localdate() - timedelta(days=1)
        feed = {GROWTH: (Decimal("30.00"), day)}
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            self.client.post(reverse("refresh_education_prices", args=[pf.id]))
        self.assertIn(GROWTH_SLUG, self._pending())  # self.user's holding refuses it
        page = self.client.get(reverse("education_dashboard", args=[pf.id]))
        self.assertContains(page, "updated 1 of 1 scraped fund(s).")
        self.assertNotContains(page, "waiting for an admin")
        self.assertContains(page, "$300.00")

    def test_accepted_marker_is_for_admins_only(self):
        self._refresh({GROWTH: "30.00"})
        self.client.force_login(self.admin)
        self.client.post(reverse("accept_fund_prices"),
                         {"accept": [self._accept_value(self.growth)]})
        self.assertContains(self.client.get(reverse("virtual_funds")),
                            "(accepted by an admin)")
        self.client.force_login(self.user)
        self.assertNotContains(self.client.get(reverse("virtual_funds")),
                               "(accepted by an admin)")

    def test_non_admin_virtual_funds_page_shows_no_pending_details(self):
        self._refresh({GROWTH: "30.00"})
        viewer = User.objects.create(username="rv-viewer", email="rvv@example.com")
        for user in (viewer, self.user):
            self.client.force_login(user)
            page = self.client.get(reverse("virtual_funds"))
            self.assertEqual(page.status_code, 200)
            self.assertEqual([e["pending"] for e in page.context["providers"]],
                             [[] for _ in page.context["providers"]])
            for text in ("Price changes to accept", "Accept selected prices",
                         'name="accept"', "+50%", "20.0000", "Imported Price"):
                self.assertNotContains(page, text)

    def test_admin_refresh_says_where_to_accept(self):
        self.client.force_login(self.admin)
        provider = FundProvider.objects.get(slug="nysaves")
        day = timezone.localdate() - timedelta(days=1)
        feed = {GROWTH: (Decimal("30.00"), day)}
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            self.client.post(reverse("refresh_provider_prices", args=[provider.id]))
        page = self.client.get(reverse("virtual_funds"))
        self.assertContains(page, "accept them under &quot;Price changes to accept&quot;")

    def test_command_output_names_pending_funds(self):
        from django.core.management import call_command
        day = timezone.localdate() - timedelta(days=1)
        feed = {GROWTH: (Decimal("30.00"), day)}
        out = io.StringIO()
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            call_command("refresh_fund_prices", "--provider", "nysaves", stdout=out)
        self.assertIn("1 price(s) moved more than 25% from holdings' imported prices and "
                      "aren't used until an admin accepts them on the Virtual Funds page: "
                      + GROWTH, out.getvalue())

    def test_logs_carry_ids_only(self):
        with self.assertLogs("glidepath_app.scraper_service", "WARNING") as logs:
            self._refresh({GROWTH: "30.00"})
        text = "\n".join(logs.output)
        self.assertIn(str(self.growth.id), text)
        self.assertNotIn(GROWTH, text)
        self.client.force_login(self.admin)
        with self.assertLogs("glidepath_app.views", "INFO") as logs:
            self.client.post(reverse("accept_fund_prices"),
                             {"accept": [self._accept_value(self.growth)]})
        text = "\n".join(logs.output)
        self.assertIn(str(self.admin.pk), text)
        self.assertIn(str(self.growth.id), text)
        for name in (GROWTH, "rv-admin", "rva@example.com", "NYS-1"):
            self.assertNotIn(name, text)

    # Revoking an acceptance (#199).

    def _accept_growth(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("accept_fund_prices"),
                         {"accept": [self._accept_value(self.growth)]})
        self.growth.refresh_from_db()
        self.assertEqual(self.growth.accepted_unit_price, Decimal("30.00"))

    def _revoke_value(self, fund):
        fund.refresh_from_db()
        return f"{fund.id}|{fund.accepted_unit_price}|{fund.accepted_price_as_of.isoformat()}"

    def test_revoke_clears_acceptance_and_holdings_refuse_again(self):
        self._refresh({GROWTH: "30.00"})
        self._accept_growth()
        self.assertEqual(value_position(self._position()).source, PRICE_REFRESHED)
        self.assertEqual(self._pending(), {})
        page = self.client.get(reverse("virtual_funds"))
        self.assertContains(page, "Accepted prices")
        self.assertContains(page, f'value="{self._revoke_value(self.growth)}"')

        response = self.client.post(reverse("revoke_fund_prices"),
                                    {"revoke": [self._revoke_value(self.growth)]})
        self.assertRedirects(response, reverse("virtual_funds"),
                             fetch_redirect_response=False)
        self.growth.refresh_from_db()
        self.assertIsNone(self.growth.accepted_unit_price)
        self.assertIsNone(self.growth.accepted_price_as_of)
        self.assertIsNone(self.growth.price_accepted_at)
        self.assertFalse(self.growth.price_accepted)
        # The 25% check against the imported 20.00 applies again.
        v = value_position(self._position())
        self.assertEqual((v.source, v.value), (PRICE_IMPORTED, Decimal("200")))
        self.assertEqual(list(self._pending()), [GROWTH_SLUG])
        page = self.client.get(reverse("virtual_funds"))
        self.assertContains(page, f"Revoked 1 accepted price(s): {GROWTH}.")
        self.assertContains(page, "Price changes to accept")
        self.assertNotContains(page, "Accepted prices")
        self.assertNotContains(page, "(accepted by an admin)")

    def test_revoke_also_drops_later_prices_that_followed_it(self):
        self._refresh({GROWTH: "30.00"}, days_ago=3)
        self._accept_growth()
        self._refresh({GROWTH: "33.00"}, days_ago=1)  # follows the accepted 30.00
        self.assertEqual(value_position(self._position()).value, Decimal("330.00"))
        self.client.post(reverse("revoke_fund_prices"),
                         {"revoke": [self._revoke_value(self.growth)]})
        self.assertEqual(value_position(self._position()).source, PRICE_IMPORTED)
        self.assertEqual(self._pending()[GROWTH_SLUG]["price"], Decimal("33.00"))

    def test_re_accept_after_revoke(self):
        self._refresh({GROWTH: "30.00"})
        self._accept_growth()
        self.client.post(reverse("revoke_fund_prices"),
                         {"revoke": [self._revoke_value(self.growth)]})
        self.growth.refresh_from_db()
        self.assertIsNone(self.growth.accepted_unit_price)
        self._accept_growth()
        self.assertTrue(self.growth.price_accepted)
        self.assertEqual(value_position(self._position()).source, PRICE_REFRESHED)

    def test_stale_revoke_is_refused(self):
        """A page showing an acceptance that was since replaced revokes nothing."""
        self._refresh({GROWTH: "30.00"}, days_ago=3)
        self._accept_growth()
        shown = self._revoke_value(self.growth)
        self._refresh({GROWTH: "40.00"}, days_ago=1)  # 33% past 30.00: pending
        self.client.post(reverse("accept_fund_prices"),
                         {"accept": [self._accept_value(self.growth)]})
        self.growth.refresh_from_db()
        self.assertEqual(self.growth.accepted_unit_price, Decimal("40.00"))
        self.client.post(reverse("revoke_fund_prices"), {"revoke": [shown]})
        self.growth.refresh_from_db()
        self.assertEqual(self.growth.accepted_unit_price, Decimal("40.00"))
        self.assertIsNotNone(self.growth.price_accepted_at)
        page = self.client.get(reverse("virtual_funds"))
        self.assertContains(page, "1 acceptance(s) weren&#x27;t revoked: the accepted "
                                  "price changed")
        # The accepted price with another date is refused too.
        older = (self.growth.accepted_price_as_of - timedelta(days=1)).isoformat()
        self.client.post(reverse("revoke_fund_prices"),
                         {"revoke": [f"{self.growth.id}|40.00|{older}"]})
        self.growth.refresh_from_db()
        self.assertEqual(self.growth.accepted_unit_price, Decimal("40.00"))

    def test_revoke_with_a_corrected_same_day_price_is_refused(self):
        """A page loaded before the feed corrected a price on the same date (and
        an admin accepted the correction) doesn't revoke the new acceptance."""
        self._refresh({GROWTH: "30.00"}, days_ago=3)
        self._accept_growth()
        shown = self._revoke_value(self.growth)
        self._refresh({GROWTH: "40.00"}, days_ago=3)
        self.growth.refresh_from_db()
        self.client.post(reverse("accept_fund_prices"),
                         {"accept": [self._accept_value(self.growth)]})
        self.growth.refresh_from_db()
        self.assertEqual(self.growth.accepted_unit_price, Decimal("40.00"))
        self.assertIn(f"|{self.growth.accepted_price_as_of.isoformat()}", shown)
        self.client.post(reverse("revoke_fund_prices"), {"revoke": [shown]})
        self.growth.refresh_from_db()
        self.assertEqual(self.growth.accepted_unit_price, Decimal("40.00"))

    def test_mixed_revoke_shows_no_nothing_to_revoke_message(self):
        self._refresh({GROWTH: "30.00"})
        self._accept_growth()
        value = self._revoke_value(self.growth)
        self.client.post(reverse("revoke_fund_prices"), {"revoke": [value, value]})
        page = self.client.get(reverse("virtual_funds"))
        self.assertContains(page, "Revoked 1 accepted price(s)")
        self.assertNotContains(page, "There was no accepted price to revoke.")

    def test_malformed_revoke_values_never_500(self):
        self._refresh({GROWTH: "30.00"})
        self._accept_growth()
        day = self.growth.accepted_price_as_of.isoformat()
        for bad in ("x", "", f"{self.growth.id}|30|", f"{self.growth.id}|sNaN|x",
                    f"not-a-uuid|30|{day}", f"{self.growth.id}|30|{day}|extra",
                    f"{self.growth.id}|1e100|{day}",
                    *(f"{self.growth.id}|{price}|{day}"
                      for price in ("NaN", "sNaN", "Infinity", "-Infinity", "0", "-30"))):
            response = self.client.post(reverse("revoke_fund_prices"), {"revoke": [bad]})
            self.assertEqual(response.status_code, 302, bad)
        self.growth.refresh_from_db()
        self.assertEqual(self.growth.accepted_unit_price, Decimal("30.00"))
        self.assertIsNotNone(self.growth.price_accepted_at)
        # No value at all says there was nothing to revoke.
        self.client.post(reverse("revoke_fund_prices"))
        self.assertContains(self.client.get(reverse("virtual_funds")),
                            "There was no accepted price to revoke.")

    def test_revoke_without_acceptance_is_harmless(self):
        self._refresh({GROWTH: "30.00"})
        self.client.force_login(self.admin)
        self.growth.refresh_from_db()
        value = f"{self.growth.id}|30.00|{self.growth.price_as_of.isoformat()}"
        with self.assertNoLogs("glidepath_app.views", "INFO"):
            response = self.client.post(reverse("revoke_fund_prices"), {"revoke": [value]})
        self.assertEqual(response.status_code, 302)
        page = self.client.get(reverse("virtual_funds"))
        self.assertContains(page, "There was no accepted price to revoke.")
        self.assertNotContains(page, "weren&#x27;t revoked")
        self.assertIn(GROWTH_SLUG, self._pending())

    def test_non_admin_revoke_is_forbidden(self):
        self._refresh({GROWTH: "30.00"})
        self._accept_growth()
        value = self._revoke_value(self.growth)
        self.client.force_login(self.user)
        response = self.client.post(reverse("revoke_fund_prices"), {"revoke": [value]})
        self.assertEqual(response.status_code, 403)
        self.growth.refresh_from_db()
        self.assertEqual(self.growth.accepted_unit_price, Decimal("30.00"))

    def test_revoke_get_is_not_allowed(self):
        self._refresh({GROWTH: "30.00"})
        self._accept_growth()
        response = self.client.get(reverse("revoke_fund_prices"),
                                   {"revoke": [self._revoke_value(self.growth)]})
        self.assertEqual(response.status_code, 405)
        self.growth.refresh_from_db()
        self.assertEqual(self.growth.accepted_unit_price, Decimal("30.00"))

    def test_revoke_requires_csrf(self):
        from django.test import Client
        self._refresh({GROWTH: "30.00"})
        self._accept_growth()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        response = client.post(reverse("revoke_fund_prices"),
                               {"revoke": [self._revoke_value(self.growth)]})
        self.assertEqual(response.status_code, 403)
        self.growth.refresh_from_db()
        self.assertEqual(self.growth.accepted_unit_price, Decimal("30.00"))

    def test_acceptance_details_are_for_admins_only(self):
        self._refresh({GROWTH: "30.00"})
        self._accept_growth()
        page = self.client.get(reverse("virtual_funds"))
        self.assertContains(page, "Accepted prices")
        self.assertContains(page, self.growth.accepted_price_as_of.strftime("%b"))
        self.assertContains(page, " ET</td>")
        self.assertContains(page, 'name="revoke"')
        self.assertContains(page, "data-confirm=")
        self.assertContains(page, "form[data-confirm]")  # the script that asks
        self.assertNotRegex(page.content.decode(), r"<form[^>]*\son[a-z]+=[^>]*revoke")
        viewer = User.objects.create(username="rv-viewer", email="rvv@example.com")
        for user in (viewer, self.user):
            self.client.force_login(user)
            page = self.client.get(reverse("virtual_funds"))
            self.assertEqual(page.status_code, 200)
            self.assertEqual([e["accepted"] for e in page.context["providers"]],
                             [[] for _ in page.context["providers"]])
            for text in ("Accepted prices", 'name="revoke"', "Accepted Price", "Revoke",
                         "(accepted by an admin)"):
                self.assertNotContains(page, text)

    def test_revoke_log_carries_ids_only(self):
        self._refresh({GROWTH: "30.00"})
        self._accept_growth()
        with self.assertLogs("glidepath_app.views", "INFO") as logs:
            self.client.post(reverse("revoke_fund_prices"),
                             {"revoke": [self._revoke_value(self.growth)]})
        text = "\n".join(logs.output)
        self.assertIn("revoked", text)
        self.assertIn(str(self.admin.pk), text)
        self.assertIn(str(self.growth.id), text)
        for name in (GROWTH, "rv-admin", "rva@example.com", "NYS-1"):
            self.assertNotIn(name, text)
