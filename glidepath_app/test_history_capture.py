"""Capture Dec 31 values from the History page (#132).

The preview shows, per account (masked), what ``capture_year_end_values``
would record; the confirm records exactly that or refuses. Both go through
``year_end_capture``. Fixtures are synthetic; the clock is pinned with
``django.utils.timezone.now``.
"""
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal
from io import StringIO
from unittest import mock
from zoneinfo import ZoneInfo

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase
from django.urls import reverse

from . import year_end_capture as capture
from .account_services import import_fidelity_csv
from .models import HistoricalValue, User
from .test_portfolio_membership import fidelity_csv

ET = ZoneInfo("America/New_York")
JAN_10 = datetime(2026, 1, 10, 12, 0, tzinfo=ET)
JAN_22 = datetime(2026, 1, 22, 12, 0, tzinfo=ET)
FEB_10 = datetime(2026, 2, 10, 12, 0, tzinfo=ET)
CAPTURE = "glidepath_app.management.commands.capture_year_end_values"


def utc(moment):
    """``timezone.now()`` returns UTC, so the pinned clock does too."""
    return moment.astimezone(dt_timezone.utc)


class CaptureFixture(TestCase):
    """X12345678 (LC 600 + GV 400) and X22223333 share a Dec 30, 2025
    export; a Jan 5, 2026 export of the same institution lists only the
    first, so X22223333 is left out. X33334444 has only a Nov 20 export
    (waiting), X44445555 only a 2024 one (no upload in the window)."""

    def setUp(self):
        self.user = User.objects.create(username="cap132", email="cap132@example.com")
        self.other = User.objects.create(username="other132", email="o132@example.com")
        self.clock = mock.patch("django.utils.timezone.now", return_value=utc(JAN_10))
        self.clock.start()
        self.addCleanup(lambda: self.clock.stop())  # the clock `at` set last
        self.export([("X12345678", "Brokerage", "LC", "600.00"),
                     ("X12345678", "Brokerage", "GV", "400.00"),
                     ("X22223333", "Old IRA", "LC", "250.00")], "Dec-30-2025")
        self.export([("X12345678", "Brokerage", "LC", "650.00"),
                     ("X12345678", "Brokerage", "GV", "410.00")], "Jan-05-2026")
        self.export([("X33334444", "Far", "GV", "300.00")], "Nov-20-2025")
        self.export([("X44445555", "Closed", "GV", "70.00")], "Nov-01-2024")
        self.export([("X99990000", "Theirs", "LC", "5.00")], "Dec-31-2025", user=self.other)
        self.client.force_login(self.user)

    def at(self, moment):
        self.clock.stop()
        self.clock = mock.patch("django.utils.timezone.now", return_value=utc(moment))
        self.clock.start()
        self.client.force_login(self.user)  # sessions expire across the jump

    def export(self, rows, day, user=None):
        return import_fidelity_csv(fidelity_csv(rows, day=day), user or self.user, f"{day}.csv")

    def preview(self, year=None, client=None):
        url = reverse("history_capture") + (f"?year={year}" if year else "")
        return (client or self.client).get(url)

    def confirm(self, response, record_anyway=(), client=None, **overrides):
        data = {"year": response.context["year"],
                "fingerprint": response.context["fingerprint"],
                "record_anyway": list(record_anyway)}
        data.update(overrides)
        return (client or self.client).post(reverse("history_capture_confirm"), data)

    def row(self, response, ending):
        return next(r for r in response.context["rows"] if r["masked"].endswith(ending))

    def values(self, user=None, year=2025):
        return {(v.account_number, v.symbol): v.value for v in HistoricalValue.objects.filter(
            user=user or self.user, year=year)}


class PreviewTests(CaptureFixture):
    def test_preview_lists_each_account_masked_and_writes_nothing(self):
        response = self.preview()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["year"], 2025)
        body = response.content.decode()
        for number in ("X12345678", "X22223333", "X33334444", "X44445555"):
            self.assertNotIn(number, body)
            self.assertIn("…" + number[-4:], body)
        self.assertNotIn("0000", body)  # another user's account
        self.assertEqual(HistoricalValue.objects.count(), 0)

        record = self.row(response, "5678")
        self.assertEqual(record["status"], capture.RECORD)
        self.assertEqual(record["value"], Decimal("1000.00"))
        self.assertEqual(record["upload_day"].isoformat(), "2025-12-30")
        self.assertLess(record["gap"], 2)
        self.assertEqual(record["holdings"], [("GV", Decimal("400.00")), ("LC", Decimal("600.00"))])
        self.assertContains(response, "Dec 30, 2025")
        self.assertContains(response, "$1,000.00")

        left = self.row(response, "3333")
        self.assertEqual(left["status"], capture.LEFT_OUT)
        self.assertIn("Not in the newest Fidelity export of Jan 5, 2026", left["reason"])
        waiting = self.row(response, "4444")
        self.assertEqual(waiting["status"], capture.WAITING)
        self.assertEqual(waiting["value"], Decimal("300.00"))
        self.assertIn("days from Dec 31", waiting["reason"])
        self.assertEqual(self.row(response, "5555")["status"], capture.NO_UPLOAD)
        self.assertContains(response, 'name="record_anyway"', count=2)

    def test_unusable_and_passed_over_uploads_are_explained(self):
        self.export([("X55556666", "Zero", "LC", "0.00")], "Dec-31-2025")
        response = self.preview()
        row = self.row(response, "6666")
        self.assertEqual(row["status"], capture.UNUSABLE)
        self.assertEqual(row["passed_over"][0]["unparseable"], 0)
        self.assertContains(response, "total of zero or less")

    def test_page_has_no_inline_handlers_and_escapes_names(self):
        self.export([("X77778888", "<script>x</script>", "LC", "5.00")], "Dec-31-2025")
        response = self.preview()
        self.assertNotRegex(response.content.decode(), r"\son[a-z]+=")
        self.assertNotContains(response, "<script>x</script>")
        self.assertContains(response, "&lt;script&gt;x&lt;/script&gt;")

    def test_years_offered_are_last_year_and_earlier_years_with_uploads(self):
        response = self.preview()
        self.assertEqual(response.context["years"], [2025, 2024])
        self.assertEqual(self.preview(2024).context["year"], 2024)
        for bad in ("2026", "2019", "abc"):
            response = self.preview(bad)
            self.assertEqual(response.context["year"], 2025)
            self.assertContains(response, "Pick one of the years listed.")

    def test_history_page_links_to_the_preview(self):
        response = self.client.get(reverse("history"))
        self.assertContains(response, 'id="year-end-capture"')
        self.assertContains(response, f'action="{reverse("history_capture")}"')
        self.assertContains(response, '<option value="2024">')


class ConfirmTests(CaptureFixture):
    def test_confirm_records_the_previewed_values_and_holdings(self):
        response = self.confirm(self.preview())
        self.assertRedirects(response, reverse("history"), fetch_redirect_response=False)
        self.assertEqual(self.values(), {
            ("X12345678", ""): Decimal("1000.00"),
            ("X12345678", "LC"): Decimal("600.00"),
            ("X12345678", "GV"): Decimal("400.00"),
        })
        page = self.client.get(reverse("history"))
        self.assertContains(page, "Recorded 1 account value(s) for 2025 with 2 holding value(s).")
        self.assertEqual(self.values(self.other), {})

    def test_record_anyway_records_waiting_and_left_out_accounts(self):
        response = self.preview()
        keys = [self.row(response, e)["key"] for e in ("3333", "4444")]
        self.confirm(response, record_anyway=keys)
        values = self.values()
        self.assertEqual(values[("X22223333", "")], Decimal("250.00"))
        self.assertEqual(values[("X33334444", "")], Decimal("300.00"))
        self.assertEqual(values[("X33334444", "GV")], Decimal("300.00"))
        page = self.client.get(reverse("history"))
        self.assertContains(page, "1 of them came from an upload more than 7 days from Dec 31")

    def test_record_anyway_one_account_only(self):
        response = self.preview()
        self.confirm(response, record_anyway=[self.row(response, "4444")["key"]])
        self.assertIn(("X33334444", ""), self.values())
        self.assertNotIn(("X22223333", ""), self.values())

    def test_refuses_when_a_new_upload_arrives_after_the_preview(self):
        response = self.preview()
        self.export([("X12345678", "Brokerage", "LC", "700.00"),
                     ("X12345678", "Brokerage", "GV", "300.00"),
                     ("X22223333", "Old IRA", "LC", "250.00")], "Dec-31-2025")
        refused = self.confirm(response)
        self.assertEqual(refused.status_code, 409)
        self.assertContains(refused, "The data changed since you opened the preview", status_code=409)
        self.assertEqual(self.values(), {})
        # The fresh preview shows the new upload; confirming it records that.
        self.assertEqual(self.row(refused, "5678")["upload_day"].isoformat(), "2025-12-31")
        self.confirm(refused)
        self.assertEqual(self.values()[("X12345678", "LC")], Decimal("700.00"))

    def test_refuses_when_a_value_was_entered_after_the_preview(self):
        response = self.preview()
        HistoricalValue.objects.create(user=self.user, year=2025, account_number="X12345678",
                                       value=Decimal("999.00"))
        self.assertEqual(self.confirm(response).status_code, 409)
        self.assertEqual(self.values(), {("X12345678", ""): Decimal("999.00")})

    def test_refuses_when_entries_appear_between_the_check_and_the_write(self):
        response = self.preview()
        with mock.patch.object(capture, "still_unwritten", return_value=False):
            self.assertEqual(self.confirm(response).status_code, 409)
        self.assertEqual(self.values(), {})

    def test_refuses_a_tampered_fingerprint_or_record_anyway_key(self):
        response = self.preview()
        self.assertEqual(self.confirm(response, fingerprint="0" * 64).status_code, 409)
        record_key = self.row(response, "5678")["key"]
        self.assertEqual(self.confirm(response, record_anyway=["nope"]).status_code, 409)
        self.assertEqual(self.confirm(response, record_anyway=[record_key]).status_code, 409)
        self.assertEqual(self.values(), {})

    def test_refuses_when_the_day_moves_past_the_waiting_window(self):
        response = self.preview()
        self.at(JAN_22)
        self.assertEqual(self.confirm(response).status_code, 409)
        self.assertEqual(self.values(), {})

    def test_never_overwrites_and_tops_up_missing_holdings(self):
        HistoricalValue.objects.create(user=self.user, year=2025, account_number="X12345678",
                                       value=Decimal("1000.00"))
        HistoricalValue.objects.create(user=self.user, year=2025, account_number="X12345678",
                                       symbol="LC", value=Decimal("600.00"))
        response = self.preview()
        row = self.row(response, "5678")
        self.assertEqual(row["status"], capture.TOP_UP)
        self.assertEqual(row["holdings"], [("GV", Decimal("400.00"))])
        self.assertEqual(row["recorded"], Decimal("1000.00"))
        self.confirm(response)
        self.assertEqual(self.values(), {
            ("X12345678", ""): Decimal("1000.00"),
            ("X12345678", "LC"): Decimal("600.00"),
            ("X12345678", "GV"): Decimal("400.00"),
        })
        # A second confirm finds nothing to write.
        again = self.preview()
        self.assertEqual(self.row(again, "5678")["status"], capture.EXISTING)
        before = self.values()
        self.confirm(again)
        self.assertEqual(self.values(), before)

    def test_existing_value_that_differs_is_kept(self):
        HistoricalValue.objects.create(user=self.user, year=2025, account_number="X12345678",
                                       value=Decimal("5.00"))
        HistoricalValue.objects.create(user=self.user, year=2025, account_number="X12345678",
                                       symbol="LC", value=Decimal("5.00"))
        response = self.preview()
        row = self.row(response, "5678")
        self.assertEqual(row["status"], capture.EXISTING)
        self.assertIn("totals differently", row["reason"])
        self.confirm(response)
        self.assertEqual(self.values()[("X12345678", "")], Decimal("5.00"))
        self.assertNotIn(("X12345678", "GV"), self.values())

    def test_after_january_20_far_values_are_recorded_with_a_warning(self):
        self.at(JAN_22)
        response = self.preview()
        row = self.row(response, "4444")
        self.assertEqual(row["status"], capture.RECORD)
        self.assertTrue(row["far"])
        self.assertIn("may differ from the real year-end value", row["reason"])
        # Left-out accounts still need a tick.
        self.assertEqual(self.row(response, "3333")["status"], capture.LEFT_OUT)
        self.confirm(response)
        self.assertIn(("X33334444", ""), self.values())
        self.assertNotIn(("X22223333", ""), self.values())

    def test_an_earlier_year_takes_the_best_available(self):
        self.export([("X12345678", "Brokerage", "LC", "500.00")], "Nov-15-2024")
        response = self.preview(2024)
        self.assertFalse(response.context["opt_ins"])
        self.assertEqual(self.row(response, "5678")["status"], capture.RECORD)
        self.assertEqual(self.row(response, "5555")["status"], capture.RECORD)
        self.confirm(response)
        self.assertEqual(self.values(year=2024)[("X12345678", "")], Decimal("500.00"))
        self.assertEqual(self.values(), {})

    def test_unknown_year_is_refused(self):
        response = self.preview()
        for year in ("2026", "1999", "x"):
            self.assertEqual(self.confirm(response, year=year).status_code, 400)
        self.assertEqual(HistoricalValue.objects.count(), 0)

    def test_confirm_is_post_only_with_csrf(self):
        self.assertEqual(self.client.get(reverse("history_capture_confirm")).status_code, 405)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        response = self.preview(client=csrf_client)
        self.assertEqual(self.confirm(response, client=csrf_client).status_code, 403)
        self.assertEqual(HistoricalValue.objects.count(), 0)

    def test_log_carries_ids_only(self):
        response = self.preview()
        with self.assertLogs("glidepath_app.views", level="INFO") as logs:
            self.confirm(response)
        text = "\n".join(logs.output)
        self.assertIn(str(self.user.pk), text)
        for secret in ("X12345678", "5678", "cap132", "Brokerage"):
            self.assertNotIn(secret, text)


class ScopingTests(CaptureFixture):
    def test_a_user_captures_only_their_own_accounts(self):
        # A non-admin's selected_user_id is ignored (ADR-0007).
        session = self.client.session
        session["selected_user_id"] = str(self.other.id)
        session.save()
        response = self.preview()
        self.assertNotContains(response, "…0000")
        self.confirm(response)
        self.assertIn(("X12345678", ""), self.values())
        self.assertEqual(self.values(self.other), {})

    def test_admin_acting_as_a_user_captures_for_that_user(self):
        admin = User.objects.create(username="adm132", email="a132@example.com",
                                    role=User.ROLE_ADMIN)
        client = Client()
        client.force_login(admin)
        session = client.session
        session["selected_user_id"] = str(self.other.id)
        session.save()
        response = self.preview(client=client)
        self.assertContains(response, "…0000")
        self.assertNotContains(response, "…5678")
        self.confirm(response, client=client)
        self.assertEqual(self.values(self.other), {
            ("X99990000", ""): Decimal("5.00"), ("X99990000", "LC"): Decimal("5.00")})
        self.assertEqual(self.values(), {})
        self.assertEqual(self.values(admin), {})

    def test_another_users_fingerprint_is_refused(self):
        other_client = Client()
        other_client.force_login(self.other)
        theirs = self.preview(client=other_client)
        refused = self.client.post(reverse("history_capture_confirm"), {
            "year": 2025, "fingerprint": theirs.context["fingerprint"]})
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(HistoricalValue.objects.count(), 0)


class SameCodePathTests(CaptureFixture):
    def test_command_and_page_record_the_same_entries(self):
        self.confirm(self.preview())
        from_page = self.values()
        HistoricalValue.objects.all().delete()
        with mock.patch(CAPTURE + "._today", return_value=JAN_10.date()):
            call_command("capture_year_end_values", "--username", "cap132", stdout=StringIO())
        self.assertEqual(self.values(), from_page)


class BannerTests(CaptureFixture):
    def test_history_banner_in_january_links_to_the_capture(self):
        response = self.client.get(reverse("history"))
        self.assertContains(response, 'id="history-year-end-prompt"')
        self.assertContains(response, "Year-end values for 2025 are missing.")
        self.assertContains(response, f'{reverse("history_capture")}?year=2025')

    def test_no_history_banner_outside_january_or_once_recorded(self):
        self.at(FEB_10)
        self.assertNotContains(self.client.get(reverse("history")), 'id="history-year-end-prompt"')
        self.at(JAN_10)
        for number in ("X12345678", "X22223333", "X33334444", "X44445555"):
            HistoricalValue.objects.create(user=self.user, year=2025, account_number=number,
                                           value=Decimal("1"))
        self.assertNotContains(self.client.get(reverse("history")), 'id="history-year-end-prompt"')

    def test_holding_entries_alone_do_not_hide_the_banner(self):
        for number in ("X22223333", "X33334444", "X44445555"):
            HistoricalValue.objects.create(user=self.user, year=2025, account_number=number,
                                           value=Decimal("1"))
        HistoricalValue.objects.create(user=self.user, year=2025, account_number="X12345678",
                                       symbol="LC", value=Decimal("1"))
        self.assertContains(self.client.get(reverse("history")), 'id="history-year-end-prompt"')

    def test_home_banner_links_to_the_capture(self):
        response = self.client.get(reverse("home"))
        self.assertContains(response, 'id="year-end-prompt"')
        self.assertContains(response, f'{reverse("history_capture")}?year=2025')


class ScheduleBoundaryTests(CaptureFixture):
    """The page's waits follow the scheduler's Eastern-time days."""

    def test_before_january_8_every_write_waits_for_a_tick(self):
        # 11:30 PM Eastern on Jan 7 is already Jan 8 in UTC.
        self.at(datetime(2026, 1, 7, 23, 30, tzinfo=ET))
        response = self.preview()
        row = self.row(response, "5678")
        self.assertEqual(row["status"], capture.EARLY)
        self.assertTrue(row["opt_in"])
        self.assertEqual(row["value"], Decimal("1000.00"))
        self.assertIn("scheduled capture starts January 8", row["reason"])
        self.assertContains(response, 'id="capture-early"')
        self.confirm(response)
        self.assertEqual(self.values(), {})
        # Ticked, it records exactly what was shown.
        response = self.preview()
        self.confirm(response, record_anyway=[self.row(response, "5678")["key"]])
        self.assertEqual(self.values(), {
            ("X12345678", ""): Decimal("1000.00"),
            ("X12345678", "LC"): Decimal("600.00"),
            ("X12345678", "GV"): Decimal("400.00"),
        })

    def test_early_top_up_adds_only_holdings_when_ticked(self):
        HistoricalValue.objects.create(user=self.user, year=2025, account_number="X12345678",
                                       value=Decimal("1000.00"))
        self.at(datetime(2026, 1, 3, 9, 0, tzinfo=ET))
        response = self.preview()
        row = self.row(response, "5678")
        self.assertEqual(row["status"], capture.EARLY)
        self.assertIsNone(row["value"])
        self.confirm(response, record_anyway=[row["key"]])
        self.assertEqual(self.values()[("X12345678", "")], Decimal("1000.00"))
        self.assertEqual(self.values()[("X12345678", "GV")], Decimal("400.00"))

    def test_from_january_8_eastern_close_values_are_recorded(self):
        self.at(datetime(2026, 1, 8, 0, 30, tzinfo=ET))
        response = self.preview()
        self.assertEqual(self.row(response, "5678")["status"], capture.RECORD)
        self.assertNotContains(response, 'id="capture-early"')

    def test_the_command_is_unchanged_before_january_8(self):
        with mock.patch(CAPTURE + "._today", return_value=datetime(2026, 1, 7).date()):
            call_command("capture_year_end_values", "--username", "cap132", stdout=StringIO())
        self.assertIn(("X12345678", ""), self.values())

    def test_far_values_wait_through_january_20_eastern(self):
        # 8 PM Eastern on Jan 20 is already Jan 21 in UTC.
        for moment in (datetime(2026, 1, 20, 20, 0, tzinfo=ET),
                       datetime(2026, 1, 20, 23, 59, tzinfo=ET)):
            self.at(moment)
            self.assertEqual(self.row(self.preview(), "4444")["status"], capture.WAITING)
        self.at(datetime(2026, 1, 21, 0, 1, tzinfo=ET))
        self.assertEqual(self.row(self.preview(), "4444")["status"], capture.RECORD)


class RaceTests(CaptureFixture):
    def test_replaying_a_confirm_after_it_succeeded_changes_nothing(self):
        response = self.preview()
        self.confirm(response)
        before = self.values()
        replay = self.confirm(response)
        self.assertEqual(replay.status_code, 409)
        self.assertEqual(self.values(), before)

    def test_command_survives_an_entry_recorded_while_it_runs(self):
        real = capture.plan_account

        def plan_then_page_records(user, year, number, **kwargs):
            plan = real(user, year, number, **kwargs)
            if number == "X12345678":  # the History page records it meanwhile
                HistoricalValue.objects.create(user=user, year=year, account_number=number,
                                               value=Decimal("7.00"))
            return plan

        out = StringIO()
        with mock.patch.object(capture, "plan_account", plan_then_page_records), \
                mock.patch(CAPTURE + "._today", return_value=JAN_22.date()):
            # X33334444 is 41 days from the year end, so the run exits non-zero.
            with self.assertRaises(CommandError):
                call_command("capture_year_end_values", "--username", "cap132", stdout=out)
        text = out.getvalue()
        self.assertIn("****5678: recorded elsewhere while this run was working on it", text)
        self.assertIn("1 already existed", text)
        self.assertEqual(self.values()[("X12345678", "")], Decimal("7.00"))
        self.assertNotIn(("X12345678", "LC"), self.values())
        self.assertIn(("X33334444", ""), self.values())  # the run went on
