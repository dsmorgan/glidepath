"""Negative account totals (#167): the 529 projection and the history tables."""
from decimal import Decimal
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from .education_projection import calculate_education_projection
from .models import HistoricalValue, Portfolio, User
from .templatetags.money import dollars
from .test_rebalance import _login


def _education_portfolio(user):
    return Portfolio.objects.create(
        user=user, name="negative 529", account_type="education",
        year_born=2015, enrollment_age=18, college_duration_years=4,
        annual_withdrawal=Decimal("10000"), annual_contribution=Decimal("1000"),
        return_assumption=Decimal("5"),
    )


def _analysis(total):
    return {"total_value": Decimal(total)}


class EducationNegativeStartTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="neg1", email="neg1@example.com")
        self.pf = _education_portfolio(self.user)

    def test_negative_total_is_not_projected(self):
        with mock.patch("glidepath_app.education_projection.analyze_portfolio",
                        return_value=_analysis("-1500.00")):
            proj = calculate_education_projection(self.pf)
        self.assertFalse(proj["available"])
        self.assertEqual(proj["negative_balance"], -1500.0)

    def test_zero_and_positive_totals_still_project(self):
        for total in ("0", "2500.00"):
            with mock.patch("glidepath_app.education_projection.analyze_portfolio",
                            return_value=_analysis(total)):
                proj = calculate_education_projection(self.pf)
            self.assertTrue(proj["available"], total)

    def test_dashboard_explains_the_refusal(self):
        _login(self.client, self.user)
        with mock.patch("glidepath_app.education_projection.analyze_portfolio",
                        return_value=_analysis("-1500.00")), \
                mock.patch("glidepath_app.views.get_portfolio_analysis",
                           return_value={"total_value": -1500.0}):
            resp = self.client.get(reverse("education_dashboard", args=[self.pf.id]))
        self.assertContains(resp, "needs a positive starting balance")
        self.assertContains(resp, "-$1,500.00")
        self.assertNotContains(resp, "$-1,500")
        self.assertNotContains(resp, "set the following on this portfolio")


class HistoryTableFormattingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="neg2", email="neg2@example.com")
        self.pf = Portfolio.objects.create(user=self.user, name="neg hist",
                                           account_type="retirement")
        from .models import PortfolioItem
        PortfolioItem.objects.create(portfolio=self.pf, account_number="NEG-1", symbol="")
        HistoricalValue.objects.create(user=self.user, year=2020, account_number="NEG-1",
                                       value=Decimal("-1500.00"))
        _login(self.client, self.user)

    def test_portfolios_history_table_shows_leading_minus(self):
        resp = self.client.get(reverse("portfolios"), {"portfolio": str(self.pf.id)})
        self.assertContains(resp, "-$1,500.00")
        self.assertNotContains(resp, "$-1,500")

    def test_history_page_shows_leading_minus(self):
        resp = self.client.get(reverse("history"))
        self.assertContains(resp, "-$1,500.00")
        self.assertNotContains(resp, "$-1,500")


class DollarsFilterTests(SimpleTestCase):
    def test_formats(self):
        self.assertEqual(dollars(-1500), "-$1,500.00")
        self.assertEqual(dollars(1234.5), "$1,234.50")
        self.assertEqual(dollars(Decimal("0.125")), "$0.13")
        self.assertEqual(dollars(-0.001), "$0.00")
        self.assertEqual(dollars(float("nan")), "n/a")
        self.assertEqual(dollars(float("inf")), "n/a")
        self.assertEqual(dollars(None), "")
