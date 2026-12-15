from datetime import datetime
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from .models import (
    AccountPosition, AccountUpload, AssetCategory, Fund, Portfolio, PortfolioItem, User,
)
from .services import import_glidepath_rules
from .tests import _csv_file


class ExpectedBalanceAtRetirementTests(TestCase):
    """The balance at retirement is read before the first withdrawal.

    Every year returns +10% (patched), so a balance read after the first
    withdrawal differs visibly from one read before it."""

    START = 100000.0
    RULES = "gt-retire-age,lt-retire-age,Stocks,Stocks:Large Cap\n-100,100,100,100\n"

    def setUp(self):
        self.user = User.objects.create(username="mcb", email="mcb@example.com")

    def _portfolio(self, current_age, retirement_age=65):
        rs = import_glidepath_rules(_csv_file(self.RULES, name="mcb-rules.csv"))
        cat = AssetCategory.objects.get(name="Large Cap")
        Fund.objects.create(ticker="LC", name="Large Cap Fund", category=cat)
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="f.csv",
                                              entry_count=1)
        AccountPosition.objects.create(upload=upload, account_number="ACC1", symbol="LC",
                                       description="", quantity="1",
                                       current_value=str(self.START))
        pf = Portfolio.objects.create(user=self.user, name="mcb", account_type="retirement",
                                      ruleset=rs, retirement_age=retirement_age,
                                      year_born=datetime.now().year - current_age)
        PortfolioItem.objects.create(portfolio=pf, account_number="ACC1", symbol="LC")
        return pf

    def _run(self, pf, mode, amount):
        from .monte_carlo import run_monte_carlo_simulation
        with mock.patch("glidepath_app.monte_carlo._sample_portfolio_return", return_value=0.10):
            return run_monte_carlo_simulation(
                pf, Decimal(0), mode, amount, inflation_rate=0.03,
                num_simulations=3, end_age=95,
            )

    def test_balance_read_before_first_withdrawal_dollar_mode(self):
        result = self._run(self._portfolio(current_age=63), "dollar", 5000.0)
        path = dict(result["percentile_50"])
        # Age 64 is the last pre-retirement year-end: 100,000 * 1.1.
        self.assertAlmostEqual(path[64], 110000.0, places=2)
        self.assertAlmostEqual(result["expected_balance_at_retirement"], 110000.0, places=2)
        # The shown balance is on the chart, one year before the first withdrawal lands.
        self.assertAlmostEqual(result["expected_balance_at_retirement"], path[64], places=2)

    def test_percent_mode_withdrawal_matches_displayed_balance(self):
        result = self._run(self._portfolio(current_age=63), "percent", 4.0)
        path = dict(result["percentile_50"])
        self.assertAlmostEqual(result["expected_balance_at_retirement"], 110000.0, places=2)
        # First withdrawal = 4% of the balance at retirement, as displayed.
        self.assertAlmostEqual(result["annual_withdrawal_at_retirement"], 4400.0, places=2)
        self.assertAlmostEqual(path[65], 110000.0 * 1.1 - 4400.0, places=2)

    def test_one_year_to_retirement_uses_todays_balance(self):
        result = self._run(self._portfolio(current_age=64), "dollar", 5000.0)
        self.assertFalse(result["already_retired"])
        self.assertAlmostEqual(result["expected_balance_at_retirement"], self.START, places=2)

    def test_already_retired_is_todays_balance(self):
        result = self._run(self._portfolio(current_age=70), "dollar", 5000.0)
        self.assertTrue(result["already_retired"])
        self.assertAlmostEqual(result["expected_balance_at_retirement"], self.START, places=2)


    def _post_modeling(self, current_age):
        pf = self._portfolio(current_age=current_age)
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        with mock.patch("glidepath_app.monte_carlo._sample_portfolio_return", return_value=0.0):
            return self.client.post(reverse("modeling"), {
                "portfolio": str(pf.id), "annual_contribution": "0",
                "withdrawal_mode": "dollar", "withdrawal_amount": "5000",
                "inflation_rate": "3.0", "expected_lifespan": "95",
                "pessimistic_percentile": "30", "optimistic_percentile": "70",
            }).content.decode()

    def test_card_subtitle_names_the_start_of_the_first_withdrawal_year(self):
        html = self._post_modeling(current_age=60)
        self.assertIn("Expected Balance at Retirement", html)
        # The balance is read at the chart point for age 64: the end of the last
        # pre-retirement year, which is the start of the first withdrawal year.
        self.assertIn("start of first withdrawal year (age 64)", html)

    def test_already_retired_card_has_no_subtitle(self):
        html = self._post_modeling(current_age=70)
        self.assertIn("Balance Today", html)
        self.assertNotIn("first withdrawal year", html)
