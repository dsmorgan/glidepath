from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from .education_projection import (
    _project, calculate_education_projection, calculate_required_contribution,
)
from .models import Portfolio, User
from .tests import _year_born_for


class EducationProjectionTimingTests(TestCase):
    """Tuition comes off at the start of each enrollment year; a student past the
    final year is graduated."""

    def setUp(self):
        self.user = User.objects.create(username="et", email="et@example.com")

    def _portfolio(self, years_to_enrollment, duration=4, rate="0", withdrawal="10000",
                   contribution="0"):
        return Portfolio.objects.create(
            user=self.user, name=f"timing{years_to_enrollment}", account_type="education",
            year_born=_year_born_for(years_to_enrollment), enrollment_age=18,
            college_duration_years=duration, annual_withdrawal=Decimal(withdrawal),
            annual_contribution=Decimal(contribution), return_assumption=Decimal(rate),
        )

    def test_withdrawal_comes_off_before_growth(self):
        # $50,000, 10% return, $20,000 tuition, 1 year. Start-of-year tuition:
        # (50,000 - 20,000) * 1.1 = 33,000 (year-end timing gave 35,000).
        balances, _ = _project(Decimal("50000"), 0, 1, Decimal("0"), Decimal("20000"),
                               Decimal("0.10"))
        self.assertEqual(balances, [Decimal("50000"), Decimal("33000.0")])

    def test_unpaid_tuition_does_not_compound(self):
        # Balance 0, 4 years x $20,000 at 6%: the account never has money, so the
        # funding gap is exactly the unpaid tuition, not a compounded figure.
        proj = calculate_education_projection(self._portfolio(0, duration=4, rate="6",
                                                              withdrawal="20000"))
        self.assertEqual(proj["balances"], [0.0, -20000.0, -40000.0, -60000.0, -80000.0])
        self.assertEqual(proj["funding_gap"], 80000.0)

    def test_growth_stops_when_balance_goes_negative(self):
        # $30,000, 10%, $20,000 tuition x 2: (30-20)*1.1 = 11,000; then 11,000-20,000
        # = -9,000 with no growth on the shortfall.
        balances, _ = _project(Decimal("30000"), 0, 2, Decimal("0"), Decimal("20000"),
                               Decimal("0.10"))
        self.assertEqual(balances[1:], [Decimal("11000.0"), Decimal("-9000.0")])

    def test_required_contribution_when_zero_trial_runs_short(self):
        # With no contribution the account runs dry, which breaks the affine
        # shortcut; the solved contribution must still end at about $0.
        rate = Decimal("0.06")
        required = calculate_required_contribution(Decimal("5000"), 3, 4, Decimal("20000"),
                                                   Decimal("6"))
        self.assertGreater(required, 0)
        balances, _ = _project(Decimal("5000"), 3, 4, required, Decimal("20000"), rate)
        self.assertAlmostEqual(float(balances[-1]), 0.0, delta=0.01)
        # And just below it, the plan still falls short.
        below, _ = _project(Decimal("5000"), 3, 4, required - 1, Decimal("20000"), rate)
        self.assertLess(below[-1], 0)

    def test_last_enrollment_year_is_still_enrolled(self):
        proj = calculate_education_projection(self._portfolio(-3))
        self.assertTrue(proj["enrolled"])
        self.assertFalse(proj["graduated"])
        self.assertEqual(proj["current_college_year"], 4)
        self.assertEqual(proj["remaining_college_years"], 1)

    def test_past_final_year_is_graduated(self):
        for yte in (-4, -6):
            proj = calculate_education_projection(self._portfolio(yte))
            self.assertTrue(proj["graduated"], yte)
            self.assertFalse(proj["enrolled"], yte)
            self.assertIsNone(proj["current_college_year"], yte)
            self.assertEqual(proj["remaining_college_years"], 0, yte)
            self.assertEqual(proj["remaining_withdrawals"], 0.0, yte)

    def test_starting_this_year_callout_wording(self):
        pf = self._portfolio(0, withdrawal="20000")
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        resp = self.client.get(reverse("education_dashboard", args=[pf.id]))
        self.assertContains(resp, "Enrollment starts this year")
        self.assertNotContains(resp, "already enrolled")

    def test_not_yet_enrolled_is_neither(self):
        proj = calculate_education_projection(self._portfolio(3))
        self.assertFalse(proj["enrolled"])
        self.assertFalse(proj["graduated"])

    def test_dashboard_says_graduated(self):
        pf = self._portfolio(-5)
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        resp = self.client.get(reverse("education_dashboard", args=[pf.id]))
        self.assertContains(resp, "Graduated")
        self.assertNotContains(resp, "On track")
        self.assertNotContains(resp, "Year 4 of 4")
