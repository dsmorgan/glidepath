"""Home page sync status board (#127)."""
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .account_services import sync_accounts
from .models import (
    Account, AccountPosition, AccountUpload, AssetCategory, AssetClass, Fund,
    HistoricalValue, Portfolio, PortfolioAccount, User,
)
from .sync_board import (
    INSTITUTION_LOGIN_URLS, STATUS_NEEDS_DATA, STATUS_ON_PLAN, STATUS_REBALANCE,
    portfolio_status,
)
from .test_rebalance import build_portfolio

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 6, 15, 12, 0, tzinfo=ET)


def make_upload(user, numbers, as_of, institution="fidelity", source="file"):
    upload = AccountUpload.objects.create(
        user=user, file_datetime="x", upload_type=institution, filename="f.csv",
        entry_count=len(numbers), as_of=as_of, as_of_source=source)
    for number in numbers:
        AccountPosition.objects.create(
            upload=upload, account_number=number, account_name="Acct", symbol="VTI",
            description="", quantity="1", current_value="100")
    sync_accounts(user)
    return upload


def make_account(user, number, as_of, institution="fidelity", source="file"):
    """An account with a current snapshot dated ``as_of``; None = no upload
    holds it (the Account row is all there is)."""
    if as_of is None:
        return Account.objects.create(user=user, account_number=number,
                                      institution=institution, last_as_of=None)
    make_upload(user, [number], as_of, institution, source)
    return Account.objects.get(user=user, account_number=number)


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
        status, worst, _ = portfolio_status(analysis([("55", "60"), ("45", "40")]))
        self.assertEqual(status, STATUS_ON_PLAN)
        self.assertEqual(worst, Decimal(5))  # exactly 5 is not "more than 5"

    def test_rebalance_over_threshold(self):
        status, worst, _ = portfolio_status(analysis([("54", "60"), ("46", "40")]))
        self.assertEqual((status, worst), (STATUS_REBALANCE, Decimal(6)))

    def test_defensive_with_missing_keys(self):
        self.assertEqual(portfolio_status({})[0], STATUS_NEEDS_DATA)

    def test_missing_from_newer_export_needs_data(self):
        a = analysis([("60", "60")])
        a["as_of_missing"] = True
        self.assertEqual(portfolio_status(a)[0], STATUS_NEEDS_DATA)

    def test_needs_data_cases(self):
        for a in (analysis([("60", "60")], invested=0),
                  analysis([("60", "60")], stale=True),
                  analysis([("60", "60")], as_of_rows=[{'as_of': None}]),
                  analysis([], targets=False)):
            self.assertEqual(portfolio_status(a)[0], STATUS_NEEDS_DATA)


class BoardViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="board-owner", email="board-owner@example.com")
        self.other = User.objects.create(username="board-stranger", email="board-stranger@example.com")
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
        self.assertNotContains(r, "board-stranger")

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
        self.assertContains(r, "No uploads")
        due = [row["account"].account_number for row in r.context["due"]]
        self.assertEqual(due, ["X2222"])
        self.assertContains(r, 'rel="noopener noreferrer"')
        self.assertContains(r, INSTITUTION_LOGIN_URLS["etrade"])

    def test_nothing_due_when_current(self):
        make_account(self.user, "X1111", NOW - timedelta(days=3))
        self.assertContains(self.get(), "No account is due for an update")

    def test_account_missing_from_newest_export_is_not_due(self):
        make_upload(self.user, ["A1", "B2"], NOW - timedelta(days=60))
        make_upload(self.user, ["A1"], NOW - timedelta(days=5))
        r = self.get()
        states = {x["account"].account_number: x["state"] for x in r.context["accounts"]}
        self.assertEqual(states, {"A1": "current", "B2": "missing"})
        self.assertEqual(r.context["due"], [])
        self.assertContains(r, "Not in newest export")

    def test_old_unparsed_date_is_due(self):
        make_account(self.user, "X1111", NOW - timedelta(days=60), source="unparsed")
        make_account(self.user, "X2222", NOW - timedelta(days=5), source="unparsed")
        r = self.get()
        self.assertEqual([x["account"].account_number for x in r.context["due"]], ["X1111"])
        self.assertContains(r, "Date unrecognized, 60 days since upload")

    def test_unparsed_date_is_flagged_not_current(self):
        make_account(self.user, "X1111", NOW, source="unparsed")
        r = self.get()
        self.assertEqual(r.context["accounts"][0]["state"], "unparsed")
        self.assertContains(r, "Date unrecognized")
        self.assertNotContains(r, "Current</")
        self.assertNotContains(r, "&#10003;\n                    Current")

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
        make_account(self.user, "X1111", datetime(2026, 12, 20, 12, tzinfo=ET))
        jan = datetime(2027, 1, 5, 12, 0, tzinfo=ET)
        r = self.get(jan)
        self.assertContains(r, "Year-end values for 2026 are missing")
        self.assertContains(r, "captured automatically Jan 8")
        self.assertContains(r, reverse("history"))
        self.assertNotContains(self.get(NOW), 'id="year-end-prompt"')
        HistoricalValue.objects.create(user=self.user, year=2026, account_number="X1111",
                                       value=Decimal("1.00"))
        self.assertNotContains(self.get(jan), 'id="year-end-prompt"')

    def test_january_prompt_ignores_other_users_values(self):
        make_account(self.user, "X1111", datetime(2026, 12, 20, 12, tzinfo=ET))
        HistoricalValue.objects.create(user=self.other, year=2026, account_number="X1111",
                                       value=Decimal("1.00"))
        self.assertContains(self.get(datetime(2027, 1, 5, 12, tzinfo=ET)), 'id="year-end-prompt"')

    def test_january_prompt_skips_accounts_that_never_update(self):
        make_account(self.user, "X1111", None)  # no upload holds it
        make_upload(self.user, ["A1", "B2"], datetime(2026, 9, 1, 12, tzinfo=ET))
        make_upload(self.user, ["A1"], datetime(2026, 12, 20, 12, tzinfo=ET))  # B2 left out
        HistoricalValue.objects.create(user=self.user, year=2026, account_number="A1",
                                       value=Decimal("1.00"))
        self.assertNotContains(self.get(datetime(2027, 1, 5, 12, tzinfo=ET)),
                               'id="year-end-prompt"')

    def test_january_prompt_uses_any_upload_before_new_year(self):
        make_upload(self.user, ["A1"], datetime(2026, 12, 20, 12, tzinfo=ET))
        make_upload(self.user, ["A1"], datetime(2027, 1, 2, 12, tzinfo=ET))  # now current
        self.assertContains(self.get(datetime(2027, 1, 5, 12, tzinfo=ET)), 'id="year-end-prompt"')

    def test_january_prompt_only_for_accounts_older_than_new_year(self):
        make_account(self.user, "X1111", datetime(2027, 1, 3, 12, tzinfo=ET))  # new this year
        self.assertNotContains(self.get(datetime(2027, 1, 5, 12, tzinfo=ET)),
                               'id="year-end-prompt"')

    def test_january_time_zone_boundaries(self):
        # Dec 31 20:00 ET is Jan 1 01:00 UTC: still last year's snapshot.
        make_account(self.user, "X1111", datetime(2026, 12, 31, 20, 0, tzinfo=ET))
        # Jan 31 22:00 ET is Feb 1 03:00 UTC: still January locally.
        self.assertContains(self.get(datetime(2027, 1, 31, 22, 0, tzinfo=ET)),
                            'id="year-end-prompt"')
        # Feb 1 00:30 ET is February: no prompt.
        self.assertNotContains(self.get(datetime(2027, 2, 1, 0, 30, tzinfo=ET)),
                               'id="year-end-prompt"')

    def test_memberless_portfolio_is_needs_data(self):
        Portfolio.objects.create(user=self.user, name="empty")
        r = self.get()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["portfolios"][0]["status"], STATUS_NEEDS_DATA)
        self.assertContains(r, "Needs data")
        self.assertContains(r, "no valued holdings")

    def test_unvalued_holdings_need_data(self):
        pf = build_portfolio(self.user, [("LC", "Large Cap", 6000, True),
                                         ("GV", "Govt", 4000, True)])
        AccountPosition.objects.filter(symbol="GV").update(
            current_value="--", current_value_decimal=None)
        row = self.get().context["portfolios"][0]
        self.assertEqual(row["status"], STATUS_NEEDS_DATA)
        self.assertIn("unvalued holdings", row["reasons"])

    def test_unmapped_funds_need_data_not_rebalance(self):
        build_portfolio(self.user, [("LC", "Large Cap", 6000, True),
                                    ("GV", "Govt", 3000, True),
                                    ("ZZZ", None, 1000, False)])
        row = self.get().context["portfolios"][0]
        self.assertEqual(row["status"], STATUS_NEEDS_DATA)
        self.assertIn("unmapped funds", row["reasons"])

    def test_fund_without_a_category_is_unmapped(self):
        Fund.objects.create(ticker="NOCAT", name="No category", category=None)
        build_portfolio(self.user, [("LC", "Large Cap", 6000, True),
                                    ("GV", "Govt", 3000, True),
                                    ("NOCAT", None, 1000, False)])
        row = self.get().context["portfolios"][0]
        self.assertEqual(row["status"], STATUS_NEEDS_DATA)
        self.assertIn("unmapped funds", row["reasons"])

    def test_other_asset_class_is_mapped_not_unmapped(self):
        cls, _ = AssetClass.objects.get_or_create(name="Other")
        AssetCategory.objects.get_or_create(name="Short-Term Reserves", asset_class=cls)
        build_portfolio(self.user, [("LC", "Large Cap", 6000, True),
                                    ("GV", "Govt", 3800, True),
                                    ("MM", "Short-Term Reserves", 200, True)])
        row = self.get().context["portfolios"][0]
        self.assertIn(row["status"], (STATUS_ON_PLAN, STATUS_REBALANCE))
        self.assertNotIn("unmapped", row["reasons"])

    def test_zero_ages_count_as_missing(self):
        pf = build_portfolio(self.user, [("LC", "Large Cap", 6000, True),
                                         ("GV", "Govt", 4000, True)])
        Portfolio.objects.filter(pk=pf.pk).update(retirement_age=0)
        row = self.get().context["portfolios"][0]
        self.assertEqual(row["status"], STATUS_NEEDS_DATA)
        self.assertIn("missing birth year or age", row["reasons"])

    def test_portfolio_links_to_its_page(self):
        pf = build_portfolio(self.user, [("LC", "Large Cap", 6000, True)])
        self.assertContains(self.get(), f"/portfolios/?portfolio={pf.id}")

    def test_no_inline_handlers(self):
        make_account(self.user, "X1111", NOW)
        build_portfolio(self.user, [("LC", "Large Cap", 6000, True)])
        html = self.get().content.decode().lower()
        self.assertNotRegex(html, r'\son[a-z]+\s*=')
