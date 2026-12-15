"""Rebalance tests: pending activity (#118)."""

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from .account_services import (
    calculate_rebalance_recommendations, get_portfolio_analysis,
    is_pending_activity_symbol,
)
from .models import (
    AccountPosition, AccountUpload, AssetCategory, Fund, Portfolio,
    PortfolioItem, User,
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
        # Total matches the account total (pending included); allocation uses
        # the invested total without it.
        self.assertEqual(a["total_value"], 8500.0)
        self.assertEqual(a["invested_total"], 10000.0)
        self.assertEqual(a["pending_total"], -1500.0)
        self.assertNotIn("Unknown", a["category_breakdown"])
        self.assertEqual([c["category"] for c in a["category_details"] if c["category"] == "Unknown"], [])
        self.assertEqual(len(a["pending_activity"]), 1)
        self.assertEqual(a["pending_activity"][0]["value"], -1500.0)

    def test_negative_unmapped_row_is_never_bought(self):
        pf = build_portfolio(self.user, [
            ("LC", "Large Cap", 6000, True),
            ("GV", "Govt", 4000, True),
            ("MARGINCASH", None, -1500, False),
        ])
        rb = calculate_rebalance_recommendations(pf, tolerance=2.0)
        for r in rb["recommendations"]:
            self.assertNotIn(r["category"], ("Unknown", "Other"))
            self.assertNotEqual(r["action"] == "Buy" and r["category"], "Unknown")
        self.assertTrue(rb["notes"])

    def test_rebalance_does_not_buy_unknown(self):
        rb = calculate_rebalance_recommendations(self._portfolio(), tolerance=2.0)
        self.assertEqual(rb["recommendations"], [])
        self.assertTrue(rb["net_balanced"])
