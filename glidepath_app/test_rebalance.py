"""Rebalance tests: pending activity and unmapped balances (#118)."""

import csv
import json
import re
from io import StringIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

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
    """positions: (symbol, category_name or None, value, create_fund[, account])."""
    rs = import_glidepath_rules(SimpleUploadedFile("r.csv", RULES.encode(), content_type="text/csv"))
    upload = AccountUpload.objects.create(
        user=user, file_datetime="x", upload_type="fidelity", filename="f.csv",
        entry_count=len(positions))
    pf = Portfolio.objects.create(user=user, name="pf", account_type="retirement",
                                  ruleset=rs, year_born=1990, retirement_age=65)
    for symbol, category_name, value, create_fund, *acct in positions:
        acct = acct[0] if acct else account
        if create_fund:
            category = AssetCategory.objects.filter(name=category_name).first()
            Fund.objects.get_or_create(ticker=symbol, defaults={"name": symbol, "category": category})
        AccountPosition.objects.create(
            upload=upload, account_number=acct, symbol=symbol,
            description="", quantity="1", current_value=str(value))
        PortfolioItem.objects.create(portfolio=pf, account_number=acct, symbol=symbol)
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


def plan(rb):
    """Recommendations as comparable (action, category, cents) tuples."""
    return sorted((r["action"], r["category"], round(r["amount"] * 100)) for r in rb["recommendations"])


class AllocationInvariantTests(TestCase):
    """Whatever is excluded from the allocation base, the numbers shown agree.

    For every scenario: the category percentages sum to 100% of the base, the
    base plus the excluded amounts is the account total, no trade has a negative
    amount or buys an unmapped bucket, and a plan is labelled balanced exactly
    when its sells equal its buys.
    """

    LC_GV = [("LC", "Large Cap", 6000, True), ("GV", "Govt", 4000, True)]
    PENDING = ("PendingActivity", None, -1500, False)
    MARGIN = ("MARGINCASH", None, -1500, False)
    UNMAPPED = ("XYZ", None, 1000, False)

    def setUp(self):
        self.user = User.objects.create(username="inv", email="inv@example.com")

    def _run(self, positions, tolerance=2.0):
        pf = build_portfolio(self.user, positions)
        a = get_portfolio_analysis(pf)
        rb = calculate_rebalance_recommendations(pf, tolerance=tolerance)
        self._check_invariants(a, rb)
        return a, rb

    def _check_invariants(self, a, rb):
        base = a["invested_total"]
        details = a["category_details"]
        self.assertAlmostEqual(sum(c["subtotal"] for c in details), base, places=2)
        if base > 0:
            self.assertAlmostEqual(sum(c["current_pct"] for c in details), 100.0, delta=0.05)
        excluded = a["pending_total"] + a.get("unmapped_negative_total", 0.0)
        self.assertAlmostEqual(base + excluded, a["total_value"], places=2)
        for r in rb["recommendations"]:
            self.assertGreater(r["amount"], 0)
            for alloc in r["account_allocations"]:
                self.assertGreater(alloc["amount"], 0)
            if r["action"] == "Buy":
                self.assertNotIn(r["category"], ("Unknown", "Other"))
        self.assertEqual(rb["net_balanced"], rb["total_sells"] == rb["total_buys"])
        # These scenarios all have targets that sum to 100%, so a cash-neutral
        # plan always exists: never report an unbalanced one.
        self.assertTrue(rb["net_balanced"], rb)

    def _shares(self, a):
        return {c["category"]: c["current_pct"] for c in a["category_details"]}

    def test_pending_only(self):
        a, rb = self._run(self.LC_GV + [self.PENDING])
        self.assertEqual(self._shares(a), {"Large Cap": 60.0, "Govt": 40.0})
        self.assertEqual(plan(rb), [])

    def test_negative_unmapped_is_left_out_of_the_base(self):
        a, rb = self._run(self.LC_GV + [self.MARGIN])
        self.assertEqual(a["total_value"], 8500.0)
        self.assertEqual(a["invested_total"], 10000.0)
        self.assertEqual(a["unmapped_negative_total"], -1500.0)
        self.assertEqual(self._shares(a), {"Large Cap": 60.0, "Govt": 40.0})
        self.assertEqual(plan(rb), [])
        self.assertTrue(any("1,500.00" in n and "unmapped" in n for n in rb["notes"]), rb["notes"])

    def test_negative_unmapped_does_not_change_a_real_plan(self):
        # Same plan as 7000/3000 with no margin row: sell $1,000 LC, buy $1,000 Govt.
        a, rb = self._run([("LC", "Large Cap", 7000, True), ("GV", "Govt", 3000, True), self.MARGIN])
        self.assertEqual(plan(rb), [("Buy", "Govt", 100000), ("Sell", "Large Cap", 100000)])

    def test_positive_unmapped_is_sold_to_fund_buys(self):
        # Behavior on main: Unknown has a 0% target, so beyond tolerance it is
        # sold and the proceeds buy the underweight categories.
        a, rb = self._run(self.LC_GV + [self.UNMAPPED])
        self.assertEqual(a["invested_total"], 11000.0)
        self.assertEqual(plan(rb), [
            ("Buy", "Govt", 40000), ("Buy", "Large Cap", 60000), ("Sell", "Unknown", 100000)])

    def test_positive_other_is_sold_to_fund_buys(self):
        a, rb = self._run(self.LC_GV + [("OTH", None, 1000, True)])
        self.assertEqual(plan(rb), [
            ("Buy", "Govt", 40000), ("Buy", "Large Cap", 60000), ("Sell", "Other", 100000)])

    def test_positive_and_negative_unmapped(self):
        # The margin row is left out; the $1,000 unmapped holding is still sold.
        a, rb = self._run(self.LC_GV + [self.MARGIN, self.UNMAPPED])
        self.assertEqual(a["invested_total"], 11000.0)
        self.assertEqual(a["total_value"], 9500.0)
        self.assertEqual(plan(rb), [
            ("Buy", "Govt", 40000), ("Buy", "Large Cap", 60000), ("Sell", "Unknown", 100000)])

    def test_pending_and_negative_and_positive_unmapped(self):
        a, rb = self._run(self.LC_GV + [self.PENDING, self.MARGIN, self.UNMAPPED])
        self.assertEqual(a["total_value"], 8000.0)
        self.assertEqual(a["invested_total"], 11000.0)
        self.assertEqual(plan(rb), [
            ("Buy", "Govt", 40000), ("Buy", "Large Cap", 60000), ("Sell", "Unknown", 100000)])

    def test_negative_unmapped_in_its_own_account(self):
        a, rb = self._run(self.LC_GV + [("MARGINCASH", None, -1500, False, "ACC2")])
        self.assertEqual(plan(rb), [])


def _login(client, user):
    session = client.session
    session["user_id"] = str(user.id)
    session.save()


def _json_script(content, element_id):
    m = re.search(r'<script id="%s" type="application/json">(.*?)</script>' % re.escape(element_id),
                  content, re.S)
    return json.loads(m.group(1)) if m else None


class ExcludedBalanceDisplayTests(TestCase):
    """The page, the CSV export and the modeling balance agree on the totals."""

    def setUp(self):
        self.user = User.objects.create(username="disp", email="disp@example.com")
        self.pf = build_portfolio(self.user, [
            ("LC", "Large Cap", 6000, True),
            ("GV", "Govt", 4000, True),
            ("PendingActivity", None, -500, False),
            ("MARGINCASH", None, -1500, False),
        ])
        _login(self.client, self.user)

    def test_page_json_ids_are_unambiguous(self):
        content = self.client.get(reverse("portfolios"), {"portfolio": str(self.pf.id)}).content.decode()
        self.assertEqual(_json_script(content, "analysis-invested-total"), 10000.0)
        self.assertEqual(_json_script(content, "analysis-account-total"), 8000.0)
        self.assertIsNone(_json_script(content, "analysis-total-value"))
        self.assertIn("readJsonScript('analysis-invested-total')", content)

    def test_page_notes_the_unmapped_negative_balance(self):
        content = self.client.get(reverse("portfolios"), {"portfolio": str(self.pf.id)}).content.decode()
        self.assertIn("unmapped negative balance (not allocated or rebalanced)", content)
        self.assertIn("MARGINCASH", content)

    def test_csv_export_carries_invested_excluded_and_account_totals(self):
        resp = self.client.get(reverse("download_portfolio_csv", args=[self.pf.id]))
        rows = {r[0]: r for r in csv.reader(StringIO(resp.content.decode())) if r}
        self.assertEqual(rows["Invested Total"][2], "$10000.00")
        self.assertEqual(rows["Invested Total"][3], "100.00%")
        self.assertEqual(rows["Pending Activity (not allocated)"][2], "-$500.00")
        self.assertEqual(rows["Unmapped Negative Balance (not allocated)"][2], "-$1500.00")
        self.assertEqual(rows["Total Portfolio Value"][2], "$8000.00")

    def test_modeling_balance_reports_unmapped_negative(self):
        info = self.pf.get_balance_info()
        self.assertEqual(info["total_balance"], 8000.0)
        self.assertEqual(info["unmapped_negative_total"], -1500.0)
        self.assertIn("MARGINCASH", [p["symbol"] for p in info["unmapped_positions"]])


class ExcludedBalancesOutweighHoldingsTests(TestCase):
    """Margin debit and pending activity larger than the holdings: the account
    total is negative, but the holdings are still analyzed and the excluded
    amounts are still shown."""

    def setUp(self):
        self.user = User.objects.create(username="neg", email="neg@example.com")
        _login(self.client, self.user)

    def _page(self, pf):
        return self.client.get(reverse("portfolios"), {"portfolio": str(pf.id)}).content.decode()

    def test_holdings_are_analyzed_when_account_total_is_negative(self):
        pf = build_portfolio(self.user, [
            ("LC", "Large Cap", 600, True),
            ("GV", "Govt", 400, True),
            ("PendingActivity", None, -100, False),
            ("MARGINCASH", None, -2500, False),
        ])
        content = self._page(pf)
        self.assertIn("Allocation Breakdown", content)
        self.assertNotIn("lack value information", content)
        self.assertIn("Includes -$100.00 pending activity", content)
        self.assertIn("Includes -$2,500.00 unmapped negative balance", content)
        self.assertEqual(_json_script(content, "analysis-account-total"), -1600.0)

    def test_excluded_balances_shown_without_holdings(self):
        pf = build_portfolio(self.user, [
            ("LC", "Large Cap", 0, True),
            ("MARGINCASH", None, -2500, False),
        ])
        content = self._page(pf)
        self.assertIn("lack value information", content)
        self.assertIn("Includes -$2,500.00 unmapped negative balance", content)

    def test_negative_amounts_use_one_format(self):
        pf = build_portfolio(self.user, [
            ("LC", "Large Cap", 6000, True),
            ("GV", "Govt", 4000, True),
            ("PendingActivity", None, -1500, False),
            ("MARGINCASH", None, -1500, False),
        ])
        content = self._page(pf)
        self.assertNotIn("$-", content)
        self.assertIn("Includes -$1,500.00 pending activity", content)
        resp = self.client.get(reverse("modeling"), {"portfolio": str(pf.id)})
        modeling = resp.content.decode()
        self.assertNotIn("$-", modeling)
        self.assertIn("Includes -$1,500.00 unmapped negative balance", modeling)

    def test_monte_carlo_refuses_a_negative_account_total(self):
        pf = build_portfolio(self.user, [
            ("LC", "Large Cap", 600, True),
            ("MARGINCASH", None, -2500, False),
        ])
        resp = self.client.post(reverse("modeling"), {
            "portfolio": str(pf.id), "annual_contribution": "0",
            "withdrawal_mode": "percent", "withdrawal_amount": "4.0",
            "inflation_rate": "3.0", "expected_lifespan": "95",
            "pessimistic_percentile": "30", "optimistic_percentile": "70",
        })
        self.assertIsNone(resp.context["simulation_results"])
        self.assertTrue(any("-$1,900.00" in e and "positive starting balance" in e
                            for e in resp.context["errors"]), resp.context["errors"])

    def test_monte_carlo_never_starts_below_zero(self):
        from .monte_carlo import run_monte_carlo_simulation
        pf = build_portfolio(self.user, [
            ("LC", "Large Cap", 600, True),
            ("MARGINCASH", None, -2500, False),
        ])
        with self.assertRaises(ValueError):
            run_monte_carlo_simulation(pf, 0, "percent", 4.0, 0.03, end_age=95)
