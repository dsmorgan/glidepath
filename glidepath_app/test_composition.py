"""Virtual-fund compositions that do not sum to 100% (#119)."""

from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from .account_services import explode_virtual_fund, get_portfolio_analysis
from .forms import VirtualFundCompositionFormSet
from .models import (
    AccountPosition, AccountUpload, AssetCategory, FundProvider, Portfolio,
    PortfolioItem, User, VirtualFund, VirtualFundComposition,
)
from .services import import_glidepath_rules

RULES = (
    "gt-retire-age,lt-retire-age,Stocks,Bonds,Stocks:Large Cap,Bonds:Govt\n"
    "-100,100,60,40,60,40\n"
)


class CompositionNormalizeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="cn", email="cn@example.com")
        self.provider = FundProvider.objects.create(name="P", slug="p")
        self.ruleset = import_glidepath_rules(
            SimpleUploadedFile("r.csv", RULES.encode(), content_type="text/csv"))

    def _fund(self, slug, parts):
        vf = VirtualFund.objects.create(provider=self.provider, name=slug, slug=slug)
        for i, (cat, pct) in enumerate(parts, start=1):
            VirtualFundComposition.objects.create(
                virtual_fund=vf, asset_category=AssetCategory.objects.get(name=cat),
                percentage=Decimal(pct), preference=i)
        return vf

    def _portfolio(self, vf, value="1000.00"):
        rs = self.ruleset
        upload = AccountUpload.objects.create(user=self.user, file_datetime="x",
                                              upload_type="nysaves", filename="n.csv", entry_count=1)
        AccountPosition.objects.create(upload=upload, account_number="N1", symbol=vf.slug,
                                       description="", quantity="10", current_value=value,
                                       virtual_fund=vf)
        pf = Portfolio.objects.create(user=self.user, name="cn", account_type="retirement",
                                      ruleset=rs, year_born=1990, retirement_age=65)
        PortfolioItem.objects.create(portfolio=pf, account_number="N1", symbol=vf.slug)
        return pf

    def test_explode_sums_to_holding_when_composition_is_98(self):
        vf = self._fund("short", [("Large Cap", "58"), ("Govt", "40")])
        parts = explode_virtual_fund(vf, Decimal("1000"), Decimal("10"))
        self.assertEqual(sum(p[2] for p in parts), Decimal("1000"))
        self.assertEqual(sum(p[3] for p in parts), Decimal("10"))

    def test_analysis_categories_sum_to_total_and_warn(self):
        vf = self._fund("short", [("Large Cap", "58"), ("Govt", "40")])
        a = get_portfolio_analysis(self._portfolio(vf))
        self.assertEqual(a["total_value"], 1000.0)
        self.assertAlmostEqual(sum(a["category_breakdown"].values()), 1000.0, places=2)
        self.assertEqual(len(a["warnings"]), 1)
        self.assertIn("98", a["warnings"][0])

    def test_valid_composition_has_no_warning(self):
        vf = self._fund("ok", [("Large Cap", "60"), ("Govt", "40")])
        a = get_portfolio_analysis(self._portfolio(vf))
        self.assertEqual(a["warnings"], [])

    def test_formset_rejects_98(self):
        vf = VirtualFund.objects.create(provider=self.provider, name="T", slug="t")
        cats = list(AssetCategory.objects.filter(name__in=["Large Cap", "Govt"]))
        data = {
            "composition-TOTAL_FORMS": "2", "composition-INITIAL_FORMS": "0",
            "composition-MIN_NUM_FORMS": "0", "composition-MAX_NUM_FORMS": "1000",
            "composition-0-asset_category": str(cats[0].pk), "composition-0-percentage": "58", "composition-0-id": "",
            "composition-1-asset_category": str(cats[1].pk), "composition-1-percentage": "40", "composition-1-id": "",
        }
        fs = VirtualFundCompositionFormSet(data, instance=vf)
        self.assertFalse(fs.is_valid())

    def test_all_zero_composition_falls_to_unknown_with_warning(self):
        vf = self._fund("zero", [("Large Cap", "0"), ("Govt", "0")])
        a = get_portfolio_analysis(self._portfolio(vf))
        self.assertEqual(a["total_value"], 1000.0)
        self.assertEqual(a["category_breakdown"], {"Unknown": 1000.0})
        self.assertEqual(len(a["warnings"]), 1)
        self.assertIn("0%", a["warnings"][0])

    def test_empty_portfolio_has_warnings_key(self):
        pf = Portfolio.objects.create(user=self.user, name="e", account_type="retirement")
        self.assertEqual(get_portfolio_analysis(pf)["warnings"], [])

    def test_education_dashboard_shows_warning(self):
        vf = self._fund("short", [("Large Cap", "58"), ("Govt", "40")])
        pf = self._portfolio(vf)
        pf.account_type = "education"
        pf.enrollment_age = 18
        pf.save()
        session = self.client.session
        session["user_id"] = str(self.user.id)
        session.save()
        resp = self.client.get(reverse("education_dashboard", args=[pf.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "sum to 98")
