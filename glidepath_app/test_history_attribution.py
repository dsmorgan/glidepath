"""Year-end history follows portfolio membership (#114, ADR-0014).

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
from django.test import TestCase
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

    def test_part_of_an_account_uses_its_holding_values_not_the_account(self):
        value(self.user, 2024, "1000", account="A1")
        value(self.user, 2024, "600", account="A1", symbol="LC")
        value(self.user, 2024, "400", account="A1", symbol="GV")
        pf = self.portfolio(items=[("A1", "LC")])
        rows = self.rows(self.history(pf))
        self.assertEqual(rows[2024]["value"], 600.0)
        # Today's point uses the same basis: no fake drop from 1,000 to 600.
        self.assertEqual(rows[2026]["value"], 600.0)
        self.assertTrue(rows[2026]["is_live"])

    def test_two_portfolios_split_an_account_without_both_claiming_it(self):
        value(self.user, 2024, "1000", account="A1")
        value(self.user, 2024, "600", account="A1", symbol="LC")
        value(self.user, 2024, "400", account="A1", symbol="GV")
        lc = self.portfolio("lc", items=[("A1", "LC")])
        gv = self.portfolio("gv", items=[("A1", "GV")])
        self.assertEqual(portfolio_year_end_values(lc), {2024: Decimal("600")})
        self.assertEqual(portfolio_year_end_values(gv), {2024: Decimal("400")})

    def test_two_whole_account_portfolios_each_show_it_and_the_household_counts_it_once(self):
        value(self.user, 2024, "1000", account="A1")
        value(self.user, 2024, "600", account="A1", symbol="LC")
        value(self.user, 2024, "400", account="A1", symbol="GV")
        value(self.user, 2024, "50", account="A2")
        first = self.portfolio("one", whole=["A1"])
        second = self.portfolio("two", whole=["A1"])
        self.assertEqual(portfolio_year_end_values(first), {2024: Decimal("1000")})
        self.assertEqual(portfolio_year_end_values(second), {2024: Decimal("1000")})
        # Household: A1 once (holding entries don't add to its account entry), plus A2.
        self.assertEqual(household_year_end_totals(self.user)[2024]["total"], Decimal("1050"))

    def test_household_uses_holding_entries_when_an_account_has_no_account_entry(self):
        value(self.user, 2024, "600", account="A1", symbol="LC")
        value(self.user, 2024, "400", account="A1", symbol="GV")
        value(self.user, 2024, "70", symbol="VTI")   # a fund entry is added as is
        self.assertEqual(household_year_end_totals(self.user)[2024]["total"], Decimal("1070"))

    def test_symbol_level_portfolio_listing_every_holding_keeps_account_values(self):
        # A portfolio from before #113 lists each holding of A1; years captured
        # as account entries only must still count.
        value(self.user, 2023, "900", account="A1")
        pf = self.portfolio(items=[("A1", "LC"), ("A1", "GV")])
        self.assertEqual(portfolio_year_end_values(pf), {2023: Decimal("900")})
        flow(self.user, 2023, "100", "A1")
        self.assertEqual(portfolio_cash_flows(pf)[2023]["contributions"], Decimal("100"))

    def test_account_value_never_stands_in_for_part_of_an_account(self):
        value(self.user, 2023, "900", account="A1")
        pf = self.portfolio(items=[("A1", "LC")])
        self.assertEqual(portfolio_year_end_values(pf), {})

    def test_member_symbol_missing_from_the_years_holdings_counts_as_zero(self):
        # A1's 2023 holdings list only GV: LC wasn't held then.
        value(self.user, 2023, "300", account="A1", symbol="GV")
        value(self.user, 2024, "600", account="A1", symbol="LC")
        value(self.user, 2024, "400", account="A1", symbol="GV")
        pf = self.portfolio(items=[("A1", "LC")])
        history = self.history(pf)
        rows = self.rows(history)
        self.assertEqual(rows[2023]["value"], 0.0)
        self.assertFalse(rows[2023]["incomplete"])

    def test_fund_entries_fill_in_for_symbol_members_but_not_whole_accounts(self):
        value(self.user, 2022, "100", symbol="LC")
        symbol_level = self.portfolio("s", items=[("A1", "LC")])
        whole = self.portfolio("w", whole=["A1"])
        self.assertEqual(portfolio_year_end_values(symbol_level), {2022: Decimal("100")})
        self.assertEqual(portfolio_year_end_values(whole), {})

    def test_flows_of_a_partly_held_account_are_left_out_and_reported(self):
        value(self.user, 2024, "600", account="A1", symbol="LC")
        value(self.user, 2024, "400", account="A1", symbol="GV")
        flow(self.user, 2024, "500", "A1")
        flow(self.user, 2024, "20", "A2")
        pf = self.portfolio(items=[("A1", "LC")], whole=["A2"])
        value(self.user, 2024, "50", account="A2")
        self.assertEqual(portfolio_cash_flows(pf),
                         {2024: {"contributions": Decimal("20"), "withdrawals": Decimal("0")}})
        history = self.history(pf)
        self.assertEqual(history["left_out_flows"], ["A1"])
        self.client.force_login(self.user)
        content = self.client.get(reverse("portfolios"), {"portfolio": pf.id}).content.decode()
        self.assertIn("Contributions and withdrawals for A1 are left out", content)

    def test_whole_account_flows_count_in_full(self):
        value(self.user, 2024, "1000", account="A1")
        flow(self.user, 2024, "500", "A1")
        flow(self.user, 2024, "100", "A1", flow_type="withdrawal")
        pf = self.portfolio(whole=["A1"])
        self.assertEqual(portfolio_cash_flows(pf),
                         {2024: {"contributions": Decimal("500"), "withdrawals": Decimal("100")}})
        self.assertEqual(self.history(pf)["left_out_flows"], [])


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
        self.assertFalse(history["benchmark_skipped_incomplete"])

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
        self.assertTrue(history["benchmark_skipped_incomplete"])
        self.client.force_login(self.user)
        content = self.client.get(reverse("portfolios"),
                                  {"portfolio": pf.id, "benchmark": self.bench.id}).content.decode()
        self.assertIn("starts in 2022, the first complete year", content)
        self.assertIn("2021: no value for A2", content)
        self.assertIn(">partial</span>", content)

    def test_a_year_with_no_entries_at_all_shows_flagged(self):
        value(self.user, 2022, "1000", account="A1")
        value(self.user, 2024, "1000", account="A1")
        AccountUpload.objects.filter(user=self.user).update(
            as_of=timezone.make_aware(datetime(2024, 11, 8)))
        pf = self.portfolio(whole=["A1"])
        rows = self.rows(self.history(pf))
        self.assertIsNone(rows[2023]["value"])
        self.assertEqual(rows[2023]["missing"], ["A1"])

    def test_last_year_without_a_capture_is_flagged(self):
        # Uploads show A1 existed in 2025, but no 2025 value was recorded.
        value(self.user, 2024, "1000", account="A1")
        pf = self.portfolio(whole=["A1"])
        self.assertEqual(self.history(pf)["incomplete_years"], [2025])

    def test_symbol_member_missing_is_labeled_with_its_symbol(self):
        value(self.user, 2024, "600", account="A1", symbol="LC")
        value(self.user, 2024, "400", account="A1", symbol="GV")
        pf = self.portfolio(items=[("A1", "LC")])
        rows = self.rows(self.history(pf))
        self.assertEqual(rows[2025]["missing"], ["A1 (LC)"])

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
