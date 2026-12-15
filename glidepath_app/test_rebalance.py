"""Rebalance tests: pending activity (#118)."""

from decimal import Decimal
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from .account_services import (
    calculate_rebalance_recommendations, get_portfolio_analysis,
    is_pending_activity_symbol,
)
from .models import (
    AccountPosition, AccountUpload, AssetCategory, Fund, FundProvider, Portfolio,
    PortfolioItem, User, VirtualFund, VirtualFundComposition,
)
from .services import import_glidepath_rules

RULES = (
    "gt-retire-age,lt-retire-age,Stocks,Bonds,Stocks:Large Cap,Bonds:Govt\n"
    "-100,100,60,40,60,40\n"
)


def build_portfolio(user, positions, account="ACC1"):
    """positions: (symbol, category_name or None, value, create_fund)."""
    rs = import_glidepath_rules(SimpleUploadedFile("r.csv", RULES.encode(), content_type="text/csv"))
    upload = AccountUpload.objects.create(
        user=user, file_datetime="x", upload_type="fidelity", filename="f.csv",
        entry_count=len(positions))
    pf = Portfolio.objects.create(user=user, name="pf", account_type="retirement",
                                  ruleset=rs, year_born=1990, retirement_age=65)
    for symbol, category_name, value, create_fund in positions:
        if create_fund:
            category = AssetCategory.objects.filter(name=category_name).first()
            Fund.objects.create(ticker=symbol, name=symbol, category=category)
        AccountPosition.objects.create(
            upload=upload, account_number=account, symbol=symbol,
            description="", quantity="1", current_value=str(value))
        PortfolioItem.objects.create(portfolio=pf, account_number=account, symbol=symbol)
    return pf


class PendingActivityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="pa", email="pa@example.com")

    def _portfolio(self):
        # Balanced 60/40 holdings plus a negative Fidelity "Pending activity" row.
        return build_portfolio(self.user, [
            ("LC", "Large Cap", 6000, True),
            ("GV", "Govt", 4000, True),
            ("PendingActivity", None, -1500, False),
        ])

    def test_symbol_detection(self):
        self.assertTrue(is_pending_activity_symbol("PendingActivity"))
        self.assertTrue(is_pending_activity_symbol("Pending Activity"))
        self.assertFalse(is_pending_activity_symbol("LC"))

    def test_analysis_excludes_pending_activity(self):
        a = get_portfolio_analysis(self._portfolio())
        self.assertEqual(a["total_value"], 10000.0)
        self.assertNotIn("Unknown", a["category_breakdown"])
        self.assertEqual([c["category"] for c in a["category_details"] if c["category"] == "Unknown"], [])
        self.assertEqual(len(a["pending_activity"]), 1)
        self.assertEqual(a["pending_activity"][0]["value"], -1500.0)

    def test_rebalance_does_not_buy_unknown(self):
        rb = calculate_rebalance_recommendations(self._portfolio(), tolerance=2.0)
        self.assertEqual(rb["recommendations"], [])
        self.assertTrue(rb["net_balanced"])


def _cat(name, asset_class, subtotal, target_pct, holdings):
    return {
        "category": name, "asset_class": asset_class, "subtotal": subtotal,
        "current_pct": subtotal / 10.0, "target_pct": target_pct,
        "symbols": [{"account_number": a, "ticker": name.upper(), "value": v,
                     "preference": None} for a, v in holdings],
    }


class CappedSellTests(TestCase):
    """#124: reported totals derive from the allocations actually shown."""

    def setUp(self):
        user = User.objects.create(username="cs", email="cs@example.com")
        self.pf = Portfolio.objects.create(user=user, name="cs", account_type="retirement")

    def _run(self, categories):
        analysis = {"total_value": 1000.0, "target_category_breakdown": {"x": 1},
                    "category_details": categories}
        with mock.patch("glidepath_app.account_services.get_portfolio_analysis",
                        return_value=analysis):
            return calculate_rebalance_recommendations(self.pf, tolerance=2.0)

    def test_sell_amount_is_capped_by_holdings(self):
        # S1 must shed $300 but the accounts only hold $200 of it (a negative
        # holding elsewhere), so only $200 can be sold and bought.
        rb = self._run([
            _cat("S1", "Stocks", 300.0, 0.0, [("A1", 200.0)]),
            _cat("B1", "Bonds", 100.0, 40.0, [("A1", 100.0)]),
            _cat("B2", "Bonds", 600.0, 60.0, [("A1", 600.0)]),
        ])
        sells = [r for r in rb["recommendations"] if r["action"] == "Sell"]
        self.assertEqual(len(sells), 1)
        shown = round(sum(a["amount"] for a in sells[0]["account_allocations"]), 2)
        self.assertEqual(shown, 200.0)
        self.assertEqual(sells[0]["amount"], shown)
        self.assertEqual(rb["total_sells"], shown)
        self.assertEqual(rb["total_sells"], rb["total_buys"])
        self.assertTrue(rb["net_balanced"])

    def test_negative_account_balance_is_never_sold_regression_guard(self):
        # Guard only: passed before the capping fix too.
        rb = self._run([
            _cat("S1", "Stocks", 300.0, 0.0, [("A1", 400.0), ("A2", -100.0)]),
            _cat("B1", "Bonds", 100.0, 40.0, [("A1", 100.0)]),
            _cat("B2", "Bonds", 600.0, 60.0, [("A1", 600.0)]),
        ])
        for rec in rb["recommendations"]:
            for alloc in rec["account_allocations"]:
                self.assertGreater(alloc["amount"], 0)
        self.assertTrue(rb["net_balanced"])


class SplitRoundingTests(TestCase):
    """#124: a 529 holding split across categories keeps its whole-cent total."""

    def test_virtual_fund_portions_sum_to_position_value(self):
        user = User.objects.create(username="sr", email="sr@example.com")
        rs = import_glidepath_rules(SimpleUploadedFile("r.csv", (
            "gt-retire-age,lt-retire-age,Stocks,Bonds,Stocks:Large Cap,Stocks:Small Cap,Bonds:Govt\n"
            "-100,100,60,40,30,30,40\n").encode(), content_type="text/csv"))
        provider = FundProvider.objects.create(name="P", slug="p")
        vf = VirtualFund.objects.create(provider=provider, name="Mix", slug="mix")
        for i, (cat, pct) in enumerate([("Large Cap", "33.33"), ("Small Cap", "33.33"),
                                        ("Govt", "33.34")], start=1):
            VirtualFundComposition.objects.create(
                virtual_fund=vf, asset_category=AssetCategory.objects.get(name=cat),
                percentage=Decimal(pct), preference=i)
        upload = AccountUpload.objects.create(user=user, file_datetime="x", upload_type="nysaves",
                                              filename="n.csv", entry_count=1)
        AccountPosition.objects.create(upload=upload, account_number="N1", symbol="mix",
                                       description="", quantity="1", current_value="10.00",
                                       virtual_fund=vf)
        pf = Portfolio.objects.create(user=user, name="sr", account_type="retirement",
                                      ruleset=rs, year_born=1990, retirement_age=65)
        PortfolioItem.objects.create(portfolio=pf, account_number="N1", symbol="mix")

        a = get_portfolio_analysis(pf)
        parts = [Decimal(str(s["value"])) for c in a["category_details"] for s in c["symbols"]]
        self.assertEqual(sum(parts), Decimal("10.00"))
        subtotals = [Decimal(str(c["subtotal"])) for c in a["category_details"]]
        self.assertEqual(sum(subtotals), Decimal("10.00"))


class SplitToCentsTests(TestCase):
    def _check(self, total, portions):
        from .account_services import _split_to_cents
        parts = _split_to_cents(Decimal(total), [Decimal(p) for p in portions])
        self.assertEqual(sum(parts), Decimal(total))
        self.assertTrue(all(p >= 0 for p in parts))
        return parts

    def test_portions_summing_to_98_percent(self):
        self.assertEqual(self._check("1000.00", ["580", "400"]),
                         [Decimal("591.84"), Decimal("408.16")])

    def test_portions_summing_to_102_percent(self):
        self._check("1000.00", ["600", "420"])

    def test_zero_portions(self):
        self._check("5.00", ["0", "0"])

    def test_half_cent_holding_agrees_with_total(self):
        # A $10.005 units-only holding is rounded once, then split.
        from .models import FundProvider
        user = User.objects.create(username="hc", email="hc@example.com")
        rs = import_glidepath_rules(SimpleUploadedFile("r.csv", (
            "gt-retire-age,lt-retire-age,Stocks,Bonds,Stocks:Large Cap,Bonds:Govt\n"
            "-100,100,50,50,50,50\n").encode(), content_type="text/csv"))
        vf = VirtualFund.objects.create(provider=FundProvider.objects.create(name="P", slug="p"),
                                        name="Half", slug="half")
        for i, cat in enumerate(["Large Cap", "Govt"], start=1):
            VirtualFundComposition.objects.create(
                virtual_fund=vf, asset_category=AssetCategory.objects.get(name=cat),
                percentage=Decimal("50"), preference=i)
        upload = AccountUpload.objects.create(user=user, file_datetime="x", upload_type="nysaves",
                                              filename="n.csv", entry_count=1)
        AccountPosition.objects.create(upload=upload, account_number="N1", symbol="half",
                                       description="", quantity="1", current_value="10.005",
                                       virtual_fund=vf)
        pf = Portfolio.objects.create(user=user, name="hc", account_type="retirement",
                                      ruleset=rs, year_born=1990, retirement_age=65)
        PortfolioItem.objects.create(portfolio=pf, account_number="N1", symbol="half")
        a = get_portfolio_analysis(pf)
        parts = [Decimal(str(s["value"])) for c in a["category_details"] for s in c["symbols"]]
        self.assertEqual(sum(parts), Decimal(str(a["total_value"])))
        self.assertEqual(sum(parts), Decimal("10.01"))
