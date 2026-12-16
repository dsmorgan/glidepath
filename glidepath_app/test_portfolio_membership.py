"""Account-level portfolio membership (#113).

A portfolio includes whole accounts (PortfolioAccount, holdings bought later
included) or single holdings (PortfolioItem). Fixtures are synthetic.
"""
from decimal import Decimal
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse

from .account_services import (
    analyze_portfolio, calculate_rebalance_recommendations, current_uploads,
    import_fidelity_csv, ingest_nysaves_rows, member_holdings, member_pairs,
    portfolio_membership, sync_accounts, _education_provider_ids,
)
from .history_service import portfolio_cash_flows, portfolio_year_end_values
from .models import (
    Account, AccountPosition, AccountUpload, AssetCategory, Fund,
    HistoricalCashFlow, HistoricalValue, Portfolio, PortfolioAccount,
    PortfolioItem, User,
)
from .services import import_glidepath_rules
from .account_services import Membership
from .views import (
    _posted_membership, _provider_for_education_portfolio, _save_membership,
)

RULES = (
    "gt-retire-age,lt-retire-age,Stocks,Bonds,Stocks:Large Cap,Bonds:Govt\n"
    "-100,100,60,40,60,40\n"
)


def fidelity_csv(rows, day="Nov-08-2025"):
    """rows: (account_number, account_name, symbol, value)."""
    lines = ["Account Number,Account Name,Symbol,Description,Quantity,Last Price,"
             "Current Value"]
    lines += [f"{a},{n},{s},{s} FUND,10,$1.00,${v}" for a, n, s, v in rows]
    lines += ["", '"Synthetic footer text."', "",
              f'"Date downloaded {day} 7:54 p.m ET"']
    return SimpleUploadedFile("f.csv", "\n".join(lines).encode(), content_type="text/csv")


def funds():
    """LC = Large Cap, GV = Govt, NEW = Large Cap (the fund bought later)."""
    large = AssetCategory.objects.filter(name="Large Cap").first()
    govt = AssetCategory.objects.filter(name="Govt").first()
    Fund.objects.get_or_create(ticker="LC", defaults={"name": "LC", "category": large})
    Fund.objects.get_or_create(ticker="NEW", defaults={"name": "NEW", "category": large})
    Fund.objects.get_or_create(ticker="GV", defaults={"name": "GV", "category": govt})


def login(client, user, admin=False, act_as=None):
    """Sign in; the role comes from user.role (admin is kept for call sites)."""
    client.force_login(user)
    if act_as is not None:
        session = client.session
        session["selected_user_id"] = str(act_as.id)
        session.save()


class MembershipAnalysisTests(TestCase):
    """Drift, warnings and the other consumers follow membership."""

    def setUp(self):
        self.user = User.objects.create(username="m", email="m@example.com")
        self.rules = import_glidepath_rules(
            SimpleUploadedFile("r.csv", RULES.encode(), content_type="text/csv"))
        funds()
        # First export: A1 holds LC and GV; A2 holds GV.
        import_fidelity_csv(fidelity_csv([
            ("A1", "Brokerage", "LC", "600.00"),
            ("A1", "Brokerage", "GV", "400.00"),
            ("A2", "Other", "GV", "50.00"),
        ], day="Nov-08-2025"), self.user, "f1.csv")

    def _portfolio(self, name="pf"):
        return Portfolio.objects.create(
            user=self.user, name=name, ruleset=self.rules, year_born=1990,
            retirement_age=65)

    def _buy_new_fund(self):
        """A newer export: A1 bought NEW."""
        import_fidelity_csv(fidelity_csv([
            ("A1", "Brokerage", "LC", "600.00"),
            ("A1", "Brokerage", "GV", "400.00"),
            ("A1", "Brokerage", "NEW", "250.00"),
            ("A2", "Other", "GV", "50.00"),
        ], day="Nov-20-2025"), self.user, "f2.csv")

    def _whole(self, pf, number="A1"):
        return PortfolioAccount.objects.create(
            portfolio=pf, account=Account.objects.get(user=self.user, account_number=number))

    @staticmethod
    def _tickers(analysis):
        return {s["ticker"] for d in analysis["category_details"] for s in d["symbols"]}

    def test_new_holding_in_whole_account_appears_in_drift_without_editing(self):
        pf = self._portfolio()
        self._whole(pf)
        before = analyze_portfolio(pf)
        self.assertEqual(before["total_value"], Decimal("1000.00"))
        self._buy_new_fund()
        after = analyze_portfolio(pf)
        self.assertEqual(after["total_value"], Decimal("1250.00"))
        self.assertIn("NEW", self._tickers(after))
        self.assertEqual(after["category_breakdown"]["Stocks:Large Cap"], Decimal("850.00"))
        large = next(d for d in after["category_details"] if d["category"] == "Large Cap")
        # Drift is against the new total: 60% of 1250 = 750, held 850.
        self.assertEqual(large["target_dollar"], Decimal("750.00"))
        self.assertEqual(large["difference"], Decimal("-100.00"))
        self.assertEqual(after["excluded_holdings"], [])
        self.assertEqual([r["account_number"] for r in after["holdings_as_of"]], ["A1"])

    def test_symbol_level_portfolio_is_unchanged_and_warns_about_the_new_fund(self):
        pf = self._portfolio()
        for symbol in ("LC", "GV"):
            PortfolioItem.objects.create(portfolio=pf, account_number="A1", symbol=symbol)
        self.assertEqual(analyze_portfolio(pf)["excluded_holdings"], [])
        self._buy_new_fund()
        analysis = analyze_portfolio(pf)
        self.assertEqual(analysis["total_value"], Decimal("1000.00"))
        self.assertNotIn("NEW", self._tickers(analysis))
        self.assertEqual(analysis["excluded_holdings"], [
            {"account_number": "A1", "ticker": "NEW", "value": Decimal("250.000000")}])
        warning = next(w for w in analysis["warnings"] if "in no portfolio" in w)
        self.assertIn("A1 · NEW ($250.00)", warning)
        self.assertIn("whole account", warning)

    def test_holding_kept_in_another_portfolio_is_not_warned(self):
        pf = self._portfolio()
        PortfolioItem.objects.create(portfolio=pf, account_number="A1", symbol="LC")
        other = self._portfolio("other")
        PortfolioItem.objects.create(portfolio=other, account_number="A1", symbol="GV")
        self.assertEqual(analyze_portfolio(pf)["excluded_holdings"], [])
        self._buy_new_fund()
        self.assertEqual([h["ticker"] for h in analyze_portfolio(pf)["excluded_holdings"]],
                         ["NEW"])
        # Another portfolio that takes A1 whole covers everything in it.
        self._whole(other)
        self.assertEqual(analyze_portfolio(pf)["excluded_holdings"], [])

    def test_another_users_portfolio_does_not_cover_a_holding(self):
        pf = self._portfolio()
        PortfolioItem.objects.create(portfolio=pf, account_number="A1", symbol="LC")
        stranger = User.objects.create(username="s", email="s@example.com")
        theirs = Portfolio.objects.create(user=stranger, name="theirs")
        PortfolioItem.objects.create(portfolio=theirs, account_number="A1", symbol="GV")
        self.assertEqual([h["ticker"] for h in analyze_portfolio(pf)["excluded_holdings"]],
                         ["GV"])

    def test_pending_activity_is_never_warned_as_excluded(self):
        pf = self._portfolio()
        for symbol in ("LC", "GV"):
            PortfolioItem.objects.create(portfolio=pf, account_number="A1", symbol=symbol)
        upload = current_uploads(self.user, ["A1"])["A1"]
        AccountPosition.objects.create(upload=upload, account_number="A1",
                                       symbol="PendingActivity", description="",
                                       current_value="-5.00")
        self.assertEqual(analyze_portfolio(pf)["excluded_holdings"], [])

    def test_unvalued_excluded_holding_is_listed_without_a_value(self):
        pf = self._portfolio()
        PortfolioItem.objects.create(portfolio=pf, account_number="A1", symbol="LC")
        PortfolioItem.objects.create(portfolio=pf, account_number="A1", symbol="GV")
        upload = current_uploads(self.user, ["A1"])["A1"]
        AccountPosition.objects.create(upload=upload, account_number="A1", symbol="ODD",
                                       description="", current_value="--")
        analysis = analyze_portfolio(pf)
        self.assertEqual(analysis["excluded_holdings"],
                         [{"account_number": "A1", "ticker": "ODD", "value": None}])
        self.assertTrue(any("A1 · ODD (no value)" in w for w in analysis["warnings"]))

    def test_whole_account_and_symbol_rows_for_one_account_count_once(self):
        pf = self._portfolio()
        self._whole(pf)
        PortfolioItem.objects.create(portfolio=pf, account_number="A1", symbol="LC")
        membership = portfolio_membership(pf)
        self.assertEqual(membership.whole, {"A1"})
        self.assertEqual(membership.symbols, {})
        self.assertEqual(analyze_portfolio(pf)["total_value"], Decimal("1000.00"))

    def test_a_whole_account_row_crossing_owners_is_ignored(self):
        stranger = User.objects.create(username="s", email="s@example.com")
        import_fidelity_csv(fidelity_csv([("S1", "Theirs", "LC", "999.00")]),
                            stranger, "s.csv")
        pf = self._portfolio()
        PortfolioAccount.objects.create(
            portfolio=pf, account=Account.objects.get(user=stranger, account_number="S1"))
        self.assertFalse(portfolio_membership(pf))
        self.assertEqual(analyze_portfolio(pf)["total_value"], Decimal("0.00"))

    def test_member_pairs_combines_items_and_current_whole_holdings(self):
        pf = self._portfolio()
        self._whole(pf)
        PortfolioItem.objects.create(portfolio=pf, account_number="A2", symbol="GV")
        PortfolioItem.objects.create(portfolio=pf, account_number="A2", symbol="SOLD")
        self._buy_new_fund()
        self.assertEqual(member_pairs(pf), {
            ("A1", "LC"), ("A1", "GV"), ("A1", "NEW"), ("A2", "GV"), ("A2", "SOLD")})

    def test_rebalance_includes_the_new_holding(self):
        pf = self._portfolio()
        self._whole(pf)
        self._buy_new_fund()
        plan = calculate_rebalance_recommendations(pf, 0)
        sells = [r for r in plan["recommendations"] if r["action"] == "Sell"]
        self.assertTrue(sells)
        self.assertEqual(sells[0]["category"], "Large Cap")

    def test_balance_info_reports_excluded_holdings_for_modeling(self):
        pf = self._portfolio()
        PortfolioItem.objects.create(portfolio=pf, account_number="A1", symbol="LC")
        info = pf.get_balance_info()
        self.assertEqual(info["excluded_positions"],
                         [{"account_number": "A1", "ticker": "GV", "value": 400.0}])

    def test_modeling_page_warns_about_excluded_holdings(self):
        pf = self._portfolio()
        PortfolioItem.objects.create(portfolio=pf, account_number="A1", symbol="LC")
        login(self.client, self.user)
        content = self.client.get(reverse("modeling"), {"portfolio": pf.id}).content.decode()
        self.assertIn("in no portfolio", content)
        self.assertIn("A1 · GV ($400.00)", content)

    def test_history_attributes_whole_account_values_and_flows(self):
        pf = self._portfolio()
        self._whole(pf)
        HistoricalValue.objects.create(user=self.user, year=2024, account_number="A1",
                                       value=Decimal("900"))
        HistoricalValue.objects.create(user=self.user, year=2023, symbol="LC",
                                       value=Decimal("100"))
        HistoricalCashFlow.objects.create(user=self.user, year=2024, account_number="A1",
                                          flow_type="contribution", amount=Decimal("50"))
        HistoricalCashFlow.objects.create(user=self.user, year=2024, account_number="A2",
                                          flow_type="contribution", amount=Decimal("7"))
        # The LC fund entry names no account, so it never stands in for a
        # whole-account member (#114: it could be another account's LC).
        self.assertEqual(portfolio_year_end_values(pf), {2024: Decimal("900")})
        self.assertEqual(portfolio_cash_flows(pf)[2024]["contributions"], Decimal("50"))

    def test_history_for_symbol_level_portfolio_is_unchanged(self):
        pf = self._portfolio()
        PortfolioItem.objects.create(portfolio=pf, account_number="A1", symbol="LC")
        HistoricalValue.objects.create(user=self.user, year=2023, symbol="LC",
                                       value=Decimal("100"))
        HistoricalValue.objects.create(user=self.user, year=2023, symbol="GV",
                                       value=Decimal("40"))
        self.assertEqual(portfolio_year_end_values(pf), {2023: Decimal("100")})

    def test_portfolio_page_shows_the_warning_and_unassigned_accounts(self):
        pf = self._portfolio()
        PortfolioItem.objects.create(portfolio=pf, account_number="A1", symbol="LC")
        login(self.client, self.user)
        content = self.client.get(reverse("portfolios"), {"portfolio": pf.id}).content.decode()
        self.assertIn("A1 · GV ($400.00)", content)
        # A2 is in no portfolio at all.
        self.assertIn('id="unassigned-accounts"', content)
        self.assertIn("1 account(s) with holdings are in no portfolio", content)
        self._whole(self._portfolio("other"), "A2")
        content = self.client.get(reverse("portfolios")).content.decode()
        self.assertNotIn('id="unassigned-accounts"', content)

    def test_unassigned_list_ignores_a_row_crossing_owners(self):
        stranger = User.objects.create(username="s", email="s@example.com")
        import_fidelity_csv(fidelity_csv([("A2", "Theirs", "GV", "1.00")]), stranger, "s.csv")
        pf = self._portfolio()
        self._whole(pf, "A1")
        # A stray row pointing at the stranger's A2 must not hide the user's A2.
        PortfolioAccount.objects.create(
            portfolio=pf, account=Account.objects.get(user=stranger, account_number="A2"))
        login(self.client, self.user)
        content = self.client.get(reverse("portfolios")).content.decode()
        self.assertIn("1 account(s) with holdings are in no portfolio", content)

    def test_warning_shows_when_nothing_chosen_is_still_held(self):
        # The only chosen holding was sold; the new fund is all that's left.
        pf = self._portfolio()
        PortfolioItem.objects.create(portfolio=pf, account_number="A2", symbol="OLD")
        login(self.client, self.user)
        content = self.client.get(reverse("portfolios"), {"portfolio": pf.id}).content.decode()
        self.assertIn("A2 · GV ($50.00)", content)


class EducationMembershipTests(TestCase):
    """The 529 dashboard and provider lookups follow whole-account membership."""

    def setUp(self):
        self.user = User.objects.create(username="e", email="e@example.com")
        ingest_nysaves_rows([{"Account Number": "N1", "Account Name": "Kid",
                              "Portfolio Name": "Moderate Growth Portfolio",
                              "Units": "10", "Unit Price": "10.00"}],
                            self.user, "n1.csv")
        self.pf = Portfolio.objects.create(user=self.user, name="529",
                                           account_type="education")
        PortfolioAccount.objects.create(
            portfolio=self.pf, account=Account.objects.get(user=self.user, account_number="N1"))

    def _add_fund(self):
        ingest_nysaves_rows([
            {"Account Number": "N1", "Account Name": "Kid",
             "Portfolio Name": "Moderate Growth Portfolio", "Units": "10", "Unit Price": "10.00"},
            {"Account Number": "N1", "Account Name": "Kid",
             "Portfolio Name": "Growth Stock Index Portfolio", "Units": "5", "Unit Price": "20.00"},
        ], self.user, "n2.csv")

    def test_dashboard_lists_a_fund_added_later(self):
        self._add_fund()
        login(self.client, self.user)
        response = self.client.get(reverse("education_dashboard", args=[self.pf.id]))
        names = [h["fund_name"] for h in response.context["holdings"]]
        self.assertEqual(len(names), 2)
        self.assertTrue(any("Growth Stock Index" in n for n in names))
        self.assertAlmostEqual(response.context["analysis_data"]["total_value"], 200.0)

    def test_provider_lookups_use_whole_account_holdings(self):
        provider_id = (AccountPosition.objects.filter(upload__user=self.user).first()
                       .virtual_fund.provider_id)
        self.assertEqual(_education_provider_ids(self.pf), {provider_id})
        self.assertEqual(_provider_for_education_portfolio(self.pf).pk, provider_id)

    def test_member_holdings_by_upload_type(self):
        holdings = member_holdings(self.pf, upload_type="fidelity")
        self.assertEqual(holdings["included"], [])
        self.assertEqual(len(member_holdings(self.pf, upload_type="nysaves")["included"]), 1)


class MembershipEditTests(TestCase):
    """The create/edit picker: group by account, offer whole account."""

    def setUp(self):
        self.user = User.objects.create(username="u", email="u@example.com")
        # An older export held OLD; the current one doesn't.
        import_fidelity_csv(fidelity_csv([("A1", "Brokerage", "OLD", "5.00")],
                                         day="Oct-01-2025"), self.user, "old.csv")
        import_fidelity_csv(fidelity_csv([
            ("A1", "Brokerage", "LC", "600.00"),
            ("A1", "Brokerage", "GV", "400.00"),
            ("A2", "Other", "GV", "50.00"),
        ]), self.user, "f.csv")
        self.a1 = Account.objects.get(user=self.user, account_number="A1")
        self.a2 = Account.objects.get(user=self.user, account_number="A2")
        self.pf = Portfolio.objects.create(user=self.user, name="pf")
        login(self.client, self.user)

    def _form(self, **extra):
        data = {"name": "pf", "account_type": "retirement", "college_duration_years": 4}
        data.update(extra)
        return data

    def _groups(self, response):
        return {g["account_number"]: g for g in response.context["account_groups"]}

    def test_edit_page_lists_current_holdings_grouped_by_account(self):
        PortfolioItem.objects.create(portfolio=self.pf, account_number="A1", symbol="LC")
        response = self.client.get(reverse("edit_portfolio", args=[self.pf.id]))
        groups = self._groups(response)
        self.assertEqual(set(groups), {"A1", "A2"})
        a1 = groups["A1"]
        self.assertEqual(a1["mode"], "symbols")
        self.assertEqual([h["symbol"] for h in a1["holdings"]], ["GV", "LC"])  # no OLD
        self.assertEqual([h["symbol"] for h in a1["holdings"] if h["checked"]], ["LC"])
        self.assertEqual(a1["left_out"], 1)
        self.assertEqual(groups["A2"]["mode"], "none")
        content = response.content.decode()
        self.assertIn(f'name="mode-{self.a1.id}" value="whole"', content)
        self.assertIn("Whole account (includes holdings bought later)", content)

    def test_chosen_symbol_no_longer_held_stays_listed_and_checked(self):
        PortfolioItem.objects.create(portfolio=self.pf, account_number="A1", symbol="OLD")
        groups = self._groups(self.client.get(reverse("edit_portfolio", args=[self.pf.id])))
        old = next(h for h in groups["A1"]["holdings"] if h["symbol"] == "OLD")
        self.assertFalse(old["held"])
        self.assertTrue(old["checked"])

    def test_whole_account_mode_shows_on_edit(self):
        PortfolioAccount.objects.create(portfolio=self.pf, account=self.a1)
        groups = self._groups(self.client.get(reverse("edit_portfolio", args=[self.pf.id])))
        self.assertEqual(groups["A1"]["mode"], "whole")

    def test_save_whole_account_replaces_its_symbol_rows(self):
        PortfolioItem.objects.create(portfolio=self.pf, account_number="A1", symbol="LC")
        response = self.client.post(reverse("edit_portfolio", args=[self.pf.id]), self._form(**{
            f"mode-{self.a1.id}": "whole",
            f"mode-{self.a2.id}": "symbols",
            "selected_items": ["A1|LC", "A2|GV"],
        }))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(list(self.pf.account_members.values_list("account_id", flat=True)),
                         [self.a1.id])
        self.assertEqual(list(self.pf.items.values_list("account_number", "symbol")),
                         [("A2", "GV")])

    def test_save_none_mode_drops_the_account(self):
        PortfolioAccount.objects.create(portfolio=self.pf, account=self.a1)
        self.client.post(reverse("edit_portfolio", args=[self.pf.id]), self._form(**{
            f"mode-{self.a1.id}": "none", "selected_items": ["A1|LC"],
        }))
        self.assertFalse(self.pf.account_members.exists())
        self.assertFalse(self.pf.items.exists())

    def test_post_without_modes_keeps_symbol_rows(self):
        self.client.post(reverse("edit_portfolio", args=[self.pf.id]),
                         self._form(selected_items=["A1|LC", "A1|GV"]))
        self.assertEqual(set(self.pf.items.values_list("symbol", flat=True)), {"LC", "GV"})
        self.assertFalse(self.pf.account_members.exists())

    def test_cannot_add_another_users_account(self):
        stranger = User.objects.create(username="s", email="s@example.com")
        import_fidelity_csv(fidelity_csv([("S1", "Theirs", "LC", "999.00")]),
                            stranger, "s.csv")
        theirs = Account.objects.get(user=stranger)
        self.client.post(reverse("edit_portfolio", args=[self.pf.id]), self._form(**{
            f"mode-{theirs.id}": "whole", "selected_items": ["S1|LC", "NOPE|X"],
        }))
        self.assertFalse(PortfolioAccount.objects.exists())
        self.assertFalse(self.pf.items.exists())

    def test_admin_acting_as_user_edits_with_the_owners_accounts(self):
        admin = User.objects.create(username="adm", email="adm@example.com", role=0)
        login(self.client, admin, admin=True, act_as=self.user)
        self.client.post(reverse("edit_portfolio", args=[self.pf.id]), self._form(**{
            f"mode-{self.a2.id}": "whole"}))
        self.assertEqual(list(self.pf.account_members.values_list("account_id", flat=True)),
                         [self.a2.id])

    def test_other_user_cannot_edit(self):
        stranger = User.objects.create(username="s", email="s@example.com")
        login(self.client, stranger)
        response = self.client.post(reverse("edit_portfolio", args=[self.pf.id]),
                                    self._form(**{f"mode-{self.a1.id}": "whole"}))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(PortfolioAccount.objects.exists())

    def test_create_with_whole_account(self):
        response = self.client.post(reverse("portfolio_create"), self._form(**{
            "name": "new", f"mode-{self.a1.id}": "whole"}))
        self.assertEqual(response.status_code, 302)
        new = Portfolio.objects.get(name="new")
        self.assertEqual(portfolio_membership(new).whole, {"A1"})

    def test_create_form_error_keeps_the_choices(self):
        response = self.client.post(reverse("portfolio_create"), self._form(**{
            "name": "", f"mode-{self.a1.id}": "whole",
            f"mode-{self.a2.id}": "symbols", "selected_items": ["A2|GV"]}))
        self.assertEqual(response.status_code, 200)
        groups = self._groups(response)
        self.assertEqual(groups["A1"]["mode"], "whole")
        self.assertEqual(groups["A2"]["mode"], "symbols")

    def test_positions_without_an_account_row_get_a_group_without_writing(self):
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="fidelity", filename="x.csv")
        AccountPosition.objects.create(upload=upload, account_number="A3", symbol="LC",
                                       description="", current_value="1")
        groups = self._groups(self.client.get(reverse("portfolio_create")))
        self.assertIsNone(groups["A3"]["account"])
        self.assertEqual([h["symbol"] for h in groups["A3"]["holdings"]], ["LC"])
        self.assertFalse(Account.objects.filter(account_number="A3").exists())

    def _stranger_with_a1(self):
        """Another user whose account shares the number A1."""
        stranger = User.objects.create(username="s2", email="s2@example.com")
        import_fidelity_csv(fidelity_csv([("A1", "Theirs", "LC", "999.00")]),
                            stranger, "s.csv")
        return Account.objects.get(user=stranger, account_number="A1")

    def test_posted_membership_ignores_another_users_account_uuid(self):
        theirs = self._stranger_with_a1()
        request = RequestFactory().post("/", {
            f"mode-{theirs.id}": "whole", f"mode-{self.a2.id}": "whole"})
        membership = _posted_membership(request, self.user, self.pf)
        self.assertEqual(membership.whole, {"A2"})

    def test_picks_kept_for_an_account_without_an_account_row(self):
        Account.objects.filter(pk=self.a2.pk).delete()
        self.client.post(reverse("edit_portfolio", args=[self.pf.id]), self._form(
            selected_items=["A2|GV"]))
        self.assertEqual(list(self.pf.items.values_list("account_number", "symbol")),
                         [("A2", "GV")])

    def test_picks_ignored_for_an_account_only_another_user_holds(self):
        stranger = User.objects.create(username="s3", email="s3@example.com")
        import_fidelity_csv(fidelity_csv([("Z9", "Theirs", "LC", "1.00")]),
                            stranger, "z.csv")
        self.client.post(reverse("edit_portfolio", args=[self.pf.id]), self._form(
            selected_items=["Z9|LC"]))
        self.assertFalse(self.pf.items.exists())

    def test_save_membership_takes_only_the_owners_account(self):
        theirs = self._stranger_with_a1()
        _save_membership(self.pf, Membership(whole={"A1"}))
        rows = list(PortfolioAccount.objects.all())
        self.assertEqual([r.account_id for r in rows], [self.a1.id])
        self.assertNotEqual(rows[0].account_id, theirs.id)

    def test_failed_edit_save_changes_nothing(self):
        PortfolioItem.objects.create(portfolio=self.pf, account_number="A1", symbol="LC")
        with mock.patch.object(PortfolioAccount.objects, "bulk_create",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.client.post(reverse("edit_portfolio", args=[self.pf.id]), self._form(**{
                    "name": "renamed", f"mode-{self.a2.id}": "whole"}))
        self.pf.refresh_from_db()
        self.assertEqual(self.pf.name, "pf")
        self.assertEqual(list(self.pf.items.values_list("account_number", "symbol")),
                         [("A1", "LC")])

    def test_failed_create_leaves_no_portfolio(self):
        with mock.patch.object(PortfolioAccount.objects, "bulk_create",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.client.post(reverse("portfolio_create"), self._form(**{
                    "name": "new", f"mode-{self.a1.id}": "whole"}))
        self.assertFalse(Portfolio.objects.filter(name="new").exists())

    def test_picker_binds_no_inline_handlers(self):
        content = self.client.get(reverse("edit_portfolio", args=[self.pf.id])).content.decode()
        start = content.index('id="membership-picker"')
        self.assertNotRegex(content[start:], r'\son[a-z]+="')


class BeneficiaryEditTests(TestCase):
    """The account's beneficiary is editable by its owner (#113)."""

    def setUp(self):
        self.user = User.objects.create(username="b", email="b@example.com")
        ingest_nysaves_rows([{"Account Number": "N1", "Account Name": "Kid One",
                              "Portfolio Name": "Moderate Growth Portfolio",
                              "Units": "1", "Unit Price": "10.00"}], self.user, "n.csv")
        self.account = Account.objects.get(user=self.user)
        self.url = reverse("edit_account_beneficiary", args=[self.account.id])

    def test_owner_sets_and_clears_the_beneficiary(self):
        login(self.client, self.user)
        self.assertContains(self.client.get(reverse("accounts")), 'value="Kid One"')
        self.client.post(self.url, {"beneficiary": "  Kid   Two "})
        self.account.refresh_from_db()
        self.assertEqual(self.account.beneficiary, "Kid Two")
        self.client.post(self.url, {"beneficiary": ""})
        self.account.refresh_from_db()
        self.assertEqual(self.account.beneficiary, "")

    def test_edit_survives_the_next_import(self):
        login(self.client, self.user)
        self.client.post(self.url, {"beneficiary": "Kid Two"})
        sync_accounts(self.user)
        self.account.refresh_from_db()
        self.assertEqual(self.account.beneficiary, "Kid Two")

    def test_other_user_cannot_edit(self):
        stranger = User.objects.create(username="s", email="s@example.com")
        login(self.client, stranger)
        self.client.post(self.url, {"beneficiary": "Mallory"})
        self.account.refresh_from_db()
        self.assertEqual(self.account.beneficiary, "Kid One")

    def test_admin_acting_as_owner_can_edit(self):
        admin = User.objects.create(username="adm", email="adm@example.com", role=0)
        login(self.client, admin, admin=True, act_as=self.user)
        self.client.post(self.url, {"beneficiary": "Kid Three"})
        self.account.refresh_from_db()
        self.assertEqual(self.account.beneficiary, "Kid Three")

    def test_get_is_not_allowed_and_long_names_are_refused(self):
        login(self.client, self.user)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        response = self.client.post(self.url, {"beneficiary": "x" * 201}, follow=True)
        self.assertContains(response, "at most 200 characters")
        self.account.refresh_from_db()
        self.assertEqual(self.account.beneficiary, "Kid One")


class MembershipMigrationTests(TransactionTestCase):
    """0038 adds whole-account membership and leaves symbol rows alone."""

    migrate_from = [("glidepath_app", "0037_backfill_upload_as_of_and_accounts")]
    migrate_to = [("glidepath_app", "0038_portfolioaccount")]

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_existing_items_stay_symbol_level(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old_apps = executor.loader.project_state(self.migrate_from).apps
        OldUser = old_apps.get_model("glidepath_app", "User")
        OldPortfolio = old_apps.get_model("glidepath_app", "Portfolio")
        OldItem = old_apps.get_model("glidepath_app", "PortfolioItem")
        user = OldUser.objects.create(username="mig", email="mig@example.com")
        pf = OldPortfolio.objects.create(user=user, name="pf")
        OldItem.objects.create(portfolio=pf, account_number="A1", symbol="LC")

        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_to)
        new_apps = executor.loader.project_state(self.migrate_to).apps
        self.assertEqual(
            list(new_apps.get_model("glidepath_app", "PortfolioItem").objects
                 .values_list("account_number", "symbol")), [("A1", "LC")])
        self.assertEqual(new_apps.get_model("glidepath_app", "PortfolioAccount")
                         .objects.count(), 0)
