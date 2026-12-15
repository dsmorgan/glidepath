"""Year-end history follows portfolio membership (#114, ADR-0015).

Covers the issue's three bullets: values and cash flows attributed by member
(whole account or single holding), incomplete years flagged (and kept out of
the benchmark start), and capture reporting totals of zero or less. Fixtures
are synthetic.
"""
from datetime import date, datetime
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .account_services import analyze_portfolio, import_fidelity_csv
from .history_service import (
    household_year_end_totals, portfolio_cash_flows, portfolio_history,
    portfolio_year_end_values,
)
from .models import (
    Account, AccountPosition, AccountUpload, Benchmark, BenchmarkValue,
    HistoricalCashFlow, HistoricalValue, Portfolio, PortfolioAccount,
    PortfolioItem, User,
)
from .services import import_glidepath_rules
from .test_portfolio_membership import RULES, fidelity_csv, funds

CAPTURE = "glidepath_app.management.commands.capture_year_end_values"
HISTORY = "glidepath_app.history_service.current_calendar_year"


def value(user, year, amount, account="", symbol=""):
    return HistoricalValue.objects.create(user=user, year=year, account_number=account,
                                          symbol=symbol, value=Decimal(amount))


def flow(user, year, amount, account, flow_type="contribution"):
    return HistoricalCashFlow.objects.create(user=user, year=year, account_number=account,
                                             flow_type=flow_type, amount=Decimal(amount))


class HistoryFixture(TestCase):
    """A1 holds LC 600 and GV 400 in its current export (Nov 2025); A2
    holds GV 50. The current year is pinned to 2026."""

    def setUp(self):
        self.user = User.objects.create(username="hist114", email="h114@example.com")
        self.rules = import_glidepath_rules(
            SimpleUploadedFile("r.csv", RULES.encode(), content_type="text/csv"))
        funds()
        self.export([("A1", "Brokerage", "LC", "600.00"),
                     ("A1", "Brokerage", "GV", "400.00"),
                     ("A2", "Other", "GV", "50.00")], "Nov-08-2025")
        self.bench = Benchmark.objects.create(name="TestIndex")
        for year, close in [(2021, "100"), (2022, "110"), (2023, "121"),
                            (2024, "121"), (2025, "121")]:
            BenchmarkValue.objects.create(benchmark=self.bench, year=year, value=Decimal(close))
        patcher = mock.patch(HISTORY, return_value=2026)
        patcher.start()
        self.addCleanup(patcher.stop)

    def export(self, rows, day):
        return import_fidelity_csv(fidelity_csv(rows, day=day), self.user, f"{day}.csv")

    def portfolio(self, name="pf", whole=(), items=()):
        pf = Portfolio.objects.create(user=self.user, name=name, ruleset=self.rules,
                                      year_born=1990, retirement_age=65)
        for number in whole:
            PortfolioAccount.objects.create(
                portfolio=pf, account=Account.objects.get(user=self.user, account_number=number))
        for number, symbol in items:
            PortfolioItem.objects.create(portfolio=pf, account_number=number, symbol=symbol)
        return pf

    def history(self, pf):
        return portfolio_history(pf, benchmark=self.bench,
                                 current_value=analyze_portfolio(pf)["total_value"])

    @staticmethod
    def rows(history):
        return {r["year"]: r for r in history["rows"]}


class AttributionTests(HistoryFixture):
    """Bullet 1: values and flows follow the portfolio's members."""

    def complete_2024(self, lc="600", gv="400"):
        """A1's 2024 account value with holding values that add up to it."""
        value(self.user, 2024, str(Decimal(lc) + Decimal(gv)), account="A1")
        value(self.user, 2024, lc, account="A1", symbol="LC")
        value(self.user, 2024, gv, account="A1", symbol="GV")

    def test_part_of_an_account_uses_its_holding_values_not_the_account(self):
        self.complete_2024()
        pf = self.portfolio(items=[("A1", "LC")])
        rows = self.rows(self.history(pf))
        self.assertEqual(rows[2024]["value"], 600.0)
        # Today's point uses the same basis: no fake drop from 1,000 to 600.
        self.assertEqual(rows[2026]["value"], 600.0)
        self.assertTrue(rows[2026]["is_live"])

    def test_two_portfolios_split_an_account_without_both_claiming_it(self):
        self.complete_2024()
        lc = self.portfolio("lc", items=[("A1", "LC")])
        gv = self.portfolio("gv", items=[("A1", "GV")])
        self.assertEqual(portfolio_year_end_values(lc), {2024: Decimal("600")})
        self.assertEqual(portfolio_year_end_values(gv), {2024: Decimal("400")})

    def test_two_whole_account_portfolios_each_show_it_and_the_household_counts_it_once(self):
        self.complete_2024()
        value(self.user, 2024, "50", account="A2")
        first = self.portfolio("one", whole=["A1"])
        second = self.portfolio("two", whole=["A1"])
        self.assertEqual(portfolio_year_end_values(first), {2024: Decimal("1000")})
        self.assertEqual(portfolio_year_end_values(second), {2024: Decimal("1000")})
        # Household: A1 once (holding entries don't add to its account entry), plus A2.
        self.assertEqual(household_year_end_totals(self.user)[2024]["total"], Decimal("1050"))

    def test_holding_values_never_stand_in_for_an_account_value(self):
        value(self.user, 2024, "600", account="A1", symbol="LC")
        value(self.user, 2024, "400", account="A1", symbol="GV")
        value(self.user, 2024, "70", symbol="VTI")   # a fund entry is added as is
        household = household_year_end_totals(self.user)[2024]
        self.assertEqual(household["total"], Decimal("70"))
        self.assertIn("A1", household["missing"])
        self.assertEqual(portfolio_year_end_values(self.portfolio(whole=["A1"])), {})

    def test_legacy_portfolio_listing_every_holding_keeps_approximate_account_values(self):
        # A portfolio from before #113 lists each holding of A1; years captured
        # as account entries only, with no record of the year's holdings.
        value(self.user, 2023, "900", account="A1")
        flow(self.user, 2023, "100", "A1")
        pf = self.portfolio(items=[("A1", "LC"), ("A1", "GV")])
        history = self.history(pf)
        self.assertEqual(self.rows(history)[2023]["value"], 900.0)
        self.assertEqual(self.rows(history)[2023]["approximate"], ["A1"])
        self.assertEqual(portfolio_cash_flows(pf)[2023]["contributions"], Decimal("100"))

    def test_new_unlisted_holding_today_keeps_the_legacy_history(self):
        # H2: the newest export adds a $0 core position and a new fund; past
        # years are judged by their own evidence, not today's snapshot.
        for year in (2020, 2021, 2022):
            value(self.user, year, "900", account="A1")
        self.export([("A1", "Brokerage", "LC", "600.00"),
                     ("A1", "Brokerage", "GV", "400.00"),
                     ("A1", "Brokerage", "SPAXX**", "0.00"),
                     ("A1", "Brokerage", "NEW", "30.00")], "Nov-20-2025")
        pf = self.portfolio(items=[("A1", "LC"), ("A1", "GV")])
        history = self.history(pf)
        self.assertTrue(history["available"])
        self.assertEqual(portfolio_year_end_values(pf),
                         {y: Decimal("900") for y in (2020, 2021, 2022)})
        self.assertEqual(history["approximate_accounts"], ["A1"])
        self.client.force_login(self.user)
        content = self.client.get(reverse("portfolios"), {"portfolio": pf.id}).content.decode()
        self.assertIn(">approx.</span>", content)

    def test_year_end_upload_decides_whether_the_portfolio_held_the_whole_account(self):
        value(self.user, 2022, "1500", account="A1")
        # Cash (and pending or $0 rows) don't count as a holding left out.
        self.export([("A1", "Brokerage", "LC", "600.00"),
                     ("A1", "Brokerage", "GV", "400.00"),
                     ("A1", "Brokerage", "SPAXX**", "500.00")], "Dec-30-2022")
        pf = self.portfolio(items=[("A1", "LC"), ("A1", "GV")])
        row = self.rows(self.history(pf))[2022]
        self.assertEqual(row["value"], 1500.0)
        self.assertEqual(row["approximate"], [])

    def test_upload_far_from_the_year_end_is_no_evidence(self):
        # A March upload says nothing about what A1 held on Dec 31 (GV was
        # bought later), so 2024 counts as approximate, not as held whole.
        self.export([("A1", "Brokerage", "LC", "900.00")], "Mar-08-2024")
        value(self.user, 2024, "1000", account="A1")
        flow(self.user, 2024, "400", "A1")
        pf = self.portfolio(items=[("A1", "LC")])
        row = self.rows(self.history(pf))[2024]
        self.assertEqual(row["approximate"], ["A1"])

    def test_upload_totaling_zero_is_no_year_end_evidence(self):
        self.export([("A1", "Brokerage", "LC", "0.00")], "Dec-30-2024")
        value(self.user, 2024, "900", account="A1")
        pf = self.portfolio(items=[("A1", "LC"), ("A1", "GV")])
        self.assertEqual(self.rows(self.history(pf))[2024]["approximate"], ["A1"])

    def test_a_zero_balance_holding_is_no_evidence_it_was_held(self):
        # A 2023 export lists LC at $0: LC didn't exist then, so 2023 isn't
        # flagged for it.
        self.export([("A1", "Brokerage", "LC", "0.00"),
                     ("A1", "Brokerage", "GV", "500.00")], "Nov-08-2023")
        value(self.user, 2023, "50", account="A2")
        pf = self.portfolio(items=[("A1", "LC")], whole=["A2"])
        rows = self.rows(self.history(pf))
        self.assertNotIn("A1 (LC)", rows[2023]["missing"])

    def test_complete_holdings_with_pending_and_blank_leftovers_need_no_note(self):
        # The account value includes pending activity and a blank-symbol row
        # that capture leaves out of the holdings: the list is still complete,
        # so the unused account value isn't reported.
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="x.csv",
                                              entry_count=4)
        AccountUpload.objects.filter(id=upload.id).update(
            as_of=timezone.make_aware(datetime(2024, 12, 31, 12)))
        for symbol, amount in (("LC", "600"), ("GV", "400"), ("", "10"),
                               ("Pending activity", "20")):
            AccountPosition.objects.create(upload=upload, account_number="A1", symbol=symbol,
                                           description="", quantity="1", current_value=amount)
        value(self.user, 2024, "1030", account="A1")
        value(self.user, 2024, "600", account="A1", symbol="LC")
        value(self.user, 2024, "400", account="A1", symbol="GV")
        pf = self.portfolio(items=[("A1", "LC")])
        row = self.rows(self.history(pf))[2024]
        self.assertEqual(row["value"], 600.0)
        self.assertEqual(row["hidden"], [])
        self.assertEqual(row["missing"], [])

    def test_account_value_is_hidden_and_reported_when_the_year_held_more(self):
        value(self.user, 2022, "1030", account="A1")
        self.export([("A1", "Brokerage", "LC", "600.00"),
                     ("A1", "Brokerage", "GV", "400.00"),
                     ("A1", "Brokerage", "NEW", "30.00")], "Dec-30-2022")
        pf = self.portfolio(items=[("A1", "LC"), ("A1", "GV")])
        history = self.history(pf)
        row = self.rows(history)[2022]
        self.assertIsNone(row["value"])
        self.assertEqual(row["hidden"], ["A1"])
        self.assertEqual(row["missing"], ["A1 (GV, LC)"])
        self.client.force_login(self.user)
        content = self.client.get(reverse("portfolios"), {"portfolio": pf.id}).content.decode()
        self.assertIn("Account values not used", content)

    def test_sold_fund_year_counts_only_the_listed_holding(self):
        # M1: GV was sold this year, so today A1 holds only what the portfolio
        # lists; 2023's holdings show A1 held GV too.
        self.export([("A1", "Brokerage", "LC", "650.00")], "Nov-20-2025")
        value(self.user, 2023, "1000", account="A1")
        value(self.user, 2023, "600", account="A1", symbol="LC")
        value(self.user, 2023, "400", account="A1", symbol="GV")
        flow(self.user, 2023, "100", "A1")
        pf = self.portfolio(items=[("A1", "LC")])
        self.assertEqual(portfolio_year_end_values(pf)[2023], Decimal("600"))
        self.assertEqual(self.history(pf)["left_out_flows"], {"A1": [2023]})

    def test_account_value_without_evidence_counts_as_approximate_for_part_of_it(self):
        value(self.user, 2023, "900", account="A1")
        pf = self.portfolio(items=[("A1", "LC")])
        row = self.rows(self.history(pf))[2023]
        self.assertEqual(row["value"], 900.0)
        self.assertEqual(row["approximate"], ["A1"])

    def test_member_symbol_missing_from_complete_holdings_was_not_held(self):
        # H1: A1's complete 2023 holdings list only GV, so LC wasn't held: no
        # $0 value, no flag, and the benchmark doesn't start in 2023.
        value(self.user, 2023, "300", account="A1")
        value(self.user, 2023, "300", account="A1", symbol="GV")
        self.complete_2024()
        pf = self.portfolio(items=[("A1", "LC")])
        history = self.history(pf)
        self.assertNotIn(2023, portfolio_year_end_values(pf))
        self.assertNotIn(2023, history["incomplete_years"])
        self.assertEqual(history["benchmark_start"], 2024)
        self.assertTrue(all(r["value"] != 0 for r in history["rows"]))

    def test_a_zero_year_shows_no_value_and_never_starts_the_benchmark(self):
        from .history_service import flow_adjusted_benchmark
        value(self.user, 2022, "0", account="A1")      # empty at the 2022 year end
        value(self.user, 2023, "1000", account="A1")
        pf = self.portfolio(whole=["A1"])
        history = self.history(pf)
        self.assertNotIn(2022, portfolio_year_end_values(pf))
        self.assertEqual(history["benchmark_start"], 2023)
        sim = flow_adjusted_benchmark({2022: Decimal("0"), 2023: Decimal("1000")}, {},
                                      self.bench)
        self.assertEqual(min(sim), 2023)

    def test_partial_manual_holdings_flag_the_unknown_members(self):
        # H1 scenario B: one hand-entered holding doesn't make GV $0.
        value(self.user, 2023, "1000", account="A1")
        value(self.user, 2023, "600", account="A1", symbol="LC")
        gv_only = self.portfolio("gv", items=[("A1", "GV")])
        whole = self.portfolio("whole", whole=["A1"])
        history = self.history(gv_only)
        self.assertNotIn(2023, portfolio_year_end_values(gv_only))
        self.assertEqual(self.rows(history)[2023]["missing"], ["A1 (GV)"])
        self.assertEqual(portfolio_year_end_values(whole)[2023], Decimal("1000"))
        self.assertEqual(household_year_end_totals(self.user)[2023]["total"], Decimal("1000"))

    def test_fund_entries_fill_in_for_symbol_members_but_not_whole_accounts(self):
        value(self.user, 2022, "100", symbol="LC")
        symbol_level = self.portfolio("s", items=[("A1", "LC")])
        whole = self.portfolio("w", whole=["A1"])
        self.assertEqual(portfolio_year_end_values(symbol_level), {2022: Decimal("100")})
        self.assertEqual(portfolio_year_end_values(whole), {})

    def test_fund_value_is_not_added_on_top_of_holding_values(self):
        # M2: a user-wide GV fund value and A1's GV holding value in one year.
        self.complete_2024(lc="600", gv="450")
        value(self.user, 2024, "400", symbol="GV")
        pf = self.portfolio(items=[("A1", "GV"), ("A2", "GV")])
        self.assertEqual(portfolio_year_end_values(pf)[2024], Decimal("450"))
        # A2's share of the uncounted GV fund value shows as missing.
        self.assertEqual(self.rows(self.history(pf))[2024]["missing"], ["A2 (GV)"])
        household = household_year_end_totals(self.user)[2024]
        self.assertEqual(household["total"], Decimal("1050"))
        self.assertEqual(household["fund_overlaps"], ["GV"])
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("history")),
                            "GV: this year has both a fund value and holding")

    def test_flows_of_a_partly_held_account_are_left_out_and_reported(self):
        self.complete_2024()
        flow(self.user, 2024, "500", "A1")
        flow(self.user, 2024, "20", "A2")
        value(self.user, 2024, "50", account="A2")
        pf = self.portfolio(items=[("A1", "LC")], whole=["A2"])
        self.assertEqual(portfolio_cash_flows(pf),
                         {2024: {"contributions": Decimal("20"), "withdrawals": Decimal("0")}})
        self.assertEqual(self.history(pf)["left_out_flows"], {"A1": [2024]})
        self.client.force_login(self.user)
        content = self.client.get(reverse("portfolios"), {"portfolio": pf.id}).content.decode()
        self.assertIn("Contributions and withdrawals left out:", content)
        self.assertIn("A1 (2024)", content)

    def test_left_out_flows_inside_the_benchmark_span_hide_it(self):
        # M4: the portfolio starts complete in 2022 (A2 whole), then A1's 2024
        # contribution is left out: the comparison would favor the portfolio.
        for year in (2022, 2023, 2024):
            value(self.user, year, "50", account="A2")
        self.complete_2024()
        flow(self.user, 2024, "500", "A1")
        pf = self.portfolio(items=[("A1", "LC")], whole=["A2"])
        history = self.history(pf)
        self.assertEqual(history["benchmark_status"], "hidden_flows")
        self.assertTrue(all(r["benchmark"] is None for r in history["rows"]))
        self.client.force_login(self.user)
        content = self.client.get(reverse("portfolios"),
                                  {"portfolio": pf.id, "benchmark": self.bench.id}).content.decode()
        self.assertIn("comparison is hidden", content)

    def test_whole_account_flows_count_in_full(self):
        value(self.user, 2024, "1000", account="A1")
        flow(self.user, 2024, "500", "A1")
        flow(self.user, 2024, "100", "A1", flow_type="withdrawal")
        pf = self.portfolio(whole=["A1"])
        self.assertEqual(portfolio_cash_flows(pf),
                         {2024: {"contributions": Decimal("500"), "withdrawals": Decimal("100")}})
        self.assertEqual(self.history(pf)["left_out_flows"], {})


class IncompleteYearTests(HistoryFixture):
    """Bullet 2: partial years are flagged and the benchmark skips them."""

    def test_year_missing_a_member_is_flagged(self):
        for year in (2022, 2023, 2024):
            value(self.user, year, "1000", account="A1")
        value(self.user, 2022, "50", account="A2")
        value(self.user, 2024, "50", account="A2")
        pf = self.portfolio(whole=["A1", "A2"])
        rows = self.rows(self.history(pf))
        self.assertTrue(rows[2023]["incomplete"])
        self.assertEqual(rows[2023]["missing"], ["A2"])
        self.assertFalse(rows[2022]["incomplete"])
        self.assertFalse(rows[2024]["incomplete"])

    def test_member_that_did_not_exist_yet_is_not_flagged(self):
        # A2's first evidence is its 2024 value: 2022-2023 predate it.
        for year in (2022, 2023, 2024):
            value(self.user, year, "1000", account="A1")
        value(self.user, 2024, "50", account="A2")
        AccountUpload.objects.filter(user=self.user).update(
            as_of=timezone.make_aware(datetime(2024, 11, 8)))
        pf = self.portfolio(whole=["A1", "A2"])
        history = self.history(pf)
        self.assertEqual(history["incomplete_years"], [])
        self.assertEqual(history["benchmark_start"], 2022)
        self.assertIsNone(history["benchmark_status"])

    def test_benchmark_does_not_start_from_a_partial_year(self):
        # A2 had a contribution in 2021 but no 2021 value: 2021 is partial.
        for year in (2021, 2022, 2023):
            value(self.user, year, "1000", account="A1")
        for year in (2022, 2023):
            value(self.user, year, "50", account="A2")
        flow(self.user, 2021, "50", "A2")
        AccountUpload.objects.filter(user=self.user).update(
            as_of=timezone.make_aware(datetime(2023, 11, 8)))
        pf = self.portfolio(whole=["A1", "A2"])
        history = self.history(pf)
        rows = self.rows(history)
        self.assertTrue(rows[2021]["incomplete"])
        self.assertIsNone(rows[2021]["benchmark"])
        self.assertEqual(history["benchmark_start"], 2022)
        self.assertEqual(rows[2022]["benchmark"], 1050.0)
        self.assertEqual(history["benchmark_status"], "after_incomplete")
        self.client.force_login(self.user)
        content = self.client.get(reverse("portfolios"),
                                  {"portfolio": pf.id, "benchmark": self.bench.id}).content.decode()
        self.assertIn("starts in 2022, the first complete year", content)
        self.assertIn("2021: no value for A2", content)
        self.assertIn(">partial</span>", content)

    def test_no_complete_year_and_no_benchmark_data_read_differently(self):
        flow(self.user, 2021, "50", "A2")
        value(self.user, 2021, "1000", account="A1")
        AccountUpload.objects.filter(user=self.user).update(
            as_of=timezone.make_aware(datetime(2021, 11, 8)))
        pf = self.portfolio(whole=["A1", "A2"])
        self.assertEqual(self.history(pf)["benchmark_status"], "no_complete_year")
        other = Benchmark.objects.create(name="Later")
        BenchmarkValue.objects.create(benchmark=other, year=2030, value=Decimal("1"))
        whole = self.portfolio("a1", whole=["A1"])
        history = portfolio_history(whole, benchmark=other)
        self.assertEqual(history["benchmark_status"], "no_benchmark_data")
        self.client.force_login(self.user)
        content = self.client.get(reverse("portfolios"),
                                  {"portfolio": whole.id, "benchmark": other.id}).content.decode()
        self.assertIn("Later has no closing value for any complete year", content)

    def test_a_year_with_no_entries_at_all_shows_flagged(self):
        value(self.user, 2022, "1000", account="A1")
        value(self.user, 2024, "1000", account="A1")
        AccountUpload.objects.filter(user=self.user).update(
            as_of=timezone.make_aware(datetime(2024, 11, 8)))
        pf = self.portfolio(whole=["A1"])
        rows = self.rows(self.history(pf))
        self.assertIsNone(rows[2023]["value"])
        self.assertEqual(rows[2023]["missing"], ["A1"])

    def test_last_year_without_a_capture_is_flagged_but_the_current_year_never_is(self):
        # Uploads show A1 existed in 2025 and 2026, with no value for either.
        value(self.user, 2024, "1000", account="A1")
        self.export([("A1", "Brokerage", "LC", "600.00")], "Nov-09-2026")
        pf = self.portfolio(whole=["A1"])
        self.assertEqual(self.history(pf)["incomplete_years"], [2025])
        self.assertNotIn(2026, household_year_end_totals(self.user))

    def test_symbol_member_missing_is_labeled_with_its_symbol(self):
        value(self.user, 2024, "600", account="A1", symbol="LC")
        value(self.user, 2024, "400", account="A1", symbol="GV")
        pf = self.portfolio(items=[("A1", "LC")])
        rows = self.rows(self.history(pf))
        self.assertEqual(rows[2025]["missing"], ["A1 (LC)"])

    def test_upload_year_is_the_eastern_calendar_year(self):
        from zoneinfo import ZoneInfo
        from .history_service import _Uploads
        late = datetime(2025, 12, 31, 23, 30, tzinfo=ZoneInfo("America/New_York"))
        AccountUpload.objects.filter(user=self.user).update(as_of=late)
        uploads = _Uploads(self.user, {"A1"})
        self.assertEqual(uploads.account_years("A1"), {2025})   # 04:30 UTC on Jan 1
        self.assertIsNotNone(uploads.year_end("A1", 2025))

    def test_closed_or_emptied_account_is_not_flagged_after_it_closed(self):
        # M3: A3 last had money in 2023; later exports list it at $0.
        self.export([("A3", "Old", "GV", "70.00")], "Nov-08-2023")
        self.export([("A3", "Old", "GV", "0.00")], "Nov-08-2024")
        value(self.user, 2023, "70", account="A3")
        totals = household_year_end_totals(self.user)
        self.assertNotIn("A3", totals.get(2024, {}).get("missing", []))
        self.client.force_login(self.user)
        response = self.client.post(reverse("history"), {
            "action": "add_value", "year": "2024", "account_number": "A3", "value": "0"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(HistoricalValue.objects.get(
            user=self.user, year=2024, account_number="A3").value, Decimal("0"))

    def test_history_page_flags_the_household_year(self):
        value(self.user, 2024, "1000", account="A1")
        value(self.user, 2024, "50", account="A2")
        value(self.user, 2025, "1000", account="A1")
        self.client.force_login(self.user)
        response = self.client.get(reverse("history"))
        groups = {g["year"]: g for g in response.context["year_groups"]}
        self.assertEqual(groups[2025]["missing"], ["A2"])
        self.assertEqual(groups[2025]["value_total"], Decimal("1000"))
        self.assertEqual(groups[2024]["missing"], [])
        self.assertContains(response, "Incomplete: no 2025 value for A2")

    def test_history_page_lists_holding_values_apart_without_inline_handlers(self):
        value(self.user, 2024, "1000", account="A1")
        value(self.user, 2024, "600", account="A1", symbol="LC")
        self.client.force_login(self.user)
        response = self.client.get(reverse("history"))
        groups = {g["year"]: g for g in response.context["year_groups"]}
        self.assertEqual(len(groups[2024]["holdings"]), 1)
        self.assertEqual(groups[2024]["value_total"], Decimal("1000"))
        content = response.content.decode()
        start = content.index("Holding values (1)")
        end = content.index("</details>", start)
        self.assertNotRegex(content[start:end], r'\son[a-z]+="')
        self.assertIn('data-confirm-delete="Delete this holding value?"', content[start:end])


class CaptureTests(HistoryFixture):
    """Bullet 3 plus holding entries, through a run of the real command."""

    def capture(self, *args, today):
        out = StringIO()
        with mock.patch(CAPTURE + "._today", return_value=today):
            call_command("capture_year_end_values", "--username", "hist114", *args, stdout=out)
        return out.getvalue()

    def test_upload_totaling_zero_or_less_is_reported_and_counted(self):
        upload = self.export([("Z9876", "Empty", "LC", "0.00")], "Dec-31-2025")
        out = self.capture(today=date(2026, 1, 10))
        self.assertIn(f"****9876: upload {upload.id} totals zero or less", out)
        self.assertIn("1 upload(s) passed over for a total of zero or less", out)
        self.assertNotIn("Z9876", out)
        self.assertFalse(HistoricalValue.objects.filter(account_number="Z9876").exists())

    def test_existing_account_value_gains_holding_values_only(self):
        self.export([("A1", "Brokerage", "LC", "610.00"),
                     ("A1", "Brokerage", "GV", "390.00"),
                     ("A2", "Other", "GV", "50.00")], "Dec-31-2025")
        value(self.user, 2025, "999", account="A1")   # captured before #114
        out = self.capture("--year", "2025", today=date(2026, 3, 1))
        self.assertEqual(HistoricalValue.objects.get(
            user=self.user, year=2025, account_number="A1", symbol="").value, Decimal("999"))
        self.assertEqual(dict(HistoricalValue.objects.filter(
            user=self.user, year=2025, account_number="A1").exclude(symbol="")
            .values_list("symbol", "value")),
            {"LC": Decimal("610.00"), "GV": Decimal("390.00")})
        self.assertIn("account value already recorded; added 2 holding value(s)", out)

    def test_holdings_only_backfill_records_nothing_else(self):
        self.export([("A1", "Brokerage", "LC", "610.00"),
                     ("A1", "Brokerage", "GV", "390.00"),
                     ("A2", "Other", "GV", "50.00")], "Dec-31-2025")
        value(self.user, 2025, "999", account="A1")
        self.capture("--year", "2025", "--holdings-only", today=date(2026, 3, 1))
        self.assertEqual(set(HistoricalValue.objects.filter(user=self.user, year=2025)
                             .values_list("account_number", "symbol")),
                         {("A1", ""), ("A1", "LC"), ("A1", "GV")})

    def test_csv_import_takes_holding_rows(self):
        from .history_service import import_history_csv
        csv_text = ("Year,Type,Account Number,Symbol,Label,Amount\n"
                    "2023,value,A1,LC,,600\n"
                    "2023,value,,,,5\n")
        with self.assertRaisesMessage(ValueError, "or both"):
            import_history_csv(StringIO(csv_text), self.user)
        import_history_csv(StringIO(csv_text.rsplit("2023,value,,,", 1)[0]), self.user)
        self.assertTrue(HistoricalValue.objects.filter(
            user=self.user, year=2023, account_number="A1", symbol="LC").exists())
        # A $0 year-end value is fine (an emptied account); negatives aren't.
        header = "Year,Type,Account Number,Symbol,Label,Amount\n"
        import_history_csv(StringIO(header + "2024,value,A3,,,0\n"), self.user)
        self.assertEqual(HistoricalValue.objects.get(user=self.user, year=2024,
                                                     account_number="A3").value, Decimal("0"))
        with self.assertRaisesMessage(ValueError, "can't be negative"):
            import_history_csv(StringIO(header + "2024,value,A3,,,-1\n"), self.user)
        with self.assertRaisesMessage(ValueError, "positive dollar value"):
            import_history_csv(StringIO(header + "2024,contribution,A3,,,0\n"), self.user)

    def test_holdings_only_skips_an_account_a_newer_export_left_out(self):
        self.export([("A1", "Brokerage", "LC", "610.00"),
                     ("A2", "Other", "GV", "50.00")], "Dec-31-2025")
        self.export([("A2", "Other", "GV", "51.00")], "Jan-02-2026")
        value(self.user, 2025, "610", account="A1")
        self.capture("--year", "2025", "--holdings-only", today=date(2026, 3, 1))
        self.assertFalse(HistoricalValue.objects.filter(
            user=self.user, account_number="A1").exclude(symbol="").exists())

    def test_holding_values_skip_blank_pending_and_nonpositive_rows(self):
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="x.csv",
                                              entry_count=5)
        AccountUpload.objects.filter(id=upload.id).update(
            as_of=timezone.make_aware(datetime(2025, 12, 31, 12)))
        for symbol, amount in (("LC", "600"), ("LC", "15"), ("BAD", "-5"), ("ZERO", "0"),
                               ("", "10"), ("Pending activity", "20")):
            AccountPosition.objects.create(upload=upload, account_number="B1", symbol=symbol,
                                           description="", quantity="1", current_value=amount)
        out = self.capture(today=date(2026, 1, 10))
        self.assertEqual(dict(HistoricalValue.objects.filter(
            user=self.user, year=2025, account_number="B1").exclude(symbol="")
            .values_list("symbol", "value")), {"LC": Decimal("615.00")})
        self.assertEqual(HistoricalValue.objects.get(
            user=self.user, year=2025, account_number="B1", symbol="").value, Decimal("640.00"))
        self.assertIn("holding values differ from the account value by 25.00", out)

    def test_capture_fills_in_holdings_missing_from_hand_entered_ones(self):
        self.export([("A1", "Brokerage", "LC", "610.00"),
                     ("A1", "Brokerage", "GV", "390.00"),
                     ("A2", "Other", "GV", "50.00")], "Dec-31-2025")
        value(self.user, 2025, "1000", account="A1")
        value(self.user, 2025, "605", account="A1", symbol="LC")   # entered by hand
        out = self.capture(today=date(2026, 1, 10))
        self.assertEqual(dict(HistoricalValue.objects.filter(
            user=self.user, year=2025, account_number="A1").exclude(symbol="")
            .values_list("symbol", "value")),
            {"LC": Decimal("605"), "GV": Decimal("390.00")})
        self.assertIn("1 existing holding value(s) differ from upload", out)
        self.assertNotIn("A1:", out)

    def test_top_up_never_mixes_two_uploads(self):
        # Jan 8 records A1 from the Dec 28 export; a later Dec 31 export with
        # another total must not add its NEW holding to those values.
        self.export([("A1", "Brokerage", "LC", "600.00"),
                     ("A1", "Brokerage", "GV", "400.00"),
                     ("A2", "Other", "GV", "50.00")], "Dec-28-2025")
        self.capture(today=date(2026, 1, 8))
        dec31 = self.export([("A1", "Brokerage", "LC", "650.00"),
                             ("A1", "Brokerage", "GV", "300.00"),
                             ("A1", "Brokerage", "NEW", "90.00"),
                             ("A2", "Other", "GV", "50.00")], "Dec-31-2025")
        out = self.capture(today=date(2026, 1, 9))
        self.assertEqual(set(HistoricalValue.objects.filter(
            user=self.user, year=2025, account_number="A1").exclude(symbol="")
            .values_list("symbol", flat=True)), {"LC", "GV"})
        self.assertIn(f"****: upload {dec31.id} totals differ from the recorded "
                      "account value; not adding its holdings", out)

    def test_existing_account_value_with_a_far_upload_stays_quiet(self):
        value(self.user, 2025, "999", account="A1")
        out = self.capture(today=date(2026, 1, 10))
        # Only the Nov 8 export: too far from the year end for holding values.
        self.assertFalse(HistoricalValue.objects.filter(
            user=self.user, year=2025, account_number="A1").exclude(symbol="").exists())
        self.assertNotIn("****A1", out.replace("****A2", ""))

    def test_time_travel_capture_then_history(self):
        """Two year-end captures on the scheduler's January dates, with the
        History section checked in between. (Exports are dated in the past:
        a file date after today falls back to the upload time.)"""
        lc_only = self.portfolio("lc", items=[("A1", "LC")])
        whole = self.portfolio("whole", whole=["A1"])

        # Dec 31, 2024 export; the Jan 10, 2025 run records it (1 day away).
        self.export([("A1", "Brokerage", "LC", "520.00"),
                     ("A1", "Brokerage", "GV", "380.00"),
                     ("A2", "Other", "GV", "40.00")], "Dec-31-2024")
        out = self.capture(today=date(2025, 1, 10))
        self.assertIn("Captured 2 account value(s) for 2024, with 3 holding value(s)", out)

        # Late 2025: A1 bought NEW, which the LC-only portfolio leaves out.
        self.export([("A1", "Brokerage", "LC", "700.00"),
                     ("A1", "Brokerage", "GV", "450.00"),
                     ("A1", "Brokerage", "NEW", "50.00"),
                     ("A2", "Other", "GV", "55.00")], "Nov-20-2025")
        with mock.patch(HISTORY, return_value=2025):
            lc_rows = self.rows(self.history(lc_only))
            whole_rows = self.rows(self.history(whole))
        self.assertEqual(lc_rows[2024]["value"], 520.0)
        self.assertEqual(lc_rows[2025]["value"], 700.0)   # live, same basis: no fake drop
        self.assertTrue(lc_rows[2025]["is_live"])
        self.assertEqual(whole_rows[2024]["value"], 900.0)
        self.assertEqual(whole_rows[2025]["value"], 1200.0)

        # Dec 30, 2025 export; the first scheduled run (Jan 8, 2026) takes it.
        self.export([("A1", "Brokerage", "LC", "710.00"),
                     ("A1", "Brokerage", "GV", "440.00"),
                     ("A1", "Brokerage", "NEW", "60.00"),
                     ("A2", "Other", "GV", "56.00")], "Dec-30-2025")
        out = self.capture(today=date(2026, 1, 8))
        self.assertIn("Captured 2 account value(s) for 2025, with 4 holding value(s)", out)
        lc_rows = self.rows(self.history(lc_only))      # current year 2026
        whole_rows = self.rows(self.history(whole))
        self.assertEqual(lc_rows[2025]["value"], 710.0)
        self.assertEqual(whole_rows[2025]["value"], 1210.0)
        self.assertEqual(lc_rows[2026]["value"], 710.0)   # today = the Dec 30 snapshot
        self.assertFalse(lc_rows[2025]["incomplete"])
        self.assertFalse(whole_rows[2024]["incomplete"])
        # A later run in the window changes nothing.
        before = HistoricalValue.objects.count()
        out = self.capture(today=date(2026, 1, 21))
        self.assertEqual(HistoricalValue.objects.count(), before)
        self.assertIn("2 already existed", out)

    def test_capture_output_masks_holding_lines(self):
        self.export([("ACCT-12345", "Brokerage", "LC", "620.00")], "Dec-31-2025")
        out = self.capture(today=date(2026, 1, 10))
        self.assertIn("****2345", out)
        self.assertNotIn("ACCT-12345", out)
        self.assertNotIn("hist114", out)


class MigrationReverseTests(TransactionTestCase):
    """0041 refuses to reverse while holding values exist (L1)."""

    latest = [("glidepath_app", "0041_historicalvalue_holding_entries")]
    before = [("glidepath_app", "0040_import_tokens")]

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_reverse_refuses_with_holding_values_and_works_without(self):
        user = User.objects.create(username="mig114", email="mig114@example.com")
        holding = value(user, 2024, "1", account="A1", symbol="LC")
        executor = MigrationExecutor(connection)
        with self.assertRaisesMessage(RuntimeError, "Can't reverse 0041: 1 year-end holding"):
            executor.migrate(self.before)
        holding.delete()
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
