"""Home page sync status board (#127)."""
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Account, HistoricalValue, Portfolio, User
from .sync_board import (
    INSTITUTION_LOGIN_URLS, STATUS_NEEDS_DATA, STATUS_ON_PLAN, STATUS_REBALANCE,
    portfolio_status,
)
from .test_rebalance import build_portfolio

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 6, 15, 12, 0, tzinfo=ET)


def make_account(user, number, as_of, institution="fidelity"):
    return Account.objects.create(user=user, account_number=number, name="Acct",
                                  institution=institution, last_as_of=as_of)


def analysis(drifts, targets=True, invested=100, stale=False, as_of_rows=None):
    return {
        'target_category_breakdown': {'x': 1} if targets else {},
        'category_details': [{'current_pct': Decimal(c), 'target_pct': Decimal(t)}
                             for c, t in drifts],
        'holdings_as_of': as_of_rows if as_of_rows is not None else [{'as_of': NOW}],
        'invested_total': Decimal(invested),
        'as_of_stale': stale,
    }


class StatusRuleTests(TestCase):
    def test_on_plan_within_threshold(self):
        status, worst = portfolio_status(analysis([("55", "60"), ("45", "40")]))
        self.assertEqual(status, STATUS_ON_PLAN)
        self.assertEqual(worst, Decimal(5))  # exactly 5 is not "more than 5"

    def test_rebalance_over_threshold(self):
        status, worst = portfolio_status(analysis([("54", "60"), ("46", "40")]))
        self.assertEqual((status, worst), (STATUS_REBALANCE, Decimal(6)))

    def test_needs_data_cases(self):
        for a in (analysis([("60", "60")], invested=0),
                  analysis([("60", "60")], stale=True),
                  analysis([("60", "60")], as_of_rows=[{'as_of': None}]),
                  analysis([], targets=False)):
            self.assertEqual(portfolio_status(a)[0], STATUS_NEEDS_DATA)


class BoardViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="u1", email="u1@example.com")
        self.other = User.objects.create(username="u2", email="u2@example.com")
        self.client.force_login(self.user)

    def get(self, now=NOW):
        with mock.patch("glidepath_app.sync_board._now", return_value=now):
            return self.client.get(reverse("home"))

    def test_empty_state_for_new_user(self):
        r = self.get()
        self.assertContains(r, 'id="empty-state"')
        self.assertNotContains(r, 'id="account-board"')
        self.assertNotContains(r, 'id="year-end-prompt"')

    def test_scoped_to_acting_user(self):
        make_account(self.user, "X1111", NOW)
        make_account(self.other, "X9999", NOW)
        r = self.get()
        self.assertContains(r, "…1111")
        self.assertNotContains(r, "9999")
        self.assertNotContains(r, "u2")

    def test_admin_acting_as_sees_that_users_board(self):
        admin = User.objects.create(username="adm", email="a@example.com", role=User.ROLE_ADMIN)
        make_account(self.other, "X9999", NOW)
        self.client.force_login(admin)
        self.assertNotContains(self.get(), "9999")
        s = self.client.session
        s["selected_user_id"] = str(self.other.id)
        s.save()
        self.assertContains(self.get(), "…9999")

    def test_age_stale_and_due_list(self):
        make_account(self.user, "X1111", NOW - timedelta(days=10))
        make_account(self.user, "X2222", NOW - timedelta(days=45), institution="etrade")
        make_account(self.user, "X3333", None, institution="nysaves")
        r = self.get()
        self.assertContains(r, "10 days")
        self.assertContains(r, "Stale")
        self.assertContains(r, "No data")
        due = [row["account"].account_number for row in r.context["due"]]
        self.assertEqual(sorted(due), ["X2222", "X3333"])
        self.assertContains(r, 'rel="noopener noreferrer"')
        self.assertContains(r, INSTITUTION_LOGIN_URLS["etrade"])

    def test_nothing_due_when_current(self):
        make_account(self.user, "X1111", NOW - timedelta(days=3))
        self.assertContains(self.get(), "Every account is within 30 days")

    def test_portfolio_rows_on_plan_and_rebalance(self):
        build_portfolio(self.user, [("LC", "Large Cap", 6000, True),
                                    ("GV", "Govt", 4000, True)])
        row = self.get().context["portfolios"][0]
        self.assertEqual(row["value"], Decimal("10000.00"))
        self.assertEqual((row["status"], row["worst_drift"]), (STATUS_ON_PLAN, Decimal("0.00")))
        other = User.objects.create(username="u3", email="u3@example.com")
        build_portfolio(other, [("LC", "Large Cap", 9000, True), ("GV", "Govt", 1000, True)])
        self.client.force_login(other)
        r = self.get()
        self.assertEqual(r.context["portfolios"][0]["status"], STATUS_REBALANCE)
        self.assertContains(r, "Rebalance")

    def test_january_prompt_on_off(self):
        make_account(self.user, "X1111", NOW)
        jan = datetime(2027, 1, 5, 12, 0, tzinfo=ET)
        self.assertContains(self.get(jan), "Year-end values for 2026 are missing")
        self.assertContains(self.get(jan), reverse("history"))
        self.assertNotContains(self.get(NOW), 'id="year-end-prompt"')
        HistoricalValue.objects.create(user=self.user, year=2026, account_number="X1111",
                                       value=Decimal("1.00"))
        self.assertNotContains(self.get(jan), 'id="year-end-prompt"')

    def test_january_prompt_ignores_other_users_values(self):
        make_account(self.user, "X1111", NOW)
        HistoricalValue.objects.create(user=self.other, year=2026, account_number="X1111",
                                       value=Decimal("1.00"))
        jan = datetime(2027, 1, 5, 12, 0, tzinfo=ET)
        self.assertContains(self.get(jan), 'id="year-end-prompt"')

    def test_no_inline_handlers(self):
        make_account(self.user, "X1111", NOW)
        build_portfolio(self.user, [("LC", "Large Cap", 6000, True)])
        html = self.get().content.decode().lower()
        self.assertNotRegex(html, r'\son[a-z]+\s*=')
