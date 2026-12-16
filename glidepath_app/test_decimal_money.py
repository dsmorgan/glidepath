"""Money stored as Decimal; unvaluable rows are flagged, not counted as $0 (#110).

All fixtures are synthetic.
"""

import json
from datetime import date
from decimal import Decimal
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from .account_services import (
    analyze_portfolio, calculate_rebalance_recommendations, get_portfolio_analysis,
    import_etrade_csv, import_fidelity_csv, parse_nysaves_csv,
)
from .models import AccountPosition, AccountUpload, ImportToken, Portfolio, PortfolioItem, User
from . import import_tokens
from .money import parse_amount
from .test_rebalance import _login, build_portfolio


class ParseAmountTests(TestCase):
    def test_accepted_formats(self):
        cases = {
            "1234.56": "1234.56",
            "$1,234.56": "1234.56",
            "-$1,234.56": "-1234.56",
            "$-1,234.56": "-1234.56",
            "+$12.34": "12.34",
            "(1,234.56)": "-1234.56",
            "($25.00)": "-25.00",
            "−12.50": "-12.50",
            "  $ 1,000  ": "1000",
            "0": "0",
            "1,234.567": "1234.567",
            "0.000001": "0.000001",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_amount(text), Decimal(expected))

    def test_unreadable_text_is_none_not_zero(self):
        for text in (None, "", "   ", "--", "-", "n/a", "N/A", "$", "()", "abc",
                     "1.2.3", "NaN", "nan", "Infinity", "-inf", "sNaN", "(-5)",
                     "1e12", "-1000000000000", "(1,000,000,000,000)",
                     "99999999999999.99", "1e14"):
            with self.subTest(text=text):
                self.assertIsNone(parse_amount(text))

    def test_huge_exponents_are_none_not_overflow(self):
        # Decimal("1e1000000") builds, but abs() or negation raises Overflow.
        for text in ("1e1000000", "-1e1000000", "(1e1000000)", "($1e1000000)",
                     "1E+999999999", "0e1000000"):
            with self.subTest(text=text):
                self.assertIsNone(parse_amount(text))
        self.assertIsNone(parse_amount(Decimal("1e1000000")))
        self.assertIsNone(parse_amount(Decimal("-1e1000000")))

    def test_largest_amount_below_the_limit(self):
        self.assertEqual(parse_amount("999,999,999,999.999999"),
                         Decimal("999999999999.999999"))
        self.assertEqual(parse_amount("(999999999999.99)"), Decimal("-999999999999.99"))

    def test_decimal_passes_through(self):
        self.assertEqual(parse_amount(Decimal("5.5")), Decimal("5.5"))
        self.assertIsNone(parse_amount(Decimal("NaN")))


class PositionSaveTests(TestCase):
    def setUp(self):
        user = User.objects.create(username="ps", email="ps@example.com")
        self.upload = AccountUpload.objects.create(
            user=user, file_datetime="x", upload_type="fidelity", filename="f.csv",
            entry_count=1)

    def _position(self, **amounts):
        return AccountPosition.objects.create(
            upload=self.upload, account_number="X1", symbol="AAA", description="", **amounts)

    def test_save_parses_text_into_decimal_columns(self):
        p = self._position(quantity="1,000.5", last_price="$12.00",
                           current_value="$12,006.00")
        p.refresh_from_db()
        self.assertEqual(p.quantity_decimal, Decimal("1000.5"))
        self.assertEqual(p.last_price_decimal, Decimal("12"))
        self.assertEqual(p.current_value_decimal, Decimal("12006"))
        self.assertTrue(p.is_valued)

    def test_unreadable_and_blank_text_store_null(self):
        p = self._position(quantity="--", last_price="n/a", current_value="")
        p.refresh_from_db()
        self.assertIsNone(p.quantity_decimal)
        self.assertIsNone(p.last_price_decimal)
        self.assertIsNone(p.current_value_decimal)
        self.assertFalse(p.is_valued)

    def test_negative_values_are_kept(self):
        p = self._position(quantity="", current_value="($1,500.25)")
        p.refresh_from_db()
        self.assertEqual(p.current_value_decimal, Decimal("-1500.25"))

    def test_save_with_update_fields_refreshes_the_decimal(self):
        p = self._position(current_value="10")
        p.current_value = "--"
        p.save(update_fields=["current_value"])
        p.refresh_from_db()
        self.assertIsNone(p.current_value_decimal)

    def test_boundary_values_save_and_read_back(self):
        # SQLite keeps 15 significant digits; values just under the limit must
        # still read back (a too-large value used to save, then fail every read).
        for text, expected in (("999999999999.999999", Decimal("1000000000000")),
                               ("-999999999999.999999", Decimal("-1000000000000")),
                               ("999999999999.99", Decimal("999999999999.99")),
                               ("1e-1000000", Decimal("0"))):
            with self.subTest(text=text):
                p = self._position(quantity=text, last_price=text, current_value=text)
                p.refresh_from_db()
                for field in ("quantity_decimal", "last_price_decimal",
                              "current_value_decimal"):
                    self.assertEqual(getattr(p, field), expected)
                list(AccountPosition.objects.filter(pk=p.pk).values())  # reads cleanly

    def test_values_over_the_limit_store_null_and_read_back(self):
        for text in ("99999999999999.99", "1000000000000", "1e1000000", "(1e1000000)"):
            with self.subTest(text=text):
                p = self._position(quantity=text, last_price=text, current_value=text)
                p.refresh_from_db()
                self.assertIsNone(p.current_value_decimal)
                self.assertIsNone(p.quantity_decimal)
                self.assertEqual(p.current_value, text)

    def test_sub_cent_precision_survives_storage(self):
        p = self._position(current_value="10.005", quantity="123.456789")
        p.refresh_from_db()
        self.assertEqual(p.current_value_decimal, Decimal("10.005"))
        self.assertEqual(p.quantity_decimal, Decimal("123.456789"))


FIDELITY_CSV = (
    "Account Number,Account Name,Symbol,Description,Quantity,Last Price,"
    "Last Price Change,Current Value,Type\n"
    "Z111,Test IRA,AAA,Fund A,\"1,000\",$10.00,+$0.10,\"$10,000.00\",Cash\n"
    "Z111,Test IRA,BBB,Fund B,10,--,--,--,Cash\n"
    "Z111,Test IRA,Pending activity,,,,,($250.00),\n"
    "\n"
    "\"Date downloaded Jan-02-2026 9:00 a.m ET\"\n"
)


class ImportTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="imp", email="imp@example.com")

    def test_fidelity_import_populates_decimals(self):
        upload = import_fidelity_csv(BytesIO(FIDELITY_CSV.encode()), self.user, "f.csv")
        by_symbol = {p.symbol: p for p in upload.positions.all()}
        self.assertEqual(by_symbol["AAA"].current_value_decimal, Decimal("10000"))
        self.assertEqual(by_symbol["AAA"].quantity_decimal, Decimal("1000"))
        self.assertEqual(by_symbol["AAA"].last_price_decimal, Decimal("10"))
        self.assertIsNone(by_symbol["BBB"].current_value_decimal)
        self.assertEqual(by_symbol["BBB"].current_value, "--")  # original text kept
        self.assertEqual(by_symbol["Pendingactivity"].current_value_decimal, Decimal("-250"))

    def test_etrade_import_populates_decimals(self):
        text = (
            "Account Summary\n\n\"Test IRA -0000\",1000.00\n\n"
            "Symbol,Last Price $,Change $,Change %,Quantity,Price Paid $,Day's Gain $,"
            "Total Gain $,Total Gain %,Value $\n"
            "CCC,20.00,0.10,0.5,25,18.00,2.50,50.00,11.1,500.00\n"
            "DDD,n/a,,,5,,,,,n/a\n"
            "CASH,,,,,,,,,\"1,234.00\"\n"
            "\n"
            "Generated at Jan 02 2026 09:00 AM ET\n"
        )
        upload = import_etrade_csv(BytesIO(text.encode()), self.user, "e.csv")
        by_symbol = {p.symbol: p for p in upload.positions.all()}
        self.assertEqual(by_symbol["CCC"].current_value_decimal, Decimal("500"))
        self.assertIsNone(by_symbol["DDD"].current_value_decimal)
        self.assertEqual(by_symbol["CASH"].current_value_decimal, Decimal("1234"))
        self.assertEqual(by_symbol["CASH"].quantity_decimal, Decimal("1234"))

    def test_nysaves_import_populates_decimals(self):
        text = (
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "NYS-9,Kid,Moderate Growth Portfolio,12.5,20.00,\n"
        )
        upload = parse_nysaves_csv(BytesIO(text.encode()), self.user, "n.csv")["upload"]
        pos = upload.positions.get()
        self.assertEqual(pos.quantity_decimal, Decimal("12.5"))
        self.assertEqual(pos.last_price_decimal, Decimal("20"))
        self.assertEqual(pos.current_value_decimal, Decimal("250"))

    def test_bookmarklet_rejects_overflowing_units_without_a_500(self):
        _row, token = import_tokens.issue(self.user, created_by=self.user, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
        resp = self.client.post(reverse("nysaves_import_submit"), content_type="text/plain",
                                data=json.dumps({
                                    "token": token, "account_number": "NYS-8",
                                    "account_name": "Kid",
                                    "positions": [{"portfolio_name": "Moderate Growth Portfolio",
                                                   "units": "1e1000000", "unit_price": "20",
                                                   "current_value": "(1e1000000)"}]}))
        self.assertEqual(resp.status_code, 422)
        self.assertIn("invalid Units", resp.json()["error"])
        self.assertFalse(AccountUpload.objects.filter(user=self.user).exists())

    def test_bookmarklet_overflowing_value_falls_back_to_units_times_price(self):
        _row, token = import_tokens.issue(self.user, created_by=self.user, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
        resp = self.client.post(reverse("nysaves_import_submit"), content_type="text/plain",
                                data=json.dumps({
                                    "token": token, "account_number": "NYS-8",
                                    "account_name": "Kid",
                                    "positions": [{"portfolio_name": "Moderate Growth Portfolio",
                                                   "units": "10", "unit_price": "20",
                                                   "current_value": "-1e1000000"}]}))
        self.assertEqual(resp.status_code, 200)
        pos = AccountPosition.objects.get(upload__user=self.user)
        self.assertEqual(pos.current_value_decimal, Decimal("200"))

    def test_history_csv_rejects_overflowing_amount_without_crashing(self):
        from .history_service import import_history_csv
        text = ("Year,Type,Account Number,Symbol,Label,Amount\n"
                "2024,value,H1,,,1e1000000\n")
        with self.assertRaises(ValueError):
            import_history_csv(BytesIO(text.encode()), self.user)

    def test_accounts_page_warns_about_unreadable_values(self):
        _login(self.client, self.user)
        resp = self.client.post(reverse("accounts"), {
            "files": SimpleUploadedFile("f.csv", FIDELITY_CSV.encode(), content_type="text/csv"),
        }, follow=True)
        self.assertContains(resp, "1 position(s) have a blank or unreadable value")
        self.assertContains(resp, "BBB (value &quot;--&quot;)")


class UnvaluedAnalysisTests(TestCase):
    """An unreadable value is flagged and left out, never counted as $0."""

    def setUp(self):
        self.user = User.objects.create(username="uv", email="uv@example.com")
        self.pf = build_portfolio(self.user, [
            ("LC", "Large Cap", "$6,000.00", True),
            ("GV", "Govt", "4,000", True),
            ("XX", "Large Cap", "n/a", True),
            ("PendingActivity", None, "(500.00)", False),
            ("MARGINCASH", None, "-$1,500.00", False),
        ])
        _login(self.client, self.user)

    def test_unvalued_row_is_reported_and_excluded(self):
        analysis = analyze_portfolio(self.pf)
        self.assertEqual(analysis["unvalued"],
                         [{"account_number": "ACC1", "ticker": "XX", "text": "n/a"}])
        self.assertEqual(analysis["invested_total"], Decimal("10000.00"))
        self.assertEqual(analysis["pending_total"], Decimal("-500.00"))
        self.assertEqual(analysis["unmapped_negative_total"], Decimal("-1500.00"))
        self.assertEqual(analysis["total_value"], Decimal("8000.00"))
        tickers = [s["ticker"] for c in analysis["category_details"] for s in c["symbols"]]
        self.assertNotIn("XX", tickers)
        self.assertTrue(any('ACC1 · XX (value "n/a")' in w for w in analysis["warnings"]))

    def test_blank_value_is_reported_as_no_value(self):
        AccountPosition.objects.filter(symbol="XX").update(
            current_value="", current_value_decimal=None)
        warnings = analyze_portfolio(self.pf)["warnings"]
        self.assertTrue(any("ACC1 · XX (no value)" in w for w in warnings))

    def test_analysis_is_decimal_and_payload_is_json_floats(self):
        analysis = analyze_portfolio(self.pf)
        self.assertIsInstance(analysis["total_value"], Decimal)
        self.assertIsInstance(analysis["category_details"][0]["subtotal"], Decimal)
        payload = get_portfolio_analysis(self.pf)
        self.assertEqual(payload["total_value"], 8000.0)
        self.assertIsInstance(payload["total_value"], float)
        # Plain floats, no Decimal. Symbol rows carry their price date
        # (ADR-0014), which |json_script's encoder writes as an ISO string.
        def dates_only(value):
            if isinstance(value, date):
                return value.isoformat()
            raise TypeError(type(value).__name__)
        json.dumps(payload["category_details"], default=dates_only)
        json.dumps(payload["class_breakdown"])

    def test_rebalance_notes_the_unvalued_holding(self):
        rb = calculate_rebalance_recommendations(self.pf, 2.0)
        self.assertIn("1 holding(s) could not be valued and are not part of this plan.",
                      rb["notes"])
        # Excluded amounts are still noted, and the plan is still built.
        self.assertTrue(any("pending activity" in n for n in rb["notes"]))
        self.assertTrue(rb["net_balanced"])

    def test_portfolio_page_shows_the_warning(self):
        resp = self.client.get(reverse("portfolios"), {"portfolio": str(self.pf.id)})
        self.assertContains(resp, "1 holding(s) could not be valued")
        self.assertContains(resp, "could not be valued and are not part of this plan.")

    def test_modeling_page_shows_the_warning(self):
        resp = self.client.get(reverse("modeling"), {"portfolio": str(self.pf.id)})
        self.assertContains(resp, "1 holding(s) could not be valued")

    def test_csv_export_lists_unvalued_holdings(self):
        import csv
        from io import StringIO
        resp = self.client.get(reverse("download_portfolio_csv", args=[self.pf.id]))
        rows = list(csv.reader(StringIO(resp.content.decode())))
        self.assertIn(["Unvalued", "ACC1", "XX", "n/a", "", ""], rows)
        totals = {r[0]: r for r in rows if r}
        self.assertEqual(totals["Total Portfolio Value"][2], "$8000.00")

    def test_nan_tolerance_does_not_crash_the_page(self):
        resp = self.client.get(reverse("portfolios"),
                               {"portfolio": str(self.pf.id), "tolerance": "nan"})
        self.assertEqual(resp.status_code, 200)

    def test_all_holdings_unvalued_gives_no_value_message_with_note(self):
        other = User.objects.create(username="uv2", email="uv2@example.com")
        pf = build_portfolio(other, [("ZZ", "Large Cap", "--", True)])
        rb = calculate_rebalance_recommendations(pf, 2.0)
        self.assertEqual(rb["message"], "Portfolio has no value")
        self.assertIn("1 holding(s) could not be valued and are not part of this plan.",
                      rb["notes"])


class EducationDashboardUnvaluedTests(TestCase):
    def test_dashboard_shows_the_warning(self):
        user = User.objects.create(username="ed", email="ed@example.com")
        text = (
            "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
            "NYS-7,Kid,Moderate Growth Portfolio,50,20.00,\n"
        )
        upload = parse_nysaves_csv(BytesIO(text.encode()), user, "n.csv")["upload"]
        # A row stored before #110 whose text never parsed.
        AccountPosition.objects.filter(upload=upload).update(
            current_value="n/a", current_value_decimal=None)
        pf = Portfolio.objects.create(user=user, name="529", account_type="education",
                                      year_born=2015, enrollment_age=18)
        PortfolioItem.objects.create(portfolio=pf, account_number="NYS-7",
                                     symbol=upload.positions.get().symbol)
        _login(self.client, user)
        resp = self.client.get(reverse("education_dashboard", args=[pf.id]))
        self.assertContains(resp, "1 holding(s) could not be valued")


class DataMigrationTests(TransactionTestCase):
    """0035 parses existing text into the Decimal columns; junk stays NULL."""

    before = [("glidepath_app", "0034_accountposition_decimal_amounts")]
    after = [("glidepath_app", "0035_parse_accountposition_amounts")]

    def tearDown(self):
        # Leave the schema fully migrated for the tests that follow.
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_parses_existing_rows(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        apps = executor.loader.project_state(self.before).apps
        User_ = apps.get_model("glidepath_app", "User")
        Upload = apps.get_model("glidepath_app", "AccountUpload")
        Position = apps.get_model("glidepath_app", "AccountPosition")
        user = User_.objects.create(username="mig", email="mig@example.com")
        upload = Upload.objects.create(user=user, file_datetime="x", upload_type="fidelity",
                                       filename="m.csv", entry_count=0)
        rows = {
            "A": ("1,000.5", "$12.00", "$12,006.00"),
            "B": ("--", "n/a", "--"),
            "C": ("", "", ""),
            "D": ("", "", "($1,500.25)"),
            "E": ("10", "", "-$20.00"),
            "F": ("1", "N/A", "NaN"),
            "G": ("1", "", "1e20"),
            "H": ("1e1000000", "(1e1000000)", "-1e1000000"),
            "I": ("999999999999.99", "", "99999999999999.99"),
        }
        # More than one batch, to exercise the keyset paging.
        for i in range(1203):
            rows[f"bulk{i:04d}"] = ("1", "2", f"${i},000.10")
        for symbol, (qty, price, value) in rows.items():
            Position.objects.create(upload=upload, account_number="M1", account_name="",
                                    symbol=symbol, description="", quantity=qty,
                                    last_price=price, current_value=value)

        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(self.after)
        apps = executor.loader.project_state(self.after).apps
        Position = apps.get_model("glidepath_app", "AccountPosition")
        got = {p.symbol: (p.quantity_decimal, p.last_price_decimal, p.current_value_decimal)
               for p in Position.objects.all()}

        self.assertEqual(got["A"], (Decimal("1000.5"), Decimal("12"), Decimal("12006")))
        self.assertEqual(got["B"], (None, None, None))
        self.assertEqual(got["C"], (None, None, None))
        self.assertEqual(got["D"], (None, None, Decimal("-1500.25")))
        self.assertEqual(got["E"], (Decimal("10"), None, Decimal("-20")))
        self.assertEqual(got["F"], (Decimal("1"), None, None))
        self.assertEqual(got["G"], (Decimal("1"), None, None))
        self.assertEqual(got["H"], (None, None, None))  # Overflow must not abort 0035
        self.assertEqual(got["I"], (Decimal("999999999999.99"), None, None))
        self.assertEqual(got["bulk1202"][2], Decimal("1202000.10"))
        self.assertEqual(
            sum(1 for k, v in got.items() if k.startswith("bulk") and v[2] is not None), 1203)
        # Original text is untouched.
        self.assertEqual(Position.objects.get(symbol="B").current_value, "--")
