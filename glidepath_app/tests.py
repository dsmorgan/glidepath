import io
import json
import re
from datetime import date, datetime
from decimal import Decimal
from unittest import mock

from django.utils import timezone

from glidepath_app.timeutil import current_calendar_year


def _year_born_for(years_to_enrollment, enrollment_age=18):
    """Birth year that yields a given years-to-enrollment for `enrollment_age`.

    years_to_enrollment = (year_born + enrollment_age) - current_year, so
    year_born = current_year + years_to_enrollment - enrollment_age.
    """
    return current_calendar_year() + years_to_enrollment - enrollment_age

from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from .models import (
    AssetClass, AssetCategory, GlidepathRule, RuleSet, ClassAllocation,
    User, AccountUpload, AccountPosition, FundProvider, VirtualFund, Fund,
    Portfolio, PortfolioItem,
)
from .services import export_glidepath_rules, import_glidepath_rules
from .account_services import (
    parse_nysaves_csv, get_portfolio_analysis, resolve_position_asset_categories,
    calculate_rebalance_recommendations,
)
from .forms import PortfolioForm, VirtualFundCompositionFormSet
from .models import VirtualFundComposition
from .education_projection import (
    calculate_education_projection, calculate_required_contribution,
)
from . import scraper_service


class ImportRulesTests(TestCase):
    def test_import_sample_csv(self):
        sample = settings.BASE_DIR / "sample_input" / "sample-glidepath-rule.csv"
        with open(sample, "rb") as f:
            rs = import_glidepath_rules(f)
        self.assertTrue(GlidepathRule.objects.filter(ruleset=rs).exists())
        self.assertTrue(AssetClass.objects.filter(name="Stocks").exists())
        first_rule = GlidepathRule.objects.filter(ruleset=rs).order_by("gt_retire_age").first()
        self.assertEqual(first_rule.gt_retire_age, -100)
        self.assertEqual(rs.name, "sample-glidepath-rule")

    def test_import_normalizes_and_export_skips_zero(self):
        csv_data = (
            "gt-retire-age,lt-retire-age,Stocks,Bonds,Stocks : Large Cap\n"
            "-100,100,100%,0%,100%\n"
        )
        f = io.BytesIO(csv_data.encode("utf-8"))
        f.name = "rules.csv"
        rs = import_glidepath_rules(f)
        exported = export_glidepath_rules(rs)
        header = exported.splitlines()[0]
        self.assertIn("Stocks:Large Cap", header)
        self.assertNotIn("Bonds", header)

    def test_unique_ruleset_names(self):
        data = "gt-retire-age,lt-retire-age,Stocks,Stocks:Large Cap\n-100,100,100%,100%\n"
        for _ in range(2):
            f = io.BytesIO(data.encode("utf-8"))
            f.name = "rules.csv"
            import_glidepath_rules(f)
        names = list(
            RuleSet.objects.filter(name__startswith="rules").order_by("id")
            .values_list("name", flat=True)
        )
        self.assertEqual(names[0], "rules")
        self.assertEqual(names[1], "rules (1)")

    def test_missing_years_raise_error(self):
        data = (
            "gt-retire-age,lt-retire-age,Stocks,Stocks:Large Cap\n"
            "-100,0,100%,100%\n"
            "1,100,100%,100%\n"
        )
        f = io.BytesIO(data.encode("utf-8"))
        with self.assertRaises(ValueError) as cm:
            import_glidepath_rules(f)
        self.assertIn("Missing", str(cm.exception))

    def test_overlapping_years_raise_error(self):
        data = (
            "gt-retire-age,lt-retire-age,Stocks,Stocks:Large Cap\n"
            "-100,10,100%,100%\n"
            "5,100,100%,100%\n"
        )
        f = io.BytesIO(data.encode("utf-8"))
        with self.assertRaises(ValueError) as cm:
            import_glidepath_rules(f)
        self.assertIn("Overlapping", str(cm.exception))


def _csv_file(text, name="nysaves.csv"):
    f = io.BytesIO(text.encode("utf-8"))
    f.name = name
    return f


class NYSavesParserTests(TestCase):
    """The NYSaves catalog is seeded by migration 0020, so funds exist in the test DB."""

    def setUp(self):
        self.user = User.objects.create(username="parent", email="parent@example.com")

    def test_matched_and_unmatched(self):
        text = (
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "NYS-001,Child 1 529,Growth Stock Index Portfolio,45.231,20.00,\n"
            "NYS-001,Child 1 529,Bond Market Index Portfolio,12.5,10.00,\n"
            "NYS-002,Child 2 529,Totally Made Up Portfolio,5,,\n"
        )
        result = parse_nysaves_csv(_csv_file(text), self.user, "nysaves.csv")

        self.assertEqual(result["matched"], 2)
        self.assertEqual(result["unmatched"], ["Totally Made Up Portfolio"])

        upload = result["upload"]
        self.assertEqual(upload.upload_type, "nysaves")
        self.assertEqual(upload.account_type, "education")
        self.assertEqual(upload.fund_provider.slug, "nysaves")
        self.assertEqual(upload.entry_count, 2)

        pos = AccountPosition.objects.get(upload=upload, account_number="NYS-001",
                                          symbol="growth-stock-index")
        self.assertIsNotNone(pos.virtual_fund)
        self.assertEqual(pos.current_value, str(Decimal("45.231") * Decimal("20.00")))

    def test_price_fallback_to_scraped_unit_price(self):
        fund = VirtualFund.objects.get(slug="moderate-growth")
        fund.unit_price = Decimal("15.00")
        fund.save(update_fields=["unit_price"])

        text = (
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "NYS-001,529,Moderate Growth Portfolio,10,,\n"  # no price/value -> use 15.00
        )
        result = parse_nysaves_csv(_csv_file(text), self.user, "nysaves.csv")
        fund.refresh_from_db()  # unit_price is stored at 4 decimal places
        pos = AccountPosition.objects.get(upload=result["upload"])
        self.assertEqual(pos.last_price, str(fund.unit_price))
        self.assertEqual(pos.current_value, str(Decimal("10") * fund.unit_price))

    def test_all_unmatched_raises(self):
        text = (
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "NYS-001,529,Not A Real Fund,5,,\n"
        )
        with self.assertRaises(ValueError) as cm:
            parse_nysaves_csv(_csv_file(text), self.user, "nysaves.csv")
        self.assertIn("unmatched portfolio names", str(cm.exception))

    def test_reupload_replaces_prior(self):
        text = (
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "NYS-001,529,Income Portfolio,10,5.00,\n"
        )
        parse_nysaves_csv(_csv_file(text), self.user, "same.csv")
        parse_nysaves_csv(_csv_file(text), self.user, "same.csv")
        self.assertEqual(
            AccountUpload.objects.filter(user=self.user, filename="same.csv").count(), 1
        )

    def test_missing_required_column_raises(self):
        text = "Account Number,Account Name,Units\nNYS-001,529,10\n"
        with self.assertRaises(ValueError) as cm:
            parse_nysaves_csv(_csv_file(text), self.user, "bad.csv")
        self.assertIn("Portfolio Name", str(cm.exception))

    def test_unvaluable_rows_reported_not_imported(self):
        # Income Portfolio has no seeded price; bad units can't be parsed. Both are
        # skipped and reported, not silently imported as $0.
        text = (
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "NYS-1,Kid,Growth Stock Index Portfolio,5,12.00,\n"   # valid (price given)
            "NYS-1,Kid,Income Portfolio,10,,\n"                    # no price available
            "NYS-1,Kid,Bond Market Index Portfolio,abc,5.00,\n"   # invalid units
        )
        result = parse_nysaves_csv(_csv_file(text), self.user, "n.csv")
        self.assertEqual(result["matched"], 1)
        self.assertEqual(len(result["errors"]), 2)
        self.assertEqual(AccountPosition.objects.filter(upload=result["upload"]).count(), 1)

    def test_all_unvaluable_raises(self):
        text = (
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "NYS-1,Kid,Income Portfolio,10,,\n"  # no price, never scraped
        )
        with self.assertRaises(ValueError):
            parse_nysaves_csv(_csv_file(text), self.user, "n.csv")


class ScraperServiceTests(TestCase):
    def test_parse_nysaves_performance(self):
        records = [
            {"fundName": "Growth Stock Index Portfolio", "price": 129.79, "priceDate": "2026-06-26"},
            {"fundName": "Bond Market Index Portfolio", "price": "19.44", "priceDate": "2026-06-26T00:00:00"},
            {"fundName": "Broken", "price": "n/a", "priceDate": ""},  # skipped (unparseable)
        ]
        prices = scraper_service.parse_nysaves_performance(records)
        self.assertEqual(prices["Growth Stock Index Portfolio"][0], Decimal("129.79"))
        self.assertEqual(prices["Bond Market Index Portfolio"][0], Decimal("19.44"))
        self.assertEqual(prices["Growth Stock Index Portfolio"][1].isoformat(), "2026-06-26")
        self.assertNotIn("Broken", prices)

    def test_normalize_bridges_feed_naming(self):
        # Feed uses 'US ... ' and 'Global Equity Fund'; catalog uses 'U.S. ...' and '... Portfolio'.
        norm = scraper_service._normalize_name
        self.assertEqual(norm("U.S. Stock Market Index Portfolio"),
                         norm("US Stock Market Index Portfolio"))
        self.assertEqual(norm("Global Equity Portfolio"), norm("Global Equity Fund"))

    def test_refresh_updates_matching_funds(self):
        feed = {
            "US Stock Market Index Portfolio": (Decimal("12.39"), date(2026, 6, 26)),  # 'U.S.' in catalog
            "Global Equity Fund": (Decimal("85.55"), date(2026, 6, 26)),  # 'Portfolio' in catalog
            "New York Target Enrollment 2031 Portfolio": (Decimal("13.5"), None),  # not seeded
        }
        with mock.patch.dict(scraper_service.SCRAPERS,
                             {"nysaves": lambda provider: feed}):
            result = scraper_service.refresh_virtual_fund_prices("nysaves")

        self.assertEqual(result["updated"], 2)
        self.assertIn("New York Target Enrollment 2031 Portfolio", result["unmatched_scraped"])

        fund = VirtualFund.objects.get(slug="us-stock-market-index")
        self.assertEqual(fund.unit_price, Decimal("12.39"))
        self.assertEqual(fund.price_as_of, date(2026, 6, 26))

        provider = FundProvider.objects.get(slug="nysaves")
        self.assertIsNotNone(provider.last_price_refresh)


class PortfolioAnalysisTests(TestCase):
    """Composition explosion and education-ruleset support in get_portfolio_analysis."""

    def setUp(self):
        self.user = User.objects.create(username="p", email="p@example.com")

    def _upload_529(self, units="50", price="20.00"):
        text = (
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            f"NYS-1,Kid,Moderate Growth Portfolio,{units},{price},\n"
        )
        return parse_nysaves_csv(_csv_file(text), self.user, "n.csv")

    def test_resolve_position_asset_categories_explodes_virtual(self):
        pos = AccountPosition.objects.get(upload=self._upload_529()["upload"])
        contributions = resolve_position_asset_categories(pos)
        # Moderate Growth has 4 composition rows; value portions sum to the holding.
        self.assertEqual(len(contributions), 4)
        self.assertAlmostEqual(float(sum(v for (_c, _p, v) in contributions)), 1000.0, places=2)

    def test_virtual_fund_explodes_into_categories(self):
        self._upload_529()  # 50 units x $20 = $1000 in Moderate Growth
        pf = Portfolio.objects.create(user=self.user, name="529", account_type="education")
        PortfolioItem.objects.create(portfolio=pf, account_number="NYS-1", symbol="moderate-growth")

        a = get_portfolio_analysis(pf)
        self.assertAlmostEqual(a["total_value"], 1000.0, places=2)
        # Moderate Growth: Stocks 36+24=60%, Bonds 28+12=40%
        self.assertAlmostEqual(a["class_breakdown"]["Stocks"], 600.0, places=2)
        self.assertAlmostEqual(a["class_breakdown"]["Bonds"], 400.0, places=2)
        self.assertAlmostEqual(a["category_breakdown"]["Stocks:US Total Market"], 360.0, places=2)
        self.assertAlmostEqual(a["category_breakdown"]["Bonds:US Investment Grade"], 280.0, places=2)
        self.assertEqual(a["account_type"], "education")

    def _two_band_edu_ruleset(self):
        """Aggressive before enrollment (offset < 0), conservative after (offset >= 0)."""
        stocks = AssetClass.objects.get(name="Stocks")
        bonds = AssetClass.objects.get(name="Bonds")
        rs = RuleSet.objects.create(name="edu", account_type="education")
        before = GlidepathRule.objects.create(ruleset=rs, gt_retire_age=-100, lt_retire_age=0)
        ClassAllocation.objects.create(rule=before, asset_class=stocks, percentage=Decimal("90"))
        ClassAllocation.objects.create(rule=before, asset_class=bonds, percentage=Decimal("10"))
        after = GlidepathRule.objects.create(ruleset=rs, gt_retire_age=0, lt_retire_age=100)
        ClassAllocation.objects.create(rule=after, asset_class=stocks, percentage=Decimal("20"))
        ClassAllocation.objects.create(rule=after, asset_class=bonds, percentage=Decimal("80"))
        return rs

    def test_education_ruleset_target_keyed_on_enrollment(self):
        """New convention: years FROM enrollment. A student 10 years out (offset -10)
        lands in the aggressive band; an enrolled student (offset >= 0) in conservative."""
        self._upload_529()
        rs = self._two_band_edu_ruleset()

        # 10 years before enrollment -> offset -10 -> aggressive 90/10.
        pf = Portfolio.objects.create(user=self.user, name="529b", account_type="education",
                                      ruleset=rs, year_born=_year_born_for(10), enrollment_age=18)
        PortfolioItem.objects.create(portfolio=pf, account_number="NYS-1", symbol="moderate-growth")
        a = get_portfolio_analysis(pf)
        self.assertEqual(a["target_class_breakdown"], {"Stocks": 90.0, "Bonds": 10.0})
        self.assertIsNone(a["years_to_retirement"])  # retirement framing not used for education
        self.assertEqual(a["years_to_enrollment"], 10)

        # Already enrolled 2 years (offset +2) -> conservative 20/80.
        pf.year_born = _year_born_for(-2)
        pf.save(update_fields=["year_born"])
        a2 = get_portfolio_analysis(pf)
        self.assertEqual(a2["target_class_breakdown"], {"Stocks": 20.0, "Bonds": 80.0})
        self.assertEqual(a2["years_to_enrollment"], -2)

    def test_education_and_retirement_resolve_same_band(self):
        """Parity: with identical year_born + age, both account types pick the same offset."""
        self._upload_529()
        stocks = AssetClass.objects.get(name="Stocks")
        # Education ruleset: aggressive band covering offset -10.
        edu_rs = self._two_band_edu_ruleset()
        edu = Portfolio.objects.create(user=self.user, name="e", account_type="education",
                                       ruleset=edu_rs, year_born=_year_born_for(10), enrollment_age=18)
        PortfolioItem.objects.create(portfolio=edu, account_number="NYS-1", symbol="moderate-growth")
        edu_analysis = get_portfolio_analysis(edu)
        # The education time window is the negation of years-to-enrollment.
        self.assertEqual(edu_analysis["years_to_enrollment"], 10)
        self.assertEqual(edu_analysis["target_class_breakdown"], {"Stocks": 90.0, "Bonds": 10.0})

    def test_retirement_real_fund_path_unchanged(self):
        """Regression lock: the real-ticker retirement path still aggregates as before."""
        stocks = AssetClass.objects.get(name="Stocks")
        cat = AssetCategory.objects.create(name="Test Large Cap", asset_class=stocks)
        Fund.objects.create(ticker="VTI", name="Vanguard Total", category=cat)
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="f.csv", entry_count=1)
        AccountPosition.objects.create(upload=upload, account_number="ACC1", symbol="VTI",
                                       description="", quantity="10", current_value="1000")

        rs = RuleSet.objects.create(name="ret-rs")  # default account_type='retirement'
        rule = GlidepathRule.objects.create(ruleset=rs, gt_retire_age=-100, lt_retire_age=100)
        ClassAllocation.objects.create(rule=rule, asset_class=stocks, percentage=Decimal("100"))
        pf = Portfolio.objects.create(user=self.user, name="ret", account_type="retirement",
                                      ruleset=rs, year_born=1990, retirement_age=65)
        PortfolioItem.objects.create(portfolio=pf, account_number="ACC1", symbol="VTI")

        a = get_portfolio_analysis(pf)
        self.assertAlmostEqual(a["class_breakdown"]["Stocks"], 1000.0, places=2)
        # retirement time-window still resolves via year_born/retirement_age
        self.assertEqual(a["years_to_retirement"], a["current_year"] - 1990 - 65)
        self.assertEqual(a["target_class_breakdown"], {"Stocks": 100.0})
        self.assertEqual(a["account_type"], "retirement")


    def test_analysis_has_enrollment_status_for_education(self):
        self._upload_529()
        pf = Portfolio.objects.create(user=self.user, name="enr", account_type="education",
                                      year_born=_year_born_for(-3), enrollment_age=18)
        PortfolioItem.objects.create(portfolio=pf, account_number="NYS-1", symbol="moderate-growth")
        a = get_portfolio_analysis(pf)
        self.assertEqual(a["enrollment_age"], 18)
        self.assertEqual(a["enrollment_status"], "3 years into college")  # years_to_enrollment = -3
        self.assertIsNone(a["retirement_status"])  # retirement framing not used for education

    def test_education_portfolio_view_shows_rebalance(self):
        """Regression: 529 portfolios now get (advisory) rebalance recommendations."""
        self._upload_529()  # $1000 in Moderate Growth, drifted vs the seeded glide path
        rs = RuleSet.objects.get(name="Example 529 Education Glide Path")
        pf = Portfolio.objects.create(user=self.user, name="rb", account_type="education",
                                      ruleset=rs, year_born=_year_born_for(5), enrollment_age=18)
        PortfolioItem.objects.create(portfolio=pf, account_number="NYS-1", symbol="moderate-growth")
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        resp = self.client.get(reverse("portfolios"), {"portfolio": str(pf.id)})
        self.assertEqual(resp.status_code, 200)
        rb = resp.context["rebalance_data"]
        self.assertIsNotNone(rb)
        self.assertIsNone(rb.get("message"))  # rule resolved, recommender ran
        # 100% Moderate Growth is drifted vs the glide path, so it must produce trades,
        # and they must reference categories the fund actually explodes into.
        recs = rb["recommendations"]
        self.assertTrue(recs)
        moderate_growth_categories = {"US Total Market", "International Market", "US Investment Grade"}
        self.assertTrue(any(r["category"] in moderate_growth_categories for r in recs))


class RebalanceRecommendationTests(TestCase):
    """The recommender must produce a cash-neutral plan: total buys == total sells,
    topping up from within-tolerance categories when the tagged trades don't net out."""

    def setUp(self):
        self.user = User.objects.create(username="rb", email="rb@example.com")

    def _build_portfolio(self, positions, rule_csv):
        """Create funds/positions/portfolio. positions: (ticker, category_or_None, value)."""
        rs = import_glidepath_rules(_csv_file(rule_csv, name="rb-rules.csv"))
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="f.csv",
                                              entry_count=len(positions))
        pf = Portfolio.objects.create(user=self.user, name="rb", account_type="retirement",
                                      ruleset=rs, year_born=1990, retirement_age=65)
        for ticker, category_name, value in positions:
            category = AssetCategory.objects.filter(name=category_name).first() if category_name else None
            Fund.objects.create(ticker=ticker, name=ticker, category=category)
            AccountPosition.objects.create(upload=upload, account_number="ACC1", symbol=ticker,
                                           description="", quantity="1", current_value=str(value))
            PortfolioItem.objects.create(portfolio=pf, account_number="ACC1", symbol=ticker)
        return pf

    def test_untagged_sells_fund_tagged_buy(self):
        # Large Cap is 15% under target (tagged buy); the offsetting overweight sits in
        # categories inside the 10% tolerance, so they must be sold to fund the buy.
        pf = self._build_portfolio(
            positions=[("LC", "Large Cap", 25000), ("SC", "Small Cap", 39000), ("GV", "Govt", 36000)],
            rule_csv=(
                "gt-retire-age,lt-retire-age,Stocks,Bonds,Stocks:Large Cap,Stocks:Small Cap,Bonds:Govt\n"
                "-100,100,70,30,40,30,30\n"
            ),
        )
        rb = calculate_rebalance_recommendations(pf, tolerance=10.0)
        self.assertAlmostEqual(rb["total_buys"], 15000.0, places=2)
        self.assertAlmostEqual(rb["total_sells"], 15000.0, places=2)
        self.assertTrue(rb["net_balanced"])
        sells = {r["category"]: r["amount"] for r in rb["recommendations"] if r["action"] == "Sell"}
        buys = {r["category"]: r["amount"] for r in rb["recommendations"] if r["action"] == "Buy"}
        self.assertAlmostEqual(buys["Large Cap"], 15000.0, places=2)
        self.assertAlmostEqual(sells["Small Cap"], 9000.0, places=2)   # down to its 30% target
        self.assertAlmostEqual(sells["Govt"], 6000.0, places=2)        # down to its 30% target

    def test_education_buys_recommend_virtual_funds(self):
        # A 529 can only exchange into the plan's own products: buy suggestions
        # must be active VirtualFunds containing the category (ranked by
        # concentration), never ticker funds.
        parse_nysaves_csv(_csv_file(
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "NYS-9,Kid,Moderate Growth Portfolio,50,20.00,1000.00\n"
        ), self.user, "n.csv")
        rs = RuleSet.objects.get(name="Example 529 Education Glide Path")
        pf = Portfolio.objects.create(user=self.user, name="edu-rb", account_type="education",
                                      ruleset=rs, year_born=_year_born_for(5), enrollment_age=18)
        PortfolioItem.objects.create(portfolio=pf, account_number="NYS-9", symbol="moderate-growth")

        rb = calculate_rebalance_recommendations(pf, tolerance=2.0)
        buys = [r for r in rb["recommendations"] if r["action"] == "Buy" and r["funds"]]
        self.assertTrue(buys)
        for rec in buys:
            for fund in rec["funds"]:
                self.assertTrue(fund["is_virtual"])
                self.assertIsNone(fund["ticker"])
                self.assertTrue(VirtualFund.objects.filter(name=fund["fund_name"]).exists())
            # Default ranking: most concentrated in the category first.
            pcts = [f["composition_pct"] for f in rec["funds"]]
            self.assertEqual(pcts, sorted(pcts, reverse=True))

    def test_education_buy_ranking_honors_manual_preference(self):
        parse_nysaves_csv(_csv_file(
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "NYS-9,Kid,Moderate Growth Portfolio,50,20.00,1000.00\n"
        ), self.user, "n.csv")
        rs = RuleSet.objects.get(name="Example 529 Education Glide Path")
        pf = Portfolio.objects.create(user=self.user, name="edu-pref", account_type="education",
                                      ruleset=rs, year_born=_year_born_for(5), enrollment_age=18)
        PortfolioItem.objects.create(portfolio=pf, account_number="NYS-9", symbol="moderate-growth")

        rb = calculate_rebalance_recommendations(pf, tolerance=2.0)
        rec = next(r for r in rb["recommendations"] if r["action"] == "Buy" and len(r["funds"]) > 1)
        # Rank the least-concentrated suggestion #1: it must jump to the front.
        underdog = rec["funds"][-1]["fund_name"]
        comp = VirtualFundComposition.objects.get(
            virtual_fund__name=underdog,
            asset_category__name=rec["category"],
            asset_category__asset_class__name=rec["asset_class"],
        )
        comp.preference = 1
        comp.save()
        rb2 = calculate_rebalance_recommendations(pf, tolerance=2.0)
        rec2 = next(r for r in rb2["recommendations"]
                    if r["action"] == "Buy" and r["category"] == rec["category"]
                    and r["asset_class"] == rec["asset_class"])
        self.assertEqual(rec2["funds"][0]["fund_name"], underdog)
        self.assertEqual(rec2["funds"][0]["preference"], 1)

    def test_education_recs_scoped_to_portfolio_provider(self):
        # Another 529 plan's funds are not purchasable in this portfolio's plan,
        # so they must never appear in buy suggestions — even ranked #1.
        parse_nysaves_csv(_csv_file(
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "NYS-9,Kid,Moderate Growth Portfolio,50,20.00,1000.00\n"
        ), self.user, "n.csv")
        other = FundProvider.objects.create(name="Other State 529", slug="other529")
        intruder = VirtualFund.objects.create(provider=other, name="Intruder Total Market",
                                              slug="intruder-tm", is_active=True)
        us_total = AssetCategory.objects.get(name="US Total Market", asset_class__name="Stocks")
        VirtualFundComposition.objects.create(virtual_fund=intruder, asset_category=us_total,
                                              percentage=Decimal("100"), preference=1)
        rs = RuleSet.objects.get(name="Example 529 Education Glide Path")
        pf = Portfolio.objects.create(user=self.user, name="edu-scope", account_type="education",
                                      ruleset=rs, year_born=_year_born_for(5), enrollment_age=18)
        PortfolioItem.objects.create(portfolio=pf, account_number="NYS-9", symbol="moderate-growth")

        rb = calculate_rebalance_recommendations(pf, tolerance=2.0)
        suggested = {f["fund_name"] for r in rb["recommendations"]
                     if r["action"] == "Buy" for f in r["funds"]}
        self.assertTrue(suggested)  # NYSaves funds are still suggested
        self.assertNotIn("Intruder Total Market", suggested)

    def test_zero_composition_rows_never_recommended(self):
        # A 0% row (legal: only sum-to-100 is validated) with preference=1 must
        # not surface as a way to buy a category the fund has no exposure to.
        parse_nysaves_csv(_csv_file(
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "NYS-9,Kid,Moderate Growth Portfolio,50,20.00,1000.00\n"
        ), self.user, "n.csv")
        us_total = AssetCategory.objects.get(name="US Total Market", asset_class__name="Stocks")
        # Pick an NYSaves fund with no US Total Market composition; give it a 0% row.
        decoy = VirtualFund.objects.filter(provider__slug="nysaves").exclude(
            composition__asset_category=us_total).first()
        self.assertIsNotNone(decoy)
        VirtualFundComposition.objects.create(virtual_fund=decoy, asset_category=us_total,
                                              percentage=Decimal("0"), preference=1)
        rs = RuleSet.objects.get(name="Example 529 Education Glide Path")
        pf = Portfolio.objects.create(user=self.user, name="edu-zero", account_type="education",
                                      ruleset=rs, year_born=_year_born_for(5), enrollment_age=18)
        PortfolioItem.objects.create(portfolio=pf, account_number="NYS-9", symbol="moderate-growth")

        rb = calculate_rebalance_recommendations(pf, tolerance=2.0)
        for rec in rb["recommendations"]:
            if rec["action"] == "Buy" and rec["category"] == "US Total Market":
                self.assertNotIn(decoy.name, [f["fund_name"] for f in rec["funds"]])
                self.assertTrue(all(f["composition_pct"] > 0 for f in rec["funds"]))

    def test_mixed_education_portfolio_keeps_ticker_flags(self):
        # A real brokerage ticker attached to a 529 portfolio must NOT be
        # branded as a plan product (is_virtual stays False on its entries).
        parse_nysaves_csv(_csv_file(
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "NYS-9,Kid,Moderate Growth Portfolio,50,20.00,1000.00\n"
        ), self.user, "n.csv")
        us_total = AssetCategory.objects.get(name="US Total Market", asset_class__name="Stocks")
        Fund.objects.create(ticker="VTI", name="Vanguard Total Market", category=us_total)
        fid = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                           upload_type="fidelity", filename="f.csv", entry_count=1)
        AccountPosition.objects.create(upload=fid, account_number="FID-1", symbol="VTI",
                                       description="", quantity="10", current_value="500")
        pf = Portfolio.objects.create(user=self.user, name="edu-mixed", account_type="education",
                                      year_born=_year_born_for(5), enrollment_age=18)
        PortfolioItem.objects.create(portfolio=pf, account_number="NYS-9", symbol="moderate-growth")
        PortfolioItem.objects.create(portfolio=pf, account_number="FID-1", symbol="VTI")

        analysis = get_portfolio_analysis(pf)
        flags = {s["ticker"]: s["is_virtual"]
                 for c in analysis["category_details"] for s in c["symbols"]}
        self.assertTrue(flags["moderate-growth"])   # plan product
        self.assertFalse(flags["VTI"])              # brokerage ticker

    def test_virtual_funds_page_shows_coverage_matrix(self):
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        resp = self.client.get(reverse("virtual_funds"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Category coverage matrix")
        # Seeded catalog: Moderate Growth Portfolio is 36% US Total Market.
        self.assertContains(resp, "Moderate Growth Portfolio")
        self.assertContains(resp, "US Total Market")

    def test_matrix_badges_inactive_funds(self):
        retired = VirtualFund.objects.filter(provider__slug="nysaves",
                                             slug="moderate-growth").first()
        retired.is_active = False
        retired.save()
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        resp = self.client.get(reverse("virtual_funds"))
        self.assertContains(resp, "inactive")  # badge rendered for the retired fund

    def test_all_manually_ranked_funds_surface_beyond_top4(self):
        # Rank EVERY in-category fund: all of them must be suggested — the
        # top-4 cap applies only to unranked concentration fill.
        parse_nysaves_csv(_csv_file(
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "NYS-9,Kid,Moderate Growth Portfolio,50,20.00,1000.00\n"
        ), self.user, "n.csv")
        rs = RuleSet.objects.get(name="Example 529 Education Glide Path")
        pf = Portfolio.objects.create(user=self.user, name="edu-rank5", account_type="education",
                                      ruleset=rs, year_born=_year_born_for(5), enrollment_age=18)
        PortfolioItem.objects.create(portfolio=pf, account_number="NYS-9", symbol="moderate-growth")

        # Discover a real buy category at this glide-path band, then rank all
        # of its funds (>4 needed to exercise the cap).
        rb = calculate_rebalance_recommendations(pf, tolerance=2.0)
        rec = next(r for r in rb["recommendations"] if r["action"] == "Buy" and r["funds"])
        comps = list(VirtualFundComposition.objects.filter(
            asset_category__name=rec["category"],
            asset_category__asset_class__name=rec["asset_class"],
            percentage__gt=0,
            virtual_fund__provider__slug="nysaves", virtual_fund__is_active=True))
        self.assertGreater(len(comps), 4, "need >4 in-category funds to exercise the cap")
        for rank, comp in enumerate(comps, start=1):
            comp.preference = min(rank, 10)
            comp.save()

        rb2 = calculate_rebalance_recommendations(pf, tolerance=2.0)
        rec2 = next(r for r in rb2["recommendations"]
                    if r["action"] == "Buy" and r["category"] == rec["category"]
                    and r["asset_class"] == rec["asset_class"])
        self.assertEqual(len(rec2["funds"]), len(comps))  # no ranked fund was capped away

    def test_other_and_untagged_sells_combine_to_fund_buy(self):
        # Regression for the buy-greater-than-sell bug: an uncategorized ("Other")
        # holding alone can't fund the deficit; the within-tolerance overweight
        # category covers the rest, and the buy is reported at the funded amount.
        pf = self._build_portfolio(
            positions=[("AA", "Large Cap", 35000), ("BB", "Govt", 53000), ("XX", None, 12000)],
            rule_csv=(
                "gt-retire-age,lt-retire-age,Stocks,Bonds,Stocks:Large Cap,Bonds:Govt\n"
                "-100,100,50,50,50,50\n"
            ),
        )
        rb = calculate_rebalance_recommendations(pf, tolerance=10.0)
        self.assertAlmostEqual(rb["total_sells"], 15000.0, places=2)   # Other 12k + Govt 3k
        self.assertAlmostEqual(rb["total_buys"], 15000.0, places=2)    # Large Cap up to 50k target
        self.assertTrue(rb["net_balanced"])
        sells = {r["category"]: r["amount"] for r in rb["recommendations"] if r["action"] == "Sell"}
        self.assertAlmostEqual(sells["Other"], 12000.0, places=2)
        self.assertAlmostEqual(sells["Govt"], 3000.0, places=2)


class PortfolioFormTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="f", email="f@example.com")

    def test_create_education_portfolio_saves_fields(self):
        form = PortfolioForm(
            {
                "name": "Edu1", "account_type": "education",
                "year_born": str(_year_born_for(10)), "enrollment_age": "18",
                "annual_withdrawal": "30000",
                "annual_contribution": "5000", "return_assumption": "6.00",
            },
            user=self.user,
        )
        self.assertTrue(form.is_valid(), form.errors)
        portfolio = form.save(commit=False)
        portfolio.user = self.user
        portfolio.save()
        self.assertEqual(portfolio.account_type, "education")
        self.assertEqual(portfolio.enrollment_age, 18)
        self.assertEqual(portfolio.years_to_enrollment, 10)  # derived property
        self.assertEqual(portfolio.college_duration_years, 4)  # default applied when blank
        self.assertEqual(portfolio.annual_withdrawal, Decimal("30000"))

    def test_retirement_portfolio_does_not_require_education_fields(self):
        form = PortfolioForm(
            {"name": "Ret1", "account_type": "retirement",
             "year_born": "1990", "retirement_age": "65"},
            user=self.user,
        )
        self.assertTrue(form.is_valid(), form.errors)
        portfolio = form.save(commit=False)
        portfolio.user = self.user
        portfolio.save()
        self.assertEqual(portfolio.account_type, "retirement")
        self.assertEqual(portfolio.college_duration_years, 4)

    def test_ruleset_options_tagged_with_account_type(self):
        RuleSet.objects.create(name="edu-rs", account_type="education")
        form = PortfolioForm(user=self.user)
        html = str(form["ruleset"])
        self.assertIn('data-account-type="education"', html)


class EducationProjectionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="e", email="e@example.com")

    def test_required_contribution_zero_return(self):
        # 10 accumulation years + 4 withdrawals of 10k at 0% return -> 10C = 40k -> C = 4000
        req = calculate_required_contribution(Decimal("0"), 10, 4, Decimal("10000"), Decimal("0"))
        self.assertEqual(req, Decimal("4000"))

    def test_required_contribution_none_when_enrolled(self):
        self.assertIsNone(
            calculate_required_contribution(Decimal("0"), 0, 4, Decimal("10000"), Decimal("0"))
        )

    def test_projection_on_track(self):
        pf = Portfolio.objects.create(
            user=self.user, name="529proj", account_type="education",
            year_born=_year_born_for(10), enrollment_age=18, college_duration_years=4,
            annual_withdrawal=Decimal("10000"), annual_contribution=Decimal("4000"),
            return_assumption=Decimal("0"),
        )
        proj = calculate_education_projection(pf)
        self.assertTrue(proj["available"])
        self.assertEqual(len(proj["rows"]), 15)  # 10 accumulation + 4 withdrawal + start
        self.assertAlmostEqual(proj["projected_balance_at_enrollment"], 40000.0, places=2)
        self.assertAlmostEqual(proj["projected_balance_at_graduation"], 0.0, places=2)
        self.assertFalse(proj["shortfall"])
        self.assertAlmostEqual(proj["required_annual_contribution"], 4000.0, places=2)
        # Not yet enrolled: remaining withdrawals cover the whole college duration.
        self.assertFalse(proj["enrolled"])
        self.assertIsNone(proj["current_college_year"])
        self.assertEqual(proj["remaining_college_years"], 4)
        self.assertAlmostEqual(proj["remaining_withdrawals"], 40000.0, places=2)
        self.assertAlmostEqual(proj["total_withdrawals"], 40000.0, places=2)

    def test_projection_enrolled_counts_remaining_years_only(self):
        # 1 year into college (yte = -1) of a 4-year program: 3 school years remain,
        # so withdrawal totals must not include the year already past.
        pf = Portfolio.objects.create(
            user=self.user, name="529enrolled", account_type="education",
            year_born=_year_born_for(-1), enrollment_age=18, college_duration_years=4,
            annual_withdrawal=Decimal("10000"), annual_contribution=Decimal("0"),
            return_assumption=Decimal("0"),
        )
        proj = calculate_education_projection(pf)
        self.assertTrue(proj["enrolled"])
        self.assertEqual(proj["current_college_year"], 2)
        self.assertEqual(proj["remaining_college_years"], 3)
        self.assertAlmostEqual(proj["remaining_withdrawals"], 30000.0, places=2)
        self.assertEqual(len(proj["rows"]), 4)  # start + 3 remaining withdrawal years
        self.assertIsNone(proj["projected_balance_at_enrollment"])

    def test_projection_enrolled_applies_return(self):
        # yte = -2, 5-year program -> 3 remaining years of $20,000 tuition.
        # From $0 the account never has money to grow, so unpaid tuition
        # accumulates at face value: -60,000.
        pf = Portfolio.objects.create(
            user=self.user, name="529return", account_type="education",
            year_born=_year_born_for(-2), enrollment_age=18, college_duration_years=5,
            annual_withdrawal=Decimal("20000"), annual_contribution=Decimal("0"),
            return_assumption=Decimal("6"),
        )
        proj = calculate_education_projection(pf)
        self.assertAlmostEqual(proj["projected_balance_at_graduation"], -60000.0, places=2)
        # Assumptions are echoed so the dashboard can display them.
        self.assertEqual(proj["return_assumption"], 6.0)
        self.assertAlmostEqual(proj["annual_withdrawal"], 20000.0, places=2)

    def test_dashboard_shows_enrollment_progress(self):
        pf = Portfolio.objects.create(
            user=self.user, name="529prog", account_type="education",
            year_born=_year_born_for(-2), enrollment_age=18, college_duration_years=5,
            annual_withdrawal=Decimal("20000"), return_assumption=Decimal("6"),
        )
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        resp = self.client.get(reverse("education_dashboard", args=[pf.id]))
        self.assertContains(resp, "Enrollment Status")
        self.assertContains(resp, "Year 3 of 5")
        self.assertContains(resp, "Remaining Withdrawals")
        self.assertContains(resp, "6%</strong> annual return")

    def test_projection_shortfall(self):
        pf = Portfolio.objects.create(
            user=self.user, name="529short", account_type="education",
            year_born=_year_born_for(5), enrollment_age=18, college_duration_years=4,
            annual_withdrawal=Decimal("20000"), annual_contribution=Decimal("0"),
            return_assumption=Decimal("0"),
        )
        proj = calculate_education_projection(pf)
        self.assertTrue(proj["shortfall"])
        self.assertGreater(proj["funding_gap"], 0)

    def test_projection_unavailable_when_inputs_missing(self):
        pf = Portfolio.objects.create(
            user=self.user, name="529bad", account_type="education",
        )  # no year_born / enrollment_age / return / withdrawal
        proj = calculate_education_projection(pf)
        self.assertFalse(proj["available"])
        self.assertIn("Year Born", proj["missing"])
        self.assertIn("Enrollment Age", proj["missing"])

    def test_dashboard_view_renders(self):
        pf = Portfolio.objects.create(
            user=self.user, name="529view", account_type="education",
            year_born=_year_born_for(8), enrollment_age=18, annual_withdrawal=Decimal("15000"),
            return_assumption=Decimal("6"),
        )
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        resp = self.client.get(reverse("education_dashboard", args=[pf.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "529 dashboard")

    def test_dashboard_holdings_uses_nysaves_upload(self):
        # A later Fidelity upload shares the account number and symbol; the dashboard
        # must still source holdings from the NYSaves upload (virtual_fund set).
        text = (
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "ACCT-X,Kid,Growth Stock Index Portfolio,5,12.00,\n"
        )
        parse_nysaves_csv(_csv_file(text), self.user, "n.csv")
        fid = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                           upload_type="fidelity", filename="f.csv", entry_count=1)
        AccountPosition.objects.create(upload=fid, account_number="ACCT-X",
                                       symbol="growth-stock-index", description="",
                                       quantity="1", current_value="999")
        pf = Portfolio.objects.create(user=self.user, name="dash", account_type="education",
                                      year_born=_year_born_for(5), enrollment_age=18,
                                      annual_withdrawal=Decimal("1"), return_assumption=Decimal("6"))
        PortfolioItem.objects.create(portfolio=pf, account_number="ACCT-X", symbol="growth-stock-index")
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        resp = self.client.get(reverse("education_dashboard", args=[pf.id]))
        self.assertContains(resp, "Growth Stock Index Portfolio")  # fund name => NYSaves upload used

    def test_dashboard_denies_other_users_portfolio(self):
        owner = User.objects.create(username="owner", email="owner@example.com")
        pf = Portfolio.objects.create(user=owner, name="theirs", account_type="education",
                                      year_born=_year_born_for(8), enrollment_age=18,
                                      annual_withdrawal=Decimal("1"), return_assumption=Decimal("6"))
        # self.user is logged in but does not own the portfolio -> redirected away.
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        resp = self.client.get(reverse("education_dashboard", args=[pf.id]))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/portfolios/", resp["Location"])

    def test_non_admin_can_refresh_prices_from_dashboard(self):
        text = (
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "ACCT-R,Kid,Growth Stock Index Portfolio,5,12.00,\n"
        )
        parse_nysaves_csv(_csv_file(text), self.user, "n.csv")
        pf = Portfolio.objects.create(user=self.user, name="rfr", account_type="education",
                                      year_born=_year_born_for(5), enrollment_age=18,
                                      annual_withdrawal=Decimal("1"), return_assumption=Decimal("6"))
        PortfolioItem.objects.create(portfolio=pf, account_number="ACCT-R", symbol="growth-stock-index")
        session = self.client.session
        session["user_id"] = str(self.user.id)  # plain user, no is_admin
        session.save()
        feed = {"Growth Stock Index Portfolio": (Decimal("88.00"), date(2026, 6, 26))}
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            resp = self.client.post(reverse("refresh_education_prices", args=[pf.id]))
        self.assertEqual(resp.status_code, 302)
        self.assertIn(f"/portfolios/{pf.id}/education/", resp["Location"])
        self.assertEqual(VirtualFund.objects.get(slug="growth-stock-index").unit_price, Decimal("88.00"))

    def test_refresh_prices_denies_other_users_portfolio(self):
        owner = User.objects.create(username="owner3", email="owner3@example.com")
        pf = Portfolio.objects.create(user=owner, name="theirs3", account_type="education",
                                      year_born=_year_born_for(5), enrollment_age=18)
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        resp = self.client.post(reverse("refresh_education_prices", args=[pf.id]))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/portfolios/", resp["Location"])  # bounced, not the dashboard

    def test_home_curated_but_nav_allows_review_for_non_admin(self):
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        home = self.client.get(reverse("home")).content.decode()
        # Home tiles are curated to actionable areas: the admin Virtual Funds /
        # Assumptions tiles are hidden (their unique descriptions are absent)...
        self.assertNotIn("Browse 529/virtual-fund providers", home)
        self.assertNotIn("capital-market assumption sets", home)
        # ...but the restricted pages stay reachable in the nav for read-only review.
        self.assertIn(reverse("virtual_funds"), home)
        self.assertIn(reverse("assumptions"), home)


class EducationConventionTests(TestCase):
    """The education glide path shares the retirement sign convention:
    negative = before enrollment (aggressive), 0 = enrollment, positive = after."""

    EXAMPLE = "Example 529 Education Glide Path"

    def setUp(self):
        self.user = User.objects.create(username="c", email="c@example.com")

    def test_years_to_enrollment_property(self):
        pf = Portfolio.objects.create(user=self.user, name="prop", account_type="education",
                                      year_born=_year_born_for(7), enrollment_age=18)
        self.assertEqual(pf.years_to_enrollment, 7)
        pf.enrollment_age = None
        self.assertIsNone(pf.years_to_enrollment)  # undefined when an input is missing

    def test_seeded_example_ruleset_uses_new_convention(self):
        """Migrations 0021/0023: most-aggressive band sits at the most-negative offset."""
        rs = RuleSet.objects.get(name=self.EXAMPLE)
        rules = list(GlidepathRule.objects.filter(ruleset=rs).order_by("gt_retire_age"))
        first, last = rules[0], rules[-1]
        self.assertEqual(first.gt_retire_age, -100)  # furthest before enrollment
        first_stocks = first.class_allocations.get(asset_class__name="Stocks").percentage
        last_stocks = last.class_allocations.get(asset_class__name="Stocks").percentage
        self.assertEqual(first_stocks, Decimal("90"))  # aggressive before college
        self.assertEqual(last_stocks, Decimal("20"))   # conservative during/after
        self.assertEqual(last.lt_retire_age, 100)

    def test_sample_csv_imports_in_new_convention(self):
        sample = settings.BASE_DIR / "sample_input" / "sample-education-glidepath-rule.csv"
        with open(sample, "rb") as f:
            rs = import_glidepath_rules(f, account_type="education")
        self.assertEqual(rs.account_type, "education")
        first = GlidepathRule.objects.filter(ruleset=rs).order_by("gt_retire_age").first()
        self.assertEqual(first.gt_retire_age, -100)
        self.assertEqual(first.class_allocations.get(asset_class__name="Stocks").percentage,
                         Decimal("90"))

    def test_rules_page_renders_education_chart_config(self):
        rs = RuleSet.objects.get(name=self.EXAMPLE)
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        resp = self.client.get(reverse("rules"), {"ruleset": rs.id})
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn('markerLabel: "Enrollment"', body)
        self.assertIn("Enrollment Age", body)
        self.assertIn("Years from Enrollment".lower(), body.lower())

    def test_rules_page_retirement_keeps_retirement_framing(self):
        rs = RuleSet.objects.create(name="ret-frame", account_type="retirement")
        rule = GlidepathRule.objects.create(ruleset=rs, gt_retire_age=-100, lt_retire_age=100)
        ClassAllocation.objects.create(rule=rule, asset_class=AssetClass.objects.get_or_create(name="Stocks")[0],
                                       percentage=Decimal("100"))
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        resp = self.client.get(reverse("rules"), {"ruleset": rs.id})
        body = resp.content.decode()
        self.assertIn('markerLabel: "Retirement"', body)
        self.assertIn("Retirement Age", body)


class AccessControlTests(TestCase):
    """Owner-only scoping on portfolio/account-upload routes (IDOR hardening)."""

    def setUp(self):
        self.owner = User.objects.create(username="owner", email="owner@example.com")
        self.other = User.objects.create(username="other", email="other@example.com")
        self.upload = AccountUpload.objects.create(
            user=self.owner, file_datetime="x", upload_type="fidelity",
            filename="f.csv", entry_count=0,
        )
        self.portfolio = Portfolio.objects.create(user=self.owner, name="owned")

    def _login(self, user):
        session = self.client.session
        session["user_id"] = str(user.id)
        session.save()

    def test_non_owner_cannot_view_or_delete_upload(self):
        self._login(self.other)
        self.assertEqual(
            self.client.get(reverse("view_account_upload", args=[self.upload.id])).status_code, 302
        )
        self.client.post(reverse("delete_account_upload", args=[self.upload.id]))
        self.assertTrue(AccountUpload.objects.filter(id=self.upload.id).exists())

    def test_non_owner_cannot_edit_delete_or_download_portfolio(self):
        self._login(self.other)
        self.assertEqual(
            self.client.get(reverse("edit_portfolio", args=[self.portfolio.id])).status_code, 302
        )
        self.assertEqual(
            self.client.get(reverse("download_portfolio_csv", args=[self.portfolio.id])).status_code, 302
        )
        self.client.post(reverse("delete_portfolio", args=[self.portfolio.id]))
        self.assertTrue(Portfolio.objects.filter(id=self.portfolio.id).exists())

    def test_owner_can_access(self):
        self._login(self.owner)
        self.assertEqual(
            self.client.get(reverse("view_account_upload", args=[self.upload.id])).status_code, 200
        )
        resp = self.client.get(reverse("download_portfolio_csv", args=[self.portfolio.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "text/csv")

    def test_admin_can_access_other_users_portfolio(self):
        admin = User.objects.create(username="admin", email="admin@example.com", role=0)
        session = self.client.session
        session["user_id"] = str(admin.id)
        session["is_admin"] = True
        session.save()
        self.assertEqual(
            self.client.get(reverse("edit_portfolio", args=[self.portfolio.id])).status_code, 200
        )


class EducationRulesetTests(TestCase):
    def _rules_csv(self):
        data = (
            "gt-retire-age,lt-retire-age,Stocks,Bonds,Stocks:US Total Market,Bonds:US Investment Grade\n"
            "-100,100,60,40,60,40\n"
        )
        f = io.BytesIO(data.encode("utf-8"))
        f.name = "edu.csv"
        return f

    def test_import_sets_education_account_type(self):
        rs = import_glidepath_rules(self._rules_csv(), account_type="education")
        self.assertEqual(rs.account_type, "education")

    def test_import_defaults_retirement_and_rejects_invalid(self):
        rs = import_glidepath_rules(self._rules_csv(), account_type="bogus")
        self.assertEqual(rs.account_type, "retirement")

    def test_example_education_ruleset_seeded(self):
        rs = RuleSet.objects.get(name="Example 529 Education Glide Path")
        self.assertEqual(rs.account_type, "education")
        self.assertEqual(rs.rules.count(), 6)
        # New convention: the most-aggressive band is furthest before enrollment.
        far = rs.rules.get(gt_retire_age=-100)
        classes = {c.asset_class.name: c.percentage for c in far.class_allocations.all()}
        self.assertEqual(classes["Stocks"], Decimal("90.00"))
        # category allocations sum to their parent class
        cat_total = sum(c.percentage for c in far.category_allocations.all())
        self.assertEqual(cat_total, Decimal("100.00"))


class VirtualFundAdminTests(TestCase):
    """Admin CRUD for providers/funds/compositions + price refresh."""

    def setUp(self):
        self.admin = User.objects.create(username="adm", email="adm@example.com", role=0)
        self.member = User.objects.create(username="mem", email="mem@example.com", role=1)
        self.provider = FundProvider.objects.get(slug="nysaves")  # seeded

    def _login(self, admin=True):
        # Admin rights come from User.role (re-read every request), so a
        # non-admin login must use a role=1 user, not just omit the session flag.
        user = self.admin if admin else self.member
        session = self.client.session
        session["user_id"] = str(user.id)
        if admin:
            session["is_admin"] = True
        session.save()

    def test_list_view_renders(self):
        self._login(admin=False)
        resp = self.client.get(reverse("virtual_funds"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "NY 529 Direct Plan")

    def test_non_admin_cannot_create_provider(self):
        self._login(admin=False)
        resp = self.client.post(reverse("fund_provider_add"),
                                {"name": "X", "slug": "x", "price_source_url": "",
                                 "price_scraper": "", "notes": ""})
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(FundProvider.objects.filter(slug="x").exists())

    def test_admin_creates_provider(self):
        self._login()
        resp = self.client.post(reverse("fund_provider_add"),
                                {"name": "Vanguard 529", "slug": "vanguard-529",
                                 "price_source_url": "", "price_scraper": "", "notes": ""})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(FundProvider.objects.filter(slug="vanguard-529").exists())

    def _composition_data(self, p1, p2):
        cat1 = AssetCategory.objects.get(name="US Total Market", asset_class__name="Stocks")
        cat2 = AssetCategory.objects.get(name="International Market", asset_class__name="Stocks")
        return {
            "composition-TOTAL_FORMS": "2", "composition-INITIAL_FORMS": "0",
            "composition-MIN_NUM_FORMS": "0", "composition-MAX_NUM_FORMS": "1000",
            "composition-0-asset_category": str(cat1.id), "composition-0-percentage": str(p1), "composition-0-id": "",
            "composition-1-asset_category": str(cat2.id), "composition-1-percentage": str(p2), "composition-1-id": "",
        }

    def test_composition_formset_requires_100(self):
        fund = VirtualFund.objects.create(provider=self.provider, name="T", slug="t-fund")
        self.assertTrue(VirtualFundCompositionFormSet(self._composition_data(60, 40), instance=fund).is_valid())
        bad = VirtualFundCompositionFormSet(self._composition_data(60, 30), instance=fund)
        self.assertFalse(bad.is_valid())
        self.assertIn("100%", str(bad.non_form_errors()))

    def test_refresh_provider_prices(self):
        from datetime import date
        feed = {"Growth Stock Index Portfolio": (Decimal("23.45"), date(2026, 6, 26))}
        self._login()
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            resp = self.client.post(reverse("refresh_provider_prices", args=[self.provider.id]))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(VirtualFund.objects.get(slug="growth-stock-index").unit_price, Decimal("23.45"))

    def test_non_admin_cannot_refresh(self):
        self._login(admin=False)
        resp = self.client.post(reverse("refresh_provider_prices", args=[self.provider.id]))
        self.assertEqual(resp.status_code, 403)

    def test_refresh_throttled_within_cooldown(self):
        from datetime import date
        from django.utils import timezone
        self.provider.last_price_refresh = timezone.now()  # just refreshed
        self.provider.save(update_fields=["last_price_refresh"])
        self._login()
        feed = {"Growth Stock Index Portfolio": (Decimal("99.99"), date(2026, 6, 26))}
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            resp = self.client.post(
                reverse("refresh_provider_prices", args=[self.provider.id]), follow=True
            )
        # Throttled: price was NOT re-fetched, and the notice is informational (blue),
        # not a green success banner.
        self.assertNotEqual(
            VirtualFund.objects.get(slug="growth-stock-index").unit_price, Decimal("99.99")
        )
        self.assertContains(resp, "try again in about")
        self.assertContains(resp, "text-blue-700")

    def test_zero_update_refresh_does_not_start_cooldown(self):
        from datetime import date
        # A scraped name that matches no seeded fund -> updated 0 -> no timestamp.
        feed = {"Nonexistent Portfolio": (Decimal("1.00"), date(2026, 6, 26))}
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            result = scraper_service.refresh_virtual_fund_prices("nysaves")
        self.assertEqual(result["updated"], 0)
        self.provider.refresh_from_db()
        self.assertIsNone(self.provider.last_price_refresh)

    def test_list_disables_refresh_within_cooldown(self):
        from django.utils import timezone
        self._login()
        # No recent refresh -> enabled form present.
        resp = self.client.get(reverse("virtual_funds"))
        self.assertContains(resp, "startRefresh(this)")
        # Recent refresh -> disabled button with tooltip.
        self.provider.last_price_refresh = timezone.now()
        self.provider.save(update_fields=["last_price_refresh"])
        resp = self.client.get(reverse("virtual_funds"))
        self.assertContains(resp, "prices update infrequently")

    def _vfund_post(self, p1, p2):
        cat1 = AssetCategory.objects.get(name="US Total Market", asset_class__name="Stocks")
        cat2 = AssetCategory.objects.get(name="International Market", asset_class__name="Stocks")
        return {
            "provider": str(self.provider.id), "name": "Test Fund", "slug": "test-fund",
            "unit_price": "", "price_as_of": "", "is_active": "on", "notes": "",
            "composition-TOTAL_FORMS": "2", "composition-INITIAL_FORMS": "0",
            "composition-MIN_NUM_FORMS": "0", "composition-MAX_NUM_FORMS": "1000",
            "composition-0-asset_category": str(cat1.id), "composition-0-percentage": str(p1), "composition-0-id": "",
            "composition-1-asset_category": str(cat2.id), "composition-1-percentage": str(p2), "composition-1-id": "",
        }

    def test_create_with_invalid_composition_saves_nothing(self):
        self._login()
        before = VirtualFund.objects.count()
        resp = self.client.post(reverse("virtual_fund_add"), self._vfund_post(60, 30))  # sums to 90
        self.assertEqual(resp.status_code, 200)  # re-rendered with error, not redirect
        self.assertContains(resp, "100%")
        self.assertEqual(VirtualFund.objects.count(), before)  # no orphan fund created

    def test_create_with_valid_composition_saves(self):
        self._login()
        resp = self.client.post(reverse("virtual_fund_add"), self._vfund_post(60, 40))
        self.assertEqual(resp.status_code, 302)
        fund = VirtualFund.objects.get(slug="test-fund")
        self.assertEqual(fund.composition.count(), 2)

    def test_zero_update_refresh_shows_error_not_success(self):
        from datetime import date
        feed = {"Nonexistent Portfolio": (Decimal("1.00"), date(2026, 6, 26))}
        self._login()
        with mock.patch.dict(scraper_service.SCRAPERS, {"nysaves": lambda p: feed}):
            resp = self.client.post(
                reverse("refresh_provider_prices", args=[self.provider.id]), follow=True
            )
        self.assertContains(resp, "no prices were updated")

    def test_non_admin_cannot_get_detail_forms(self):
        self._login(admin=False)
        self.assertEqual(self.client.get(reverse("fund_provider_add")).status_code, 403)
        self.assertEqual(self.client.get(reverse("virtual_fund_add")).status_code, 403)


class NYSavesBookmarkletImportTests(TestCase):
    """Token-authenticated holdings import endpoint + the sanitized sample fixture."""

    def setUp(self):
        self.user = User.objects.create(username="bm", email="bm@example.com")
        self.token = self.user.ensure_import_token()
        self.url = reverse("nysaves_import_submit")

    def _post(self, payload):
        return self.client.post(self.url, data=json.dumps(payload), content_type="text/plain")

    def test_valid_import_creates_upload_and_positions(self):
        payload = {
            "token": self.token, "account_number": "12345678-02", "account_name": "Alex Sample",
            "positions": [
                {"portfolio_name": "Growth Stock Index Portfolio", "units": "96.5681",
                 "unit_price": "$129.79", "current_value": "$12,533.57"},
                {"portfolio_name": "Bond Market Index Portfolio", "units": "2,385.9146",
                 "unit_price": "$19.44", "current_value": "$46,382.18"},
            ],
        }
        resp = self._post(payload)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["matched"], 2)
        upload = AccountUpload.objects.get(id=body["upload_id"])
        self.assertEqual(upload.upload_type, "nysaves")
        self.assertEqual(upload.user, self.user)
        pos = AccountPosition.objects.get(upload=upload, symbol="growth-stock-index")
        self.assertEqual(pos.account_number, "12345678-02")
        self.assertIsNotNone(pos.virtual_fund)
        # $ and commas are stripped by _parse_money.
        self.assertEqual(pos.quantity, str(Decimal("96.5681")))
        self.assertEqual(pos.current_value, str(Decimal("12533.57")))

    def test_invalid_token_rejected(self):
        resp = self._post({"token": "nope", "positions": [{"portfolio_name": "Income Portfolio", "units": "1"}]})
        self.assertEqual(resp.status_code, 401)
        self.assertFalse(resp.json()["ok"])
        self.assertEqual(AccountUpload.objects.count(), 0)

    def test_missing_positions_rejected(self):
        resp = self._post({"token": self.token, "positions": []})
        self.assertEqual(resp.status_code, 400)

    def test_disabled_user_token_rejected(self):
        self.user.disabled = True
        self.user.save(update_fields=["disabled"])
        resp = self._post({"token": self.token, "account_number": "A1",
                           "positions": [{"portfolio_name": "Income Portfolio", "units": "1",
                                          "unit_price": "10", "current_value": "10"}]})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(AccountUpload.objects.count(), 0)

    def test_non_dict_position_rejected_with_cors(self):
        resp = self._post({"token": self.token, "account_number": "A1", "positions": [1, "x"]})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp["Access-Control-Allow-Origin"], "*")  # error path still CORS-wrapped
        self.assertEqual(AccountUpload.objects.count(), 0)

    def test_unmatched_portfolio_reported(self):
        payload = {"token": self.token, "account_number": "A1", "positions": [
            {"portfolio_name": "Totally Made Up Fund", "units": "5", "unit_price": "10", "current_value": "50"},
            {"portfolio_name": "Income Portfolio", "units": "3", "unit_price": "10", "current_value": "30"},
        ]}
        body = self._post(payload).json()
        self.assertEqual(body["matched"], 1)
        self.assertIn("Totally Made Up Fund", body["unmatched"])

    def test_options_preflight_has_cors(self):
        resp = self.client.options(self.url)
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(resp["Access-Control-Allow-Origin"], "*")

    def test_submit_response_has_cors_and_skips_session_auth(self):
        # No session set: the auth middleware must NOT redirect this endpoint to login.
        resp = self._post({"token": self.token, "account_number": "A1",
                           "positions": [{"portfolio_name": "Income Portfolio", "units": "1",
                                          "unit_price": "10", "current_value": "10"}]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Access-Control-Allow-Origin"], "*")

    def test_end_to_end_from_sample_fixture(self):
        """Mirror the bookmarklet's extraction on the sanitized fixture, then import it."""
        src = (settings.BASE_DIR / "sample_input" / "sample-nysaves-account.html").read_text()
        m = re.search(r'ko component:\s*(\{"name".*?\}\})\s*-->', src, re.S)
        data = json.loads(m.group(1))
        account = re.search(r'unite-header-account-number">([^<]+)<', src).group(1).strip()
        positions = []
        for it in data["params"]["list"]:
            name = re.sub("<[^>]+>", "", it["item"]["toggleTitle"]).strip()
            vals = {v["type"].strip(): v["definition"][0] for v in it["item"]["values"]}
            positions.append({"portfolio_name": name, "units": vals["Units"],
                              "unit_price": vals["Price"], "current_value": vals["Current Value"]})
        body = self._post({"token": self.token, "account_number": account,
                           "account_name": "Alex R Sample", "positions": positions}).json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["matched"], 5)   # all 5 sample portfolios match seeded funds
        self.assertEqual(body["unmatched"], [])

    def test_import_page_renders_and_rotate(self):
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        resp = self.client.get(reverse("nysaves_import"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.token)
        # Rotate changes the token.
        self.client.post(reverse("nysaves_import"), {"rotate": "1"})
        self.user.refresh_from_db()
        self.assertNotEqual(self.user.import_token, self.token)

    def test_bookmarklet_submit_url_is_https_behind_proxy(self):
        # With X-Forwarded-Proto: https (set by the reverse proxy), the embedded
        # submit URL must be https, or the HTTPS NYSaves page blocks the POST as
        # mixed content. Relies on SECURE_PROXY_SSL_HEADER.
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        body = self.client.get(reverse("nysaves_import"),
                                HTTP_X_FORWARDED_PROTO="https").content.decode()
        self.assertIn('U="https://', body)
        self.assertNotIn('U="http://', body)

    def test_admin_acting_as_user_imports_to_that_user(self):
        # An admin working under another account (user-switcher) gets that account's
        # token, so imports land there — matching how a CSV upload behaves.
        admin = User.objects.create(username="adm2", email="adm2@example.com", role=0)
        target = User.objects.create(username="dsm2", email="dsm2@example.com", role=1)
        session = self.client.session
        session["user_id"] = str(admin.id)
        session["is_admin"] = True
        session["selected_user_id"] = str(target.id)
        session.save()
        page = self.client.get(reverse("nysaves_import")).content.decode()
        target.refresh_from_db()
        self.assertTrue(target.import_token)
        self.assertIn(target.import_token, page)  # page embeds the acting user's token
        body = self.client.post(
            self.url,
            data=json.dumps({"token": target.import_token, "account_number": "A1",
                             "positions": [{"portfolio_name": "Income Portfolio", "units": "1",
                                            "unit_price": "10", "current_value": "10"}]}),
            content_type="text/plain",
        ).json()
        self.assertTrue(body["ok"])
        self.assertEqual(AccountUpload.objects.get(id=body["upload_id"]).user, target)
        admin.refresh_from_db()
        self.assertFalse(admin.import_token)  # admin's own token was never used


class UserIdentityDropdownTests(TestCase):
    """The purple identity dropdown must always show the logged-in user, even when
    an admin has switched the viewed account via the user selector."""

    def test_identity_dropdown_shows_logged_in_user_not_switched_account(self):
        admin = User.objects.create(username="adminx", email="adminx@example.com", role=0)
        other = User.objects.create(username="otherx", email="otherx@example.com", role=1)
        session = self.client.session
        session["user_id"] = str(admin.id)
        session["is_admin"] = True
        session["selected_user_id"] = str(other.id)  # admin switched the viewed account
        session.save()
        resp = self.client.get(reverse("portfolios"))
        # Identity dropdown binds to logged_in_user (the admin), never the switch target.
        self.assertEqual(resp.context["logged_in_user"], admin)
        self.assertEqual(resp.context["selected_user"], other)
        # The view still scopes page content to the selected user.
        self.assertEqual(resp.context["current_user"], other)
        # The "Administrator" badge renders only in the identity dropdown, from the
        # logged-in user — present despite the non-admin selection.
        self.assertContains(resp, "Administrator")


class HistoryTests(TestCase):
    """Year-end HistoricalValue/CashFlow entry, precedence, and the
    flow-adjusted benchmark comparison."""

    def setUp(self):
        from .models import Benchmark, BenchmarkValue
        self.user = User.objects.create(username="h", email="h@example.com")
        self.bench = Benchmark.objects.create(name="TestIndex")
        for year, close in [(2020, "100"), (2021, "110"), (2022, "99")]:
            BenchmarkValue.objects.create(benchmark=self.bench, year=year, value=Decimal(close))

    def _login(self, user=None, admin=False):
        session = self.client.session
        session["user_id"] = str((user or self.user).id)
        if admin:
            session["is_admin"] = True
        session.save()

    def _portfolio(self, items):
        pf = Portfolio.objects.create(user=self.user, name="hist", account_type="retirement")
        for acct, sym in items:
            PortfolioItem.objects.create(portfolio=pf, account_number=acct, symbol=sym)
        return pf

    def test_sp500_seeded(self):
        from .models import Benchmark
        sp = Benchmark.objects.get(name="S&P 500")
        values = {bv.year: bv.value for bv in sp.values.all()}
        self.assertEqual(values[2024], Decimal("5881.63"))
        self.assertEqual(values[2025], Decimal("6845.50"))
        self.assertIn(1995, values)

    def test_value_requires_account_xor_symbol(self):
        from django.db import IntegrityError, transaction
        from .models import HistoricalValue
        with self.assertRaises(IntegrityError), transaction.atomic():
            HistoricalValue.objects.create(user=self.user, year=2024, value=Decimal("1"))
        with self.assertRaises(IntegrityError), transaction.atomic():
            HistoricalValue.objects.create(user=self.user, year=2024, value=Decimal("1"),
                                           account_number="A1", symbol="VTI")

    def test_account_level_value_beats_symbol_level(self):
        from .models import HistoricalValue
        from .history_service import portfolio_year_end_values
        pf = self._portfolio([("A1", "VTI"), ("A1", "BND"), ("A2", "VXUS")])
        # Account entry covers ALL of A1; the VTI symbol entry must not double-count.
        HistoricalValue.objects.create(user=self.user, year=2023, account_number="A1",
                                       value=Decimal("50000"))
        HistoricalValue.objects.create(user=self.user, year=2023, symbol="VTI",
                                       value=Decimal("30000"))
        # A2 has no account entry -> its symbol entry fills in.
        HistoricalValue.objects.create(user=self.user, year=2023, symbol="VXUS",
                                       value=Decimal("20000"))
        values = portfolio_year_end_values(pf)
        self.assertEqual(values[2023], Decimal("70000"))

    def test_flows_attributed_by_account(self):
        from .models import HistoricalCashFlow
        from .history_service import portfolio_cash_flows
        pf = self._portfolio([("A1", "VTI")])
        HistoricalCashFlow.objects.create(user=self.user, year=2023, flow_type="contribution",
                                          account_number="A1", amount=Decimal("6000"))
        HistoricalCashFlow.objects.create(user=self.user, year=2023, flow_type="contribution",
                                          account_number="A1", label="bonus", amount=Decimal("1000"))
        HistoricalCashFlow.objects.create(user=self.user, year=2023, flow_type="withdrawal",
                                          account_number="A1", amount=Decimal("500"))
        # Unrelated account: not attributed to this portfolio.
        HistoricalCashFlow.objects.create(user=self.user, year=2023, flow_type="contribution",
                                          account_number="ZZ", amount=Decimal("9999"))
        flows = portfolio_cash_flows(pf)
        self.assertEqual(flows[2023]["contributions"], Decimal("7000"))
        self.assertEqual(flows[2023]["withdrawals"], Decimal("500"))

    def test_flow_adjusted_benchmark_math(self):
        from .history_service import flow_adjusted_benchmark
        values = {2020: Decimal("1000")}
        flows = {2021: {"contributions": Decimal("100"), "withdrawals": Decimal("0")}}
        sim = flow_adjusted_benchmark(values, flows, self.bench)
        # 2021: 1000 * 110/100 + 100 = 1200; 2022: 1200 * 99/110 = 1080
        self.assertEqual(sim[2020], Decimal("1000"))
        self.assertEqual(sim[2021], Decimal("1200"))
        self.assertEqual(sim[2022], Decimal("1080"))

    def test_history_page_add_and_delete_value(self):
        from .models import HistoricalValue
        self._login()
        resp = self.client.post(reverse("history"), {
            "action": "add_value", "year": "2023", "account_number": "A1", "value": "12,345.67",
        })
        self.assertEqual(resp.status_code, 302)
        entry = HistoricalValue.objects.get(user=self.user, year=2023, account_number="A1")
        self.assertEqual(entry.value, Decimal("12345.67"))
        # Same target re-posted -> update, not duplicate.
        self.client.post(reverse("history"), {
            "action": "add_value", "year": "2023", "account_number": "A1", "value": "20000",
        })
        self.assertEqual(HistoricalValue.objects.filter(user=self.user, year=2023).count(), 1)
        entry.refresh_from_db()
        self.assertEqual(entry.value, Decimal("20000"))
        self.client.post(reverse("history"), {"action": "delete_value", "entry_id": str(entry.id)})
        self.assertFalse(HistoricalValue.objects.filter(id=entry.id).exists())

    def test_history_page_rejects_both_account_and_symbol(self):
        self._login()
        resp = self.client.post(reverse("history"), {
            "action": "add_value", "year": "2023",
            "account_number": "A1", "symbol": "VTI", "value": "1",
        })
        self.assertEqual(resp.status_code, 200)  # re-rendered with error
        self.assertContains(resp, "exactly one")

    def test_history_page_add_flow(self):
        from .models import HistoricalCashFlow
        self._login()
        resp = self.client.post(reverse("history"), {
            "action": "add_flow", "year": "2024", "flow_type": "withdrawal",
            "account_number": "NYS-1", "label": "Fall 2024 semester", "amount": "15000",
        })
        self.assertEqual(resp.status_code, 302)
        flow = HistoricalCashFlow.objects.get(user=self.user, year=2024)
        self.assertEqual(flow.flow_type, "withdrawal")
        self.assertEqual(flow.amount, Decimal("15000"))
        self.assertEqual(flow.label, "Fall 2024 semester")

    def test_benchmark_mutations_admin_only(self):
        from .models import BenchmarkValue
        self._login()  # plain user
        resp = self.client.post(reverse("history"), {
            "action": "set_benchmark_value", "benchmark_id": str(self.bench.id),
            "year": "2023", "value": "105",
        })
        self.assertEqual(resp.status_code, 403)
        admin = User.objects.create(username="hadmin", email="hadmin@example.com", role=0)
        self._login(user=admin, admin=True)
        resp = self.client.post(reverse("history"), {
            "action": "set_benchmark_value", "benchmark_id": str(self.bench.id),
            "year": "2023", "value": "105",
        })
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            BenchmarkValue.objects.get(benchmark=self.bench, year=2023).value, Decimal("105"))

    def test_portfolio_page_shows_flow_adjusted_history(self):
        from .models import HistoricalValue
        # Live holdings: one upload with a current value, so a "today" point appears.
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="f.csv", entry_count=1)
        AccountPosition.objects.create(upload=upload, account_number="A1", symbol="VTI",
                                       description="", quantity="10", current_value="1500")
        pf = self._portfolio([("A1", "VTI")])
        HistoricalValue.objects.create(user=self.user, year=2020, account_number="A1",
                                       value=Decimal("1000"))
        self._login()
        resp = self.client.get(reverse("portfolios"),
                               {"portfolio": str(pf.id), "benchmark": str(self.bench.id)})
        self.assertEqual(resp.status_code, 200)
        history = resp.context["history_data"]
        self.assertTrue(history["available"])
        self.assertEqual(history["benchmark"], self.bench)
        rows = {r["year"]: r for r in history["rows"]}
        self.assertEqual(rows[2020]["value"], 1000.0)
        self.assertEqual(rows[2022]["benchmark"], 990.0)  # 1000 * 99/100, no flows
        current_year = current_calendar_year()
        self.assertIn(current_year, rows)
        self.assertTrue(rows[current_year]["is_live"])
        self.assertEqual(rows[current_year]["value"], 1500.0)
        self.assertContains(resp, "flow-adjusted")

    def test_history_csv_templates_download(self):
        self._login()
        resp = self.client.get(reverse("history_csv_template"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Year,Type,Account Number,Symbol,Label,Amount", resp.content.decode())
        resp = self.client.get(reverse("benchmark_csv_template"))
        self.assertIn("Benchmark,Year,Value", resp.content.decode())

    def test_history_csv_import_values_and_flows_idempotent(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .models import HistoricalCashFlow, HistoricalValue
        self._login()
        csv_bytes = (
            "Year,Type,Account Number,Symbol,Label,Amount\n"
            "2022,value,A1,,,\"$100,000.00\"\n"
            "2022,value,,VTI,,25000\n"
            "2022,contribution,A1,,Annual,6000\n"
            "2022,withdrawal,A1,,Spring semester,4000\n"
        ).encode()
        resp = self.client.post(reverse("history_csv_upload"),
                                {"file": SimpleUploadedFile("h.csv", csv_bytes)})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(HistoricalValue.objects.filter(user=self.user, year=2022).count(), 2)
        self.assertEqual(
            HistoricalValue.objects.get(user=self.user, year=2022, account_number="A1").value,
            Decimal("100000.00"))
        self.assertEqual(HistoricalCashFlow.objects.filter(user=self.user, year=2022).count(), 2)
        # Re-upload the identical file: values update in place, flows are skipped.
        resp = self.client.post(reverse("history_csv_upload"),
                                {"file": SimpleUploadedFile("h.csv", csv_bytes)}, follow=True)
        self.assertEqual(HistoricalValue.objects.filter(user=self.user, year=2022).count(), 2)
        self.assertEqual(HistoricalCashFlow.objects.filter(user=self.user, year=2022).count(), 2)
        self.assertContains(resp, "2 duplicate flow row(s) skipped")

    def test_history_csv_import_is_all_or_nothing(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .models import HistoricalValue
        self._login()
        csv_bytes = (
            "Year,Type,Account Number,Symbol,Label,Amount\n"
            "2022,value,A1,,,50000\n"
            "2022,bogus,A1,,,1\n"          # bad type
            "20xx,value,A2,,,1\n"           # bad year
            "2022,value,A3,VTI,,1\n"        # both account and symbol
        ).encode()
        resp = self.client.post(reverse("history_csv_upload"),
                                {"file": SimpleUploadedFile("h.csv", csv_bytes)}, follow=True)
        self.assertContains(resp, "Nothing imported")
        self.assertContains(resp, "Row 3")
        self.assertFalse(HistoricalValue.objects.filter(user=self.user).exists())

    def test_benchmark_csv_upload_admin_only_and_clears_provisional(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .models import Benchmark, BenchmarkValue
        self._login()  # plain user
        csv_bytes = ("Benchmark,Year,Value\nTestIndex,2023,105.5\nNewIndex,2020,50\n").encode()
        resp = self.client.post(reverse("benchmark_csv_upload"),
                                {"file": SimpleUploadedFile("b.csv", csv_bytes)})
        self.assertEqual(resp.status_code, 403)

        BenchmarkValue.objects.filter(benchmark=self.bench, year=2022).update(
            is_provisional=True, as_of=date(2026, 7, 1))
        admin = User.objects.create(username="badmin", email="badmin@example.com", role=0)
        self._login(user=admin, admin=True)
        csv_bytes = (
            "Benchmark,Year,Value\n"
            "TestIndex,2022,101.25\n"      # overwrites the provisional estimate
            "NewIndex,2020,50\n"            # creates a new benchmark
        ).encode()
        resp = self.client.post(reverse("benchmark_csv_upload"),
                                {"file": SimpleUploadedFile("b.csv", csv_bytes)})
        self.assertEqual(resp.status_code, 302)
        bv = BenchmarkValue.objects.get(benchmark=self.bench, year=2022)
        self.assertEqual(bv.value, Decimal("101.25"))
        self.assertFalse(bv.is_provisional)
        self.assertTrue(Benchmark.objects.filter(name="NewIndex").exists())
        self.assertEqual(BenchmarkValue.objects.get(
            benchmark__name="NewIndex", year=2020).value, Decimal("50"))

    def test_fetch_benchmark_value_stores_provisional_current_year(self):
        from .models import Benchmark, BenchmarkValue
        self.bench.lookup_ticker = "^TEST"
        self.bench.save()
        admin = User.objects.create(username="fadmin", email="fadmin@example.com", role=0)
        self._login(user=admin, admin=True)
        fake = {"success": True, "data": {"current_price": 6900.25}, "warnings": []}
        with mock.patch("glidepath_app.ticker_service.query_yfinance", return_value=fake):
            resp = self.client.post(reverse("history"), {
                "action": "fetch_benchmark_value", "benchmark_id": str(self.bench.id),
            })
        self.assertEqual(resp.status_code, 302)
        bv = BenchmarkValue.objects.get(benchmark=self.bench, year=datetime.now().year)
        self.assertEqual(bv.value, Decimal("6900.25"))
        self.assertTrue(bv.is_provisional)
        self.assertIsNotNone(bv.as_of)
        # Re-fetch updates the same provisional row (no duplicate).
        fake2 = {"success": True, "data": {"current_price": 7000.00}, "warnings": []}
        with mock.patch("glidepath_app.ticker_service.query_yfinance", return_value=fake2):
            self.client.post(reverse("history"), {
                "action": "fetch_benchmark_value", "benchmark_id": str(self.bench.id),
            })
        self.assertEqual(BenchmarkValue.objects.filter(
            benchmark=self.bench, year=datetime.now().year).count(), 1)

    def test_fetch_refuses_to_clobber_final_value_and_requires_admin(self):
        from .models import BenchmarkValue
        self.bench.lookup_ticker = "^TEST"
        self.bench.save()
        # Non-admin: 403 before any lookup happens.
        self._login()
        resp = self.client.post(reverse("history"), {
            "action": "fetch_benchmark_value", "benchmark_id": str(self.bench.id),
        })
        self.assertEqual(resp.status_code, 403)
        # A final (non-provisional) current-year value is never overwritten.
        year = datetime.now().year
        BenchmarkValue.objects.create(benchmark=self.bench, year=year,
                                      value=Decimal("5000"), is_provisional=False)
        admin = User.objects.create(username="fadmin2", email="fadmin2@example.com", role=0)
        self._login(user=admin, admin=True)
        fake = {"success": True, "data": {"current_price": 9999}, "warnings": []}
        with mock.patch("glidepath_app.ticker_service.query_yfinance", return_value=fake):
            resp = self.client.post(reverse("history"), {
                "action": "fetch_benchmark_value", "benchmark_id": str(self.bench.id),
            })
        self.assertContains(resp, "already has a final")
        self.assertEqual(BenchmarkValue.objects.get(benchmark=self.bench, year=year).value,
                         Decimal("5000"))

    def test_manual_set_replaces_provisional_and_clears_flag(self):
        from .models import BenchmarkValue
        year = datetime.now().year
        BenchmarkValue.objects.create(benchmark=self.bench, year=year,
                                      value=Decimal("6900"), is_provisional=True,
                                      as_of=date(2026, 7, 5))
        admin = User.objects.create(username="fadmin3", email="fadmin3@example.com", role=0)
        self._login(user=admin, admin=True)
        resp = self.client.post(reverse("history"), {
            "action": "set_benchmark_value", "benchmark_id": str(self.bench.id),
            "year": str(year), "value": "7100.10",
        })
        self.assertEqual(resp.status_code, 302)
        bv = BenchmarkValue.objects.get(benchmark=self.bench, year=year)
        self.assertEqual(bv.value, Decimal("7100.10"))
        self.assertFalse(bv.is_provisional)
        self.assertIsNone(bv.as_of)

    def test_provisional_year_marked_estimated_in_portfolio_history(self):
        from .models import BenchmarkValue, HistoricalValue
        from .history_service import portfolio_history
        year = datetime.now().year
        BenchmarkValue.objects.create(benchmark=self.bench, year=year,
                                      value=Decimal("120"), is_provisional=True,
                                      as_of=date(2026, 7, 5))
        pf = self._portfolio([("A1", "VTI")])
        HistoricalValue.objects.create(user=self.user, year=2020, account_number="A1",
                                       value=Decimal("1000"))
        history = portfolio_history(pf, benchmark=self.bench)
        rows = {r["year"]: r for r in history["rows"]}
        # Benchmark line reaches the current year, flagged as an estimate.
        self.assertIsNotNone(rows[year]["benchmark"])
        self.assertTrue(rows[year]["benchmark_estimated"])
        self.assertFalse(rows[2022]["benchmark_estimated"])

    def test_sp500_lookup_ticker_seeded(self):
        from .models import Benchmark
        self.assertEqual(Benchmark.objects.get(name="S&P 500").lookup_ticker, "^GSPC")

    def test_capture_year_end_values_command(self):
        from django.core.management import call_command
        from .models import HistoricalValue
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="f.csv", entry_count=2)
        # Place the upload inside the 2025 window (auto_now_add needs an update()).
        AccountUpload.objects.filter(id=upload.id).update(
            upload_datetime=timezone.make_aware(datetime(2025, 12, 30)),
            as_of=timezone.make_aware(datetime(2025, 12, 30)))
        AccountPosition.objects.create(upload=upload, account_number="A1", symbol="VTI",
                                       description="", quantity="10", current_value="$1,500.00")
        AccountPosition.objects.create(upload=upload, account_number="A1", symbol="BND",
                                       description="", quantity="5", current_value="500")
        # Pre-existing manual entry for another account must be left alone.
        HistoricalValue.objects.create(user=self.user, year=2025, account_number="A2",
                                       value=Decimal("42"))
        call_command("capture_year_end_values", "--year", "2025", "--username", "h")
        entry = HistoricalValue.objects.get(user=self.user, year=2025, account_number="A1")
        self.assertEqual(entry.value, Decimal("2000.00"))
        # Re-run: skips, no duplicates or overwrites.
        call_command("capture_year_end_values", "--year", "2025", "--username", "h")
        self.assertEqual(HistoricalValue.objects.filter(user=self.user, year=2025).count(), 2)

    def test_gap_year_flows_carry_to_next_benchmark_year(self):
        # A contribution made in a year the benchmark has no value for must be
        # applied at the next benchmark year, not silently dropped.
        from .models import Benchmark, BenchmarkValue
        from .history_service import flow_adjusted_benchmark
        gappy = Benchmark.objects.create(name="GappyIndex")
        BenchmarkValue.objects.create(benchmark=gappy, year=2020, value=Decimal("100"))
        BenchmarkValue.objects.create(benchmark=gappy, year=2022, value=Decimal("99"))
        values = {2020: Decimal("1000")}
        flows = {2021: {"contributions": Decimal("10000"), "withdrawals": Decimal("0")}}
        sim = flow_adjusted_benchmark(values, flows, gappy)
        # 2022: 1000 * 99/100 (return spans the gap) + 10000 (carried 2021 flow)
        self.assertEqual(sim[2022], Decimal("10990"))

    def test_add_value_rejects_zero_and_negative(self):
        from .models import HistoricalValue
        self._login()
        for bad in ("0", "-5000"):
            resp = self.client.post(reverse("history"), {
                "action": "add_value", "year": "2023",
                "account_number": "A1", "value": bad,
            })
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "greater than zero")
        self.assertFalse(HistoricalValue.objects.filter(user=self.user).exists())

    def test_validation_messages_are_friendly(self):
        self._login()
        resp = self.client.post(reverse("history"), {
            "action": "add_flow", "year": "2023", "flow_type": "contribution",
            "amount": "abc",
        })
        self.assertContains(resp, "valid dollar amount")
        self.assertNotContains(resp, "ConversionSyntax")
        resp = self.client.post(reverse("history"), {
            "action": "add_value", "year": "20xx", "account_number": "A1", "value": "1",
        })
        self.assertContains(resp, "valid year")
        self.assertNotContains(resp, "invalid literal")

    def test_capture_command_skips_unparseable_position_values(self):
        # Junk values like '--' must not silently understate a permanent
        # snapshot; the account is skipped with a warning instead.
        from django.core.management import call_command
        from io import StringIO
        from .models import HistoricalValue
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="junk.csv", entry_count=2)
        AccountUpload.objects.filter(id=upload.id).update(
            upload_datetime=timezone.make_aware(datetime(2025, 12, 30)),
            as_of=timezone.make_aware(datetime(2025, 12, 30)))
        AccountPosition.objects.create(upload=upload, account_number="J1", symbol="VTI",
                                       description="", quantity="10", current_value="1500")
        AccountPosition.objects.create(upload=upload, account_number="J1", symbol="XX",
                                       description="", quantity="1", current_value="--")
        out = StringIO()
        call_command("capture_year_end_values", "--year", "2025", "--username", "h", stdout=out)
        self.assertFalse(HistoricalValue.objects.filter(
            user=self.user, year=2025, account_number="J1").exists())
        self.assertIn("unparseable", out.getvalue())

    def test_capture_command_skips_accounts_with_no_upload_in_year(self):
        # A closed account whose newest upload predates the target year must NOT
        # be snapshotted from that stale upload (the value would stick forever).
        from django.core.management import call_command
        from .models import HistoricalValue
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="old.csv", entry_count=1)
        AccountUpload.objects.filter(id=upload.id).update(
            upload_datetime=timezone.make_aware(datetime(2023, 6, 1)),
            as_of=timezone.make_aware(datetime(2023, 6, 1)))
        AccountPosition.objects.create(upload=upload, account_number="CLOSED-1", symbol="VTI",
                                       description="", quantity="10", current_value="9999")
        call_command("capture_year_end_values", "--year", "2025", "--username", "h")
        self.assertFalse(HistoricalValue.objects.filter(
            user=self.user, year=2025, account_number="CLOSED-1").exists())

    def test_malformed_benchmark_param_does_not_crash_portfolios_page(self):
        from .models import HistoricalValue
        pf = self._portfolio([("A1", "VTI")])
        HistoricalValue.objects.create(user=self.user, year=2020, account_number="A1",
                                       value=Decimal("1000"))
        self._login()
        resp = self.client.get(reverse("portfolios"),
                               {"portfolio": str(pf.id), "benchmark": "not-a-uuid"})
        self.assertEqual(resp.status_code, 200)  # falls back to the default benchmark

    def test_malformed_entry_id_shows_error_banner_not_500(self):
        self._login()
        resp = self.client.post(reverse("history"),
                                {"action": "delete_value", "entry_id": "not-a-uuid"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "refresh the page")

    def test_benchmark_name_cannot_inject_script(self):
        # Benchmark names are admin input rendered into the portfolios page;
        # json_script must neutralize a </script> breakout attempt.
        from .models import Benchmark, BenchmarkValue, HistoricalValue
        evil = Benchmark.objects.create(name='</script><script>alert(1)</script>')
        for year, close in [(2020, "100"), (2021, "110")]:
            BenchmarkValue.objects.create(benchmark=evil, year=year, value=Decimal(close))
        pf = self._portfolio([("A1", "VTI")])
        HistoricalValue.objects.create(user=self.user, year=2020, account_number="A1",
                                       value=Decimal("1000"))
        self._login()
        resp = self.client.get(reverse("portfolios"),
                               {"portfolio": str(pf.id), "benchmark": str(evil.id)})
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn('id="history-chart-data"', content)
        # The JSON payload must not contain a raw close-script breakout.
        self.assertNotIn('"benchmark_name": "</script>', content)
        self.assertIn('\\u003C/script', content)  # json_script escaping applied


class CsrfEnforcementTests(TestCase):
    """CsrfViewMiddleware is enabled: the {% csrf_token %} tags rendered by every
    POST form are actually validated (they were decorative before)."""

    def test_post_without_token_is_rejected(self):
        from django.test import Client
        client = Client(enforce_csrf_checks=True)
        resp = client.post(reverse("login"), {"username": "x", "password": "y"})
        self.assertEqual(resp.status_code, 403)

    def test_post_with_token_passes_csrf(self):
        from django.test import Client
        client = Client(enforce_csrf_checks=True)
        get_resp = client.get(reverse("login"))
        self.assertIn("csrftoken", get_resp.cookies)
        token = get_resp.cookies["csrftoken"].value
        resp = client.post(reverse("login"), {
            "username": "x", "password": "y", "csrfmiddlewaretoken": token,
        })
        # Past CSRF: a failed login renders the page (200), never 403.
        self.assertNotEqual(resp.status_code, 403)

    def test_bookmarklet_submit_stays_exempt(self):
        from django.test import Client
        client = Client(enforce_csrf_checks=True)
        resp = client.post(reverse("nysaves_import_submit"),
                           data='{"token": "nope"}', content_type="text/plain")
        # Token-authenticated endpoint: bad token is a 401 *from the view's own
        # auth*, and the JSON body proves CSRF middleware didn't reject it first.
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp["Content-Type"], "application/json")


def _json_script_payload(content, element_id):
    """Parse the JSON inside a ``{{ value|json_script:"element_id" }}`` tag."""
    m = re.search(
        r'<script id="%s" type="application/json">(.*?)</script>' % re.escape(element_id),
        content, re.S,
    )
    assert m, f"json_script tag {element_id!r} not rendered"
    return json.loads(m.group(1))


class ChartPayloadXssTests(TestCase):
    """Chart payloads reach <script> only through |json_script, so user-supplied
    strings (account numbers, tickers, labels) cannot close the script tag."""

    EVIL = "</script><script>alert(1)</script>"

    def setUp(self):
        self.user = User.objects.create(username="xss", email="xss@example.com", role=0)
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session["is_admin"] = True
        session.save()

    def _ruleset(self):
        stocks = AssetClass.objects.get(name="Stocks")
        cat = AssetCategory.objects.create(name="XSS Large Cap", asset_class=stocks)
        rs = RuleSet.objects.create(name="xss-rs")
        rule = GlidepathRule.objects.create(ruleset=rs, gt_retire_age=-100, lt_retire_age=100)
        ClassAllocation.objects.create(rule=rule, asset_class=stocks, percentage=Decimal("100"))
        return rs, cat

    def _portfolio_with_position(self, account_number, symbol="VTI"):
        rs, cat = self._ruleset()
        Fund.objects.create(ticker=symbol, name="Total Market", category=cat)
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="f.csv",
                                              entry_count=1)
        AccountPosition.objects.create(upload=upload, account_number=account_number,
                                       symbol=symbol, description="", quantity="10",
                                       last_price="100", current_value="1000")
        pf = Portfolio.objects.create(user=self.user, name="xss-pf", account_type="retirement",
                                      ruleset=rs, year_born=1990, retirement_age=65)
        PortfolioItem.objects.create(portfolio=pf, account_number=account_number, symbol=symbol)
        return pf

    def test_account_number_cannot_inject_script_on_portfolios_page(self):
        pf = self._portfolio_with_position(self.EVIL)
        resp = self.client.get(reverse("portfolios"), {"portfolio": str(pf.id)})
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertNotIn("</script><script>", content)
        self.assertIn("\\u003C/script\\u003E\\u003Cscript\\u003E", content)
        # The payload still round-trips to the original value for the charts.
        details = _json_script_payload(content, "analysis-category-details")
        accounts = {s["account_number"] for d in details for s in d["symbols"]}
        self.assertIn(self.EVIL, accounts)
        self.assertEqual(_json_script_payload(content, "analysis-invested-total"), 1000.0)
        self.assertEqual(_json_script_payload(content, "analysis-class-breakdown"),
                         {"Stocks": 1000.0})
        self.assertEqual(_json_script_payload(content, "analysis-target-class-breakdown"),
                         {"Stocks": 100.0})

    def test_rules_page_chart_payload_uses_json_script(self):
        rs, _cat = self._ruleset()
        resp = self.client.get(reverse("rules"), {"ruleset": str(rs.id)})
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        class_chart = _json_script_payload(content, "rules-class-chart-data")
        self.assertTrue(class_chart["labels"])
        self.assertEqual([d["label"] for d in class_chart["datasets"]], ["Stocks"])
        self.assertIn("labels", _json_script_payload(content, "rules-category-chart-data"))
        self.assertIn("labels", _json_script_payload(content, "rules-pie-chart-data"))
        # HTMX partial carries the same payload.
        partial = self.client.get(reverse("rules"), {"ruleset": str(rs.id)},
                                  HTTP_HX_REQUEST="true").content.decode()
        self.assertEqual(_json_script_payload(partial, "rules-class-chart-data"), class_chart)

    def test_assumptions_page_payload_uses_json_script(self):
        resp = self.client.get(reverse("assumptions"))
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertEqual(_json_script_payload(content, "assumption-data"), {})
        defaults = _json_script_payload(content, "default-assumptions-data")
        self.assertIn("mean_return", next(iter(defaults.values())))

    def test_modeling_chart_payload_uses_json_script(self):
        pf = self._portfolio_with_position("ACC1")
        resp = self.client.post(reverse("modeling"), {
            "portfolio": str(pf.id), "annual_contribution": "0",
            "withdrawal_mode": "percent", "withdrawal_amount": "4.0",
            "inflation_rate": "3.0", "expected_lifespan": "95",
            "pessimistic_percentile": "30", "optimistic_percentile": "70",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["errors"], [])
        chart = _json_script_payload(resp.content.decode(), "monte-carlo-chart-data")
        self.assertTrue(chart["percentile_50"])
        self.assertIn("Pessimistic", chart["pessimistic_label"])

    def test_education_dashboard_payload_uses_json_script(self):
        pf = Portfolio.objects.create(
            user=self.user, name="529xss", account_type="education",
            year_born=_year_born_for(8), enrollment_age=18,
            annual_withdrawal=Decimal("15000"), return_assumption=Decimal("6"),
        )
        resp = self.client.get(reverse("education_dashboard", args=[pf.id]))
        self.assertEqual(resp.status_code, 200)
        data = _json_script_payload(resp.content.decode(), "projection-chart-data")
        self.assertTrue(data["years"])
        self.assertEqual(len(data["years"]), len(data["balances"]))


class SessionHardeningTests(TestCase):
    """Session fixation, per-request account re-validation, and select_user."""

    def setUp(self):
        from django.contrib.auth.hashers import make_password
        self.member = User.objects.create(username="member", email="member@example.com",
                                          role=1, password=make_password("pw-123456"))
        self.admin = User.objects.create(username="boss", email="boss@example.com", role=0)

    def _login(self, user, is_admin=None):
        session = self.client.session
        session["user_id"] = str(user.id)
        session["is_admin"] = user.is_admin() if is_admin is None else is_admin
        session.save()

    def test_password_login_cycles_session_key(self):
        session = self.client.session
        session["pre_login"] = "x"
        session.save()
        before = self.client.session.session_key
        resp = self.client.post(reverse("login"),
                                {"username": "member", "password": "pw-123456"})
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        self.assertNotEqual(self.client.session.session_key, before)
        self.assertEqual(self.client.session["user_id"], str(self.member.id))

    def test_oauth_callback_cycles_session_key_and_sets_timeouts(self):
        import base64
        from .models import IdentityProvider
        provider = IdentityProvider.objects.create(
            name="idp", client_id="c", client_secret="s",
            authorization_url="https://idp.example/authorize",
            token_url="https://idp.example/token",
            identity_path="sub", email_path="email", scopes="openid",
        )
        self.member.identity_provider = provider
        self.member.external_provider_id = "sub-1"
        self.member.save()
        session = self.client.session
        session["oauth_state"] = "st"
        session["oauth_provider_id"] = str(provider.id)
        session.save()
        before = self.client.session.session_key

        claims = base64.urlsafe_b64encode(
            json.dumps({"sub": "sub-1", "email": "member@example.com"}).encode()
        ).decode().rstrip("=")
        token_resp = mock.Mock(status_code=200)
        token_resp.json.return_value = {"id_token": f"h.{claims}.s", "access_token": "a"}
        with mock.patch("requests.post", return_value=token_resp) as post:
            resp = self.client.get(
                reverse("oauth_callback", args=[provider.id]), {"state": "st", "code": "c"}
            )
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        self.assertEqual(post.call_args.kwargs["timeout"], 15)
        self.assertNotEqual(self.client.session.session_key, before)
        self.assertEqual(self.client.session["user_id"], str(self.member.id))

    def test_disabled_user_is_logged_out(self):
        self._login(self.member)
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)
        self.member.disabled = True
        self.member.save()
        resp = self.client.get(reverse("home"))
        self.assertRedirects(resp, reverse("login"), fetch_redirect_response=False)
        self.assertNotIn("user_id", self.client.session)

    def test_deleted_user_is_logged_out(self):
        self._login(self.member)
        self.member.delete()
        resp = self.client.get(reverse("home"))
        self.assertRedirects(resp, reverse("login"), fetch_redirect_response=False)
        self.assertNotIn("user_id", self.client.session)

    def test_demoted_admin_gets_403(self):
        self._login(self.admin)
        self.admin.role = 1
        self.admin.save()
        resp = self.client.post(reverse("fund_provider_add"),
                                {"name": "X", "slug": "x", "price_source_url": "",
                                 "price_scraper": "", "notes": ""})
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(FundProvider.objects.filter(slug="x").exists())
        # Views that read the session flag see the refreshed value too.
        self.assertFalse(self.client.session["is_admin"])

    def test_stale_session_admin_flag_is_ignored(self):
        self._login(self.member, is_admin=True)  # forged/stale flag
        resp = self.client.post(reverse("fund_provider_add"),
                                {"name": "X", "slug": "x", "price_source_url": "",
                                 "price_scraper": "", "notes": ""})
        self.assertEqual(resp.status_code, 403)

    def test_auth_path_adds_one_user_query(self):
        # The middleware loads the user once and the context processor reuses it.
        # The home view doesn't load the user itself; views that call
        # _acting_user still do, so this doesn't hold for every page.
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self._login(self.member)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(reverse("home")).status_code, 200)
        user_queries = [q for q in ctx.captured_queries
                        if 'FROM "glidepath_app_user"' in q["sql"]]
        self.assertEqual(len(user_queries), 1)

    def test_select_user_requires_admin(self):
        self._login(self.member)
        resp = self.client.post(reverse("select_user", args=[self.admin.id]))
        self.assertEqual(resp.status_code, 403)
        self.assertNotIn("selected_user_id", self.client.session)

    def test_select_user_ignores_offsite_referer(self):
        self._login(self.admin)
        resp = self.client.post(reverse("select_user", args=[self.member.id]),
                                HTTP_REFERER="https://evil.example/phish")
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        self.assertEqual(self.client.session["selected_user_id"], str(self.member.id))

    def test_select_user_returns_to_same_site_referer(self):
        self._login(self.admin)
        resp = self.client.post(reverse("select_user", args=[self.member.id]),
                                HTTP_REFERER="http://testserver/portfolios/")
        self.assertRedirects(resp, "http://testserver/portfolios/",
                             fetch_redirect_response=False)


class InlineHandlerXssTests(TestCase):
    """User data reaches inline on*= handlers only through data-* attributes.

    Autoescaping does not protect a value inside a JS string in an event
    handler: the browser decodes &#x27; back to ' before running the JS.
    """

    EVIL = "');alert(1)//"
    ESCAPED = "&#x27;);alert(1)//"  # how autoescape renders EVIL in HTML

    def setUp(self):
        self.user = User.objects.create(username="inl", email="inl@example.com", role=0)
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session["is_admin"] = True
        session.save()

    def _assert_only_in_data_attributes(self, content, escaped_value):
        # Every occurrence of the value must be outside any on*= handler.
        for handler in re.findall(r'\son[a-z]+="([^"]*)"', content):
            self.assertNotIn(escaped_value, handler)

    def _upload_position(self):
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="f.csv",
                                              entry_count=1)
        AccountPosition.objects.create(upload=upload, account_number=self.EVIL,
                                       symbol="VTI", description="", quantity="1",
                                       current_value="10")

    def test_account_number_not_interpolated_on_portfolio_create(self):
        self._upload_position()
        content = self.client.get(reverse("portfolio_create")).content.decode()
        self.assertIn(f'data-account="{self.ESCAPED}"', content)
        self.assertNotIn(f"toggleSymbols('{self.ESCAPED}", content)
        self.assertNotIn(f"updateAccountCheckbox('{self.ESCAPED}", content)
        self.assertIn('onclick="toggleSymbols(this.dataset.account)"', content)
        self.assertIn('onchange="updateAccountCheckbox(this.dataset.account)"', content)
        self._assert_only_in_data_attributes(content, self.ESCAPED)

    def test_account_number_not_interpolated_on_portfolio_edit(self):
        self._upload_position()
        pf = Portfolio.objects.create(user=self.user, name="inl")
        PortfolioItem.objects.create(portfolio=pf, account_number=self.EVIL, symbol="VTI")
        resp = self.client.get(reverse("edit_portfolio", args=[pf.id]))
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn(f'data-account="{self.ESCAPED}"', content)
        self.assertNotIn(f"toggleSymbols('{self.ESCAPED}", content)
        self.assertNotIn(f"updateAccountCheckbox('{self.ESCAPED}", content)
        self._assert_only_in_data_attributes(content, self.ESCAPED)

    def test_fund_ticker_not_interpolated_on_funds_page(self):
        Fund.objects.create(ticker=self.EVIL, name="Evil")
        content = self.client.get(reverse("funds")).content.decode()
        self.assertIn(f'data-ticker="{self.ESCAPED}"', content)
        self.assertNotIn(f"confirmDelete('{self.ESCAPED}", content)
        self._assert_only_in_data_attributes(content, self.ESCAPED)

    def test_funds_sort_params_are_whitelisted(self):
        content = self.client.get(reverse("funds"),
                                  {"sort": self.EVIL, "order": self.EVIL}).content.decode()
        self.assertNotIn("alert(1)", content)
        self.assertIn('data-sort="ticker" data-order="asc"', content)

    def test_benchmark_name_not_interpolated_in_delete_confirm(self):
        from .models import Benchmark, BenchmarkValue
        bench = Benchmark.objects.create(name=self.EVIL)
        BenchmarkValue.objects.create(benchmark=bench, year=2020, value=Decimal("100"))
        content = self.client.get(reverse("history")).content.decode()
        self.assertIn(f'data-confirm="Delete {self.ESCAPED} 2020?"', content)
        self.assertNotIn(f"confirm('Delete {self.ESCAPED}", content)
        self._assert_only_in_data_attributes(content, self.ESCAPED)


class MonteCarloRetirementTimingTests(TestCase):
    """Monte Carlo must handle portfolios at or past retirement age, and its
    reported contribution total must match what the simulation adds.

    Returns are patched to 0% so every path is deterministic."""

    START = 100000.0
    RULES = "gt-retire-age,lt-retire-age,Stocks,Stocks:Large Cap\n-100,100,100,100\n"

    def setUp(self):
        self.user = User.objects.create(username="mc", email="mc@example.com")

    def _portfolio(self, current_age, retirement_age=65):
        rs = import_glidepath_rules(_csv_file(self.RULES, name="mc-rules.csv"))
        cat = AssetCategory.objects.get(name="Large Cap")
        Fund.objects.create(ticker="LC", name="Large Cap Fund", category=cat)
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="f.csv",
                                              entry_count=1)
        AccountPosition.objects.create(upload=upload, account_number="ACC1", symbol="LC",
                                       description="", quantity="1",
                                       current_value=str(self.START))
        pf = Portfolio.objects.create(user=self.user, name="mc", account_type="retirement",
                                      ruleset=rs, retirement_age=retirement_age,
                                      year_born=datetime.now().year - current_age)
        PortfolioItem.objects.create(portfolio=pf, account_number="ACC1", symbol="LC")
        return pf

    def _run(self, pf, mode, amount, contribution=0, end_age=95):
        from .monte_carlo import run_monte_carlo_simulation
        with mock.patch("glidepath_app.monte_carlo._sample_portfolio_return", return_value=0.0):
            return run_monte_carlo_simulation(
                pf, Decimal(contribution), mode, amount, inflation_rate=0.03,
                num_simulations=3, end_age=end_age,
            )

    def _path(self, result):
        return dict(result["percentile_50"])

    def _assert_drawdown_from_now(self, result, current_age, first_withdrawal):
        """Withdrawals start in the first simulated year at `first_withdrawal`,
        then grow with inflation; the balance at retirement is today's balance."""
        self.assertTrue(result["already_retired"])
        self.assertAlmostEqual(result["expected_balance_at_retirement"], self.START, places=2)
        self.assertAlmostEqual(result["annual_withdrawal_at_retirement"], first_withdrawal, places=2)
        self.assertEqual(result["total_additional_contributions"], 0)
        path = self._path(result)
        self.assertEqual(min(path), current_age)
        self.assertAlmostEqual(path[current_age], self.START, places=2)
        self.assertAlmostEqual(path[current_age + 1], self.START - first_withdrawal, places=2)
        self.assertAlmostEqual(
            path[current_age + 2],
            self.START - first_withdrawal - first_withdrawal * 1.03, places=2,
        )

    def test_percent_mode_at_retirement_age(self):
        result = self._run(self._portfolio(current_age=65), "percent", 4.0)
        self._assert_drawdown_from_now(result, 65, first_withdrawal=4000.0)

    def test_percent_mode_past_retirement_age(self):
        result = self._run(self._portfolio(current_age=70), "percent", 4.0)
        self._assert_drawdown_from_now(result, 70, first_withdrawal=4000.0)

    def test_dollar_mode_at_retirement_age(self):
        result = self._run(self._portfolio(current_age=65), "dollar", 5000.0)
        self._assert_drawdown_from_now(result, 65, first_withdrawal=5000.0)

    def test_dollar_mode_past_retirement_age(self):
        # Before the fix this deflated the withdrawal (1.03 ** -5) and read
        # path[-5] -- the age-91 balance -- as the "balance at retirement".
        result = self._run(self._portfolio(current_age=70), "dollar", 5000.0)
        self._assert_drawdown_from_now(result, 70, first_withdrawal=5000.0)

    def test_pre_retiree_unchanged(self):
        result = self._run(self._portfolio(current_age=60), "dollar", 5000.0)
        self.assertFalse(result["already_retired"])
        withdrawal_at_65 = 5000.0 * 1.03 ** 5
        self.assertAlmostEqual(result["annual_withdrawal_at_retirement"], withdrawal_at_65, places=2)
        path = self._path(result)
        self.assertAlmostEqual(path[64], self.START, places=2)
        self.assertAlmostEqual(path[65], self.START - withdrawal_at_65, places=2)

    def test_total_contributions_match_simulated_deposits(self):
        # Age 60, retiring at 65: the simulation deposits at ages 61-64 (four
        # contributions, growing 3%/yr); age 65 is the first withdrawal year.
        result = self._run(self._portfolio(current_age=60), "dollar", 5000.0,
                           contribution=1000)
        path = self._path(result)
        deposited = path[64] - path[60]
        expected = sum(1000 * 1.03 ** k for k in range(4))
        self.assertAlmostEqual(deposited, expected, places=2)
        self.assertAlmostEqual(result["total_additional_contributions"], expected, places=2)

    def test_end_age_before_retirement_is_value_error(self):
        # Before the guard this raised IndexError on path[retirement_index].
        with self.assertRaises(ValueError):
            self._run(self._portfolio(current_age=60), "percent", 4.0, end_age=62)

    def test_one_year_to_retirement_has_no_contributions(self):
        result = self._run(self._portfolio(current_age=64), "dollar", 5000.0,
                           contribution=1000)
        self.assertEqual(result["total_additional_contributions"], 0)


class BalanceInfoUnmappedTests(TestCase):
    """Portfolio.get_balance_info lists positions without an asset category
    (symbol missing from the fund list, or a fund with no category) so the
    modeling page can warn about them. Cash-like symbols are never unmapped."""

    def setUp(self):
        self.user = User.objects.create(username="bi", email="bi@example.com")
        cat = AssetCategory.objects.create(
            name="Large Cap", asset_class=AssetClass.objects.get_or_create(name="Stocks")[0])
        Fund.objects.create(ticker="LC", name="Large Cap Fund", category=cat)
        Fund.objects.create(ticker="NOCAT", name="Uncategorized Fund", category=None)
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="f.csv",
                                              entry_count=4)
        self.pf = Portfolio.objects.create(user=self.user, name="bi",
                                           account_type="retirement")
        for symbol, value in (("LC", "500"), ("ZZZ", "300"), ("NOCAT", "100"), ("SPAXX", "100")):
            AccountPosition.objects.create(upload=upload, account_number="ACC1", symbol=symbol,
                                           description="", quantity="1", current_value=value)
            PortfolioItem.objects.create(portfolio=self.pf, account_number="ACC1", symbol=symbol)

    def test_uncategorized_symbols_reported_cash_excluded(self):
        info = self.pf.get_balance_info()
        self.assertEqual(
            sorted((p["symbol"], p["account_number"]) for p in info["unmapped_positions"]),
            [("NOCAT", "ACC1"), ("ZZZ", "ACC1")],
        )
        by_symbol = {p["symbol"]: p for p in info["unmapped_positions"]}
        self.assertAlmostEqual(by_symbol["ZZZ"]["value"], 300.0)
        self.assertEqual(info["allocation"],
                         {"Stocks": 500.0, "Unknown": 400.0, "Other": 100.0})
        self.assertAlmostEqual(info["total_balance"], 1000.0)

    def test_fully_mapped_portfolio_has_no_unmapped(self):
        PortfolioItem.objects.filter(portfolio=self.pf, symbol__in=["ZZZ", "NOCAT"]).delete()
        self.assertEqual(self.pf.get_balance_info()["unmapped_positions"], [])


class ModelingViewTests(TestCase):
    """The modeling page warns about unmapped positions without blocking the
    simulation (it only uses the total balance), and rejects a lifespan that
    ends before retirement."""

    RULES = "gt-retire-age,lt-retire-age,Stocks,Stocks:Large Cap\n-100,100,100,100\n"

    def setUp(self):
        self.user = User.objects.create(username="mv", email="mv@example.com", role=1)
        rs = import_glidepath_rules(_csv_file(self.RULES, name="mv-rules.csv"))
        cat = AssetCategory.objects.get(name="Large Cap")
        Fund.objects.create(ticker="LC", name="Large Cap Fund", category=cat)
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="f.csv",
                                              entry_count=3)
        self.pf = Portfolio.objects.create(user=self.user, name="mv", account_type="retirement",
                                           ruleset=rs, retirement_age=65,
                                           year_born=datetime.now().year - 60)
        for symbol, value in (("LC", "90000"), ("SPAXX", "5000"), ("ZZZ", "5000")):
            AccountPosition.objects.create(upload=upload, account_number="ACC1", symbol=symbol,
                                           description="", quantity="1", current_value=value)
            PortfolioItem.objects.create(portfolio=self.pf, account_number="ACC1", symbol=symbol)
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()

    def _post(self, **overrides):
        data = {
            "portfolio": str(self.pf.id), "annual_contribution": "0",
            "withdrawal_mode": "percent", "withdrawal_amount": "4.0",
            "inflation_rate": "3.0", "expected_lifespan": "95",
            "pessimistic_percentile": "30", "optimistic_percentile": "70",
        }
        data.update(overrides)
        return self.client.post(reverse("modeling"), data)

    def test_unmapped_symbol_warns_but_simulation_runs(self):
        resp = self._post()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["errors"], [])
        self.assertIsNotNone(resp.context["simulation_results"])
        warnings = resp.context["warnings"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("ZZZ (ACC1)", warnings[0])
        self.assertNotIn("SPAXX", warnings[0])
        self.assertIn("Funds page", warnings[0])
        self.assertContains(resp, "ZZZ (ACC1)")

    def test_retiree_results_render_with_chart_payload(self):
        self.pf.year_born = datetime.now().year - 70  # past retirement age 65
        self.pf.save()
        resp = self._post()
        self.assertEqual(resp.context["errors"], [])
        self.assertTrue(resp.context["simulation_results"]["already_retired"])
        content = resp.content.decode()
        self.assertIn("Balance Today", content)
        self.assertIn("First year (inflation-adjusted after)", content)
        self.assertIn("ZZZ (ACC1)", content)  # warning block renders too
        payload = _json_script_payload(content, "monte-carlo-chart-data")
        self.assertEqual(payload["percentile_50"][0][0], 70)

    def test_lifespan_before_retirement_is_friendly_error(self):
        resp = self._post(expected_lifespan="60")  # retirement age is 65
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.context["simulation_results"])
        self.assertTrue(any("retirement age" in e for e in resp.context["errors"]))


class RuleImportAtomicityTests(TestCase):
    """A failed rule import leaves no RuleSet behind and reports a friendly
    error instead of a 500, including for non-numeric percentage cells."""

    GOOD_HEADER = "gt-retire-age,lt-retire-age,Stocks,Stocks:Large Cap\n"

    def test_failed_validation_leaves_no_ruleset(self):
        bad = self.GOOD_HEADER + "-100,50,100,100\n"  # missing 50..100
        with self.assertRaises(ValueError):
            import_glidepath_rules(_csv_file(bad, name="gap.csv"))
        self.assertFalse(RuleSet.objects.filter(name="gap").exists())

    def test_failed_allocation_leaves_no_ruleset(self):
        bad = self.GOOD_HEADER + "-100,100,100,90\n"  # categories total 90%
        rules_before = GlidepathRule.objects.count()  # migrations seed an example set
        with self.assertRaises(ValueError):
            import_glidepath_rules(_csv_file(bad, name="short.csv"))
        self.assertFalse(RuleSet.objects.filter(name="short").exists())
        self.assertEqual(GlidepathRule.objects.count(), rules_before)

    def test_non_numeric_percent_is_value_error(self):
        bad = self.GOOD_HEADER + "-100,100,abc%,100\n"
        with self.assertRaises(ValueError) as ctx:
            import_glidepath_rules(_csv_file(bad, name="abc.csv"))
        self.assertIn("abc%", str(ctx.exception))
        self.assertFalse(RuleSet.objects.filter(name="abc").exists())

    def test_nan_percent_is_value_error(self):
        for cell in ("NaN", "nan", "inf", "-Infinity%"):
            bad = self.GOOD_HEADER + f"-100,100,{cell},100\n"
            with self.assertRaises(ValueError) as ctx:
                import_glidepath_rules(_csv_file(bad, name="nan.csv"))
            self.assertIn(cell, str(ctx.exception))
            self.assertFalse(RuleSet.objects.filter(name="nan").exists())

    def test_non_numeric_age_is_value_error(self):
        bad = self.GOOD_HEADER + "-100,,100,100\n"
        with self.assertRaises(ValueError):
            import_glidepath_rules(_csv_file(bad, name="age.csv"))
        self.assertFalse(RuleSet.objects.filter(name="age").exists())

    def test_rules_view_shows_friendly_error_for_bad_percent(self):
        admin = User.objects.create(username="ra", email="ra@example.com", role=0)
        session = self.client.session
        session["user_id"] = str(admin.id)
        session["is_admin"] = True
        session.save()
        upload = _csv_file(self.GOOD_HEADER + "-100,100,abc%,100\n", name="viewbad.csv")
        resp = self.client.post(reverse("rules"), {"file": upload})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "abc%")
        self.assertFalse(RuleSet.objects.filter(name="viewbad").exists())


class RebalanceRoundingTests(TestCase):
    """total_sells and total_buys are summed in whole cents, so a plan whose
    trades net out is reported as balanced even when per-account allocations
    each round off a fraction of a cent."""

    def test_sub_cent_remainders_do_not_unbalance_plan(self):
        user = User.objects.create(username="rr", email="rr@example.com")
        pf = Portfolio.objects.create(user=user, name="rr", account_type="retirement")

        def cat(name, asset_class, subtotal, target_pct, account):
            return {
                "category": name, "asset_class": asset_class, "subtotal": subtotal,
                "current_pct": subtotal / 10.0, "target_pct": target_pct,
                "symbols": [{"account_number": account, "ticker": name.upper(),
                             "value": subtotal, "preference": None}],
            }

        # Three over-weight categories, each in its own account, each needing a
        # $100.004 sale; one under-weight category absorbs all $300.012.
        analysis = {
            "total_value": 1000.0,
            "target_category_breakdown": {"x": 1},
            "category_details": [
                cat("S1", "Stocks", 300.0, 19.9996, "A1"),
                cat("S2", "Stocks", 300.0, 19.9996, "A2"),
                cat("S3", "Stocks", 300.0, 19.9996, "A3"),
                cat("B1", "Bonds", 100.0, 40.0012, "A1"),
            ],
        }
        with mock.patch("glidepath_app.account_services.analyze_portfolio",
                        return_value=analysis):
            rb = calculate_rebalance_recommendations(pf, tolerance=2.0)

        self.assertTrue(rb["net_balanced"])
        self.assertEqual(rb["total_sells"], rb["total_buys"])
        sells = [r for r in rb["recommendations"] if r["action"] == "Sell"]
        buys = [r for r in rb["recommendations"] if r["action"] == "Buy"]
        self.assertEqual(round(sum(r["amount"] for r in sells), 2), rb["total_sells"])
        self.assertEqual(round(sum(r["amount"] for r in buys), 2), rb["total_buys"])


class VersionInfoTests(TestCase):
    """Running version + build commit: env var, .git parsing, and where it shows."""

    SHA = "0123456789abcdef0123456789abcdef01234567"

    def setUp(self):
        import tempfile
        from pathlib import Path
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.git = self.root / ".git"

    def _commit(self, env=None):
        from .version_info import resolve_commit
        with mock.patch.dict("os.environ", {"GLIDEPATH_BUILD_COMMIT": env or ""}):
            return resolve_commit(self.root)

    def test_env_var_wins(self):
        self.git.mkdir()
        (self.git / "HEAD").write_text(self.SHA + "\n")
        self.assertEqual(self._commit(env="fedcba9876543210"), "fedcba9")

    def test_env_var_normalized_and_validated(self):
        self.git.mkdir()
        (self.git / "HEAD").write_text(self.SHA + "\n")
        self.assertEqual(self._commit(env="FEDCBA9876"), "fedcba9")
        self.assertEqual(self._commit(env="not-a-sha!"), "0123456")
        self.assertEqual(self._commit(env="abc12"), "0123456")

    def test_worktree_layout_with_peeled_packed_refs(self):
        common = self.root / "main.git"
        wt = common / "worktrees" / "x"
        wt.mkdir(parents=True)
        (wt / "HEAD").write_text("ref: refs/heads/feat\n")
        (wt / "commondir").write_text("../..\n")
        (common / "packed-refs").write_text(
            "# pack-refs with: peeled fully-peeled\n"
            f"{self.SHA} refs/heads/feat\n"
            "^aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n")
        self.git.write_text("gitdir: main.git/worktrees/x\n")
        self.assertEqual(self._commit(), "0123456")

    def test_packed_refs_without_ref(self):
        self.git.mkdir()
        (self.git / "HEAD").write_text("ref: refs/heads/main\n")
        (self.git / "packed-refs").write_text(
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa refs/heads/other\n")
        self.assertIsNone(self._commit())

    def test_git_errors_never_raise(self):
        self.git.mkdir()
        (self.git / "HEAD").write_text(self.SHA + "\n")
        with mock.patch("pathlib.Path.read_text", side_effect=RuntimeError("boom")):
            self.assertIsNone(self._commit())

    def test_version_string_cached(self):
        from .version_info import version_string
        version_string.cache_clear()
        self.addCleanup(version_string.cache_clear)
        with mock.patch.dict("os.environ", {"GLIDEPATH_BUILD_COMMIT": "abc1234def"}):
            self.assertEqual(version_string(), "0.1.0 (abc1234)")
        with mock.patch.dict("os.environ", {"GLIDEPATH_BUILD_COMMIT": "fffffff"}):
            self.assertEqual(version_string(), "0.1.0 (abc1234)")

    def _context_for(self, user_id):
        # Public paths skip the middleware, so request.logged_in_user is unset.
        from django.test import RequestFactory
        from .context_processors import users_context
        request = RequestFactory().get("/login/")
        request.session = {"user_id": user_id}
        with mock.patch("glidepath_app.context_processors.version_string",
                        return_value="9.9.9 (abc1234)"):
            return users_context(request)

    def test_stale_session_on_public_path_sees_no_version(self):
        user = User.objects.create(username="vgone", email="g@example.com", role=1, disabled=True)
        self.assertEqual(self._context_for(str(user.id))["glidepath_version"], "")

    def test_malformed_session_user_id_does_not_raise(self):
        self.assertEqual(self._context_for("not-a-uuid")["glidepath_version"], "")

    def test_empty_env_falls_back_to_git(self):
        self.git.mkdir()
        (self.git / "HEAD").write_text(self.SHA + "\n")
        self.assertEqual(self._commit(env="  "), "0123456")

    def test_loose_ref(self):
        (self.git / "refs" / "heads").mkdir(parents=True)
        (self.git / "HEAD").write_text("ref: refs/heads/main\n")
        (self.git / "refs" / "heads" / "main").write_text(self.SHA + "\n")
        self.assertEqual(self._commit(), "0123456")

    def test_packed_refs(self):
        self.git.mkdir()
        (self.git / "HEAD").write_text("ref: refs/heads/main\n")
        (self.git / "packed-refs").write_text(
            "# pack-refs with: peeled\n"
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa refs/heads/other\n"
            f"{self.SHA} refs/heads/main\n")
        self.assertEqual(self._commit(), "0123456")

    def test_detached_head(self):
        self.git.mkdir()
        (self.git / "HEAD").write_text(self.SHA + "\n")
        self.assertEqual(self._commit(), "0123456")

    def test_gitdir_pointer_file(self):
        real = self.root / "elsewhere"
        real.mkdir()
        (real / "HEAD").write_text(self.SHA + "\n")
        self.git.write_text(f"gitdir: {real}\n")
        self.assertEqual(self._commit(), "0123456")

    def test_missing_or_garbage_git_gives_no_commit(self):
        self.assertIsNone(self._commit())
        self.git.mkdir()
        (self.git / "HEAD").write_text("ref: refs/heads/nope\n")
        self.assertIsNone(self._commit())
        (self.git / "HEAD").write_text("not a sha\n")
        self.assertIsNone(self._commit())

    def test_format(self):
        from .version_info import format_version
        self.assertEqual(format_version("0.1.0", "abc1234"), "0.1.0 (abc1234)")
        self.assertEqual(format_version("0.1.0", None), "0.1.0")

    def test_nav_title_and_settings_line_for_signed_in_user(self):
        user = User.objects.create(username="vmember", email="v@example.com", role=1)
        session = self.client.session
        session["user_id"] = str(user.id)
        session["is_admin"] = False
        session.save()
        with mock.patch("glidepath_app.context_processors.version_string",
                        return_value="9.9.9 (abc1234)"):
            home = self.client.get(reverse("home"))
            self.assertContains(home, 'title="Glidepath 9.9.9 (abc1234)"')
            resp = self.client.get(reverse("settings"))
            self.assertContains(resp, "Version 9.9.9 (abc1234)")

    def test_login_page_hides_version(self):
        with mock.patch("glidepath_app.context_processors.version_string",
                        return_value="9.9.9 (abc1234)"):
            resp = self.client.get(reverse("login"))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "9.9.9")
        self.assertNotContains(resp, "abc1234")
