from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from .education_projection import calculate_education_projection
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
        # Enrolling this year with a balance of 0 and a 10% return: the first year's
        # 10,000 tuition is paid at the start, so the year ends at (0 - 10000) * 1.1.
        proj = calculate_education_projection(self._portfolio(0, duration=2, rate="10"))
        self.assertEqual(proj["balances"][:3], [0.0, -11000.0, -23100.0])

    def test_worked_example_lowers_balance(self):
        # Year-end withdrawals would have given 0 * 1.1 - 10000 = -10000 for year 1.
        proj = calculate_education_projection(self._portfolio(0, duration=1, rate="10"))
        self.assertAlmostEqual(proj["projected_balance_at_graduation"], -11000.0, places=2)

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
        self.assertNotContains(resp, "Year 4 of 4")
