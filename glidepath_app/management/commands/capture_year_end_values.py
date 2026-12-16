"""Snapshot each account's year-end value into HistoricalValue.

Uploads are position exports valued on their file date (``as_of``: the date
the export was generated, or the upload time when the file has none), not
statements. So for each account the command uses the upload whose as-of date
is closest to midnight on January 1: the newest one on or before December 31, or the
earliest January one if it is closer (or the only one). An upload whose total
for the account is blank, zero, negative, or unparseable is passed over for
the next-closest one; an account with no usable upload is reported as "no
usable value".

run_scheduler runs it daily January 8-21. Until the last day (January 20 and
before), an account whose best upload is more than 7 days from the year end is
skipped with a note that it is waiting for a closer upload. A final run
records the best available upload whatever its distance: on January 21 or
later, or whenever you pass --final or --year. Any value recorded more than
7 days from the year end makes the command exit non-zero, so the scheduler's
push reports it, and you can correct the value on the History page.

Next to each account entry the command records one holding entry per symbol
in the same upload (account number and symbol, ADR-0015), so a portfolio that
holds part of an account gets that part's year-end value. Blank symbols,
pending activity and symbols totaling zero or less get no holding entry; when
the holding entries don't add up to the account entry, the output says by how
much. The account entry and its holding entries are written in one
transaction. An account that already has its account
entry gets its missing holding entries only, and only from an upload within 7
days of the year end that a newer export didn't leave out; once it has holding
entries, only from an upload whose total matches the account entry
(``--year <year> --holdings-only`` backfills them for a past year while the
uploads are still there, and records nothing else).

Existing entries are never overwritten — manual backfills win, and so does the
first capture. An entry that appears while the run is working on an account
(the History page's capture, a manual entry) leaves that account as it is,
with a line saying so, and the run goes on.

An upload whose total for the account is zero or less is passed over with a
line naming the account (masked) and the upload id, and counted in the summary.

Only uploads whose as-of date falls in the target year (through January of
the next year) qualify: an account whose newest upload is older than that — e.g. closed or
transferred — is skipped with a notice instead of being snapshotted at a
stale value that would then stick forever.

The rules live in ``glidepath_app.year_end_capture``, which the History
page's capture action (#132) shares; this command prints each account's plan
and records it.
"""
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from django.db import IntegrityError, transaction

from glidepath_app import year_end_capture as capture
from glidepath_app.account_services import missing_note
from glidepath_app.models import User
# Re-exported: the scheduler and tests read these from this module.
from glidepath_app.year_end_capture import (  # noqa: F401
    MAX_GAP_DAYS, WINDOW_FIRST_DAY, WINDOW_LAST_DAY, by_closeness, gap_days,
    year_window as _year_window,
)


def _mask(account_number: str) -> str:
    """The account number with all but its last 4 characters hidden, for
    output that ends up in logs. A number of 4 characters or fewer is hidden
    entirely."""
    text = str(account_number)
    return "****" + (text[-4:] if len(text) > 4 else "")


def _today() -> date:
    return timezone.localdate()


class Command(BaseCommand):
    help = (
        "Capture each account's value as the year-end HistoricalValue, from "
        "the usable upload closest to midnight on January 1 (within the target "
        "year or January of the next year). Before January 21, waits for an "
        "upload within 7 days unless --final or --year is given. Exits "
        "non-zero if it recorded a value more than 7 days from the year end. "
        "Skips accounts that already have an entry for the year, and accounts "
        "a newer export of the same institution left out unless --final."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--year", type=int, default=None,
            help="Year to record (default: last calendar year).",
        )
        parser.add_argument(
            "--username", default=None,
            help="Only capture for this user (default: all enabled users).",
        )
        parser.add_argument(
            "--final", action="store_true",
            help="Record the best available upload even if it is more than "
                 f"{MAX_GAP_DAYS} days from the year end (implied by --year, "
                 f"and on January {WINDOW_LAST_DAY} or later), and record "
                 "accounts a newer export of the same institution left out.",
        )
        parser.add_argument(
            "--holdings-only", action="store_true",
            help="Only add holding values to accounts that already have the "
                 "year's account value (a one-time backfill for years captured "
                 "before holding values existed); record nothing else.",
        )

    def print_passed_over(self, user, plan):
        """One line per upload passed over for its total: a warning for
        unparseable values, a note (counted in the summary) for a total of
        zero or less."""
        for skipped in plan.passed_over:
            if skipped.unparseable:
                self.stdout.write(self.style.WARNING(
                    f"  user {user.id} {_mask(plan.account_number)}: "
                    f"{skipped.unparseable} position(s) in upload "
                    f"{skipped.upload.id} have unparseable values — not using "
                    f"that upload rather than recording an understated total."
                ))
            else:
                self.nonpositive += 1
                self.stdout.write(
                    f"  user {user.id} {_mask(plan.account_number)}: upload "
                    f"{skipped.upload.id} totals zero or less for the account — "
                    f"not using that upload."
                )

    def print_holdings(self, user, year, plan, added):
        """Existing holding values that differ from the upload (kept), and
        by how much the upload's holdings fall short of (or exceed) the
        account total when any were added."""
        if plan.differing:
            self.stdout.write(
                f"  user {user.id} {year} {_mask(plan.account_number)}: "
                f"{plan.differing} existing holding value(s) differ from upload "
                f"{plan.upload.id}; kept them."
            )
        if added and plan.difference:
            self.stdout.write(
                f"  user {user.id} {year} {_mask(plan.account_number)}: holding values "
                f"differ from the account value by {plan.difference} (pending "
                f"activity, blank symbols, or holdings of zero or less)."
            )

    def write(self, user, year, plan):
        """Record the plan in one transaction; the number of holding entries
        created, or None when an entry it would create appeared after the
        plan (the History page's capture or a manual entry): nothing is
        written for the account, it counts as already existing, and the run
        goes on."""
        try:
            with transaction.atomic():
                return capture.write(user, year, plan)
        except IntegrityError:
            self.stdout.write(
                f"  user {user.id} {year} {_mask(plan.account_number)}: recorded "
                f"elsewhere while this run was working on it — left as it is."
            )
            return None

    def handle(self, *args, **options):
        today = _today()
        explicit_year = options["year"] is not None
        year = options["year"] or (today.year - 1)
        final = (options["final"] or explicit_year
                 or not capture.waiting_rule_applies(year, today))
        users = User.objects.filter(disabled=False)
        if options["username"]:
            users = users.filter(username=options["username"])

        created = skipped = stale = unusable = waiting = missing = 0
        holdings_created = holdings_only = 0
        self.nonpositive = 0
        far = []
        for user in users:
            for account_number in capture.account_numbers(user):
                plan = capture.plan_account(
                    user, year, account_number, take_far=final,
                    take_left_out=options["final"],
                    holdings_only=options["holdings_only"])
                if plan is None:
                    continue
                masked = _mask(account_number)
                if plan.status in (capture.EXISTING, capture.TOP_UP):
                    # The account entry exists (a manual backfill, or a
                    # capture from before holding entries): add the missing
                    # holding entries only from a close upload no newer
                    # export left out, and stay quiet otherwise.
                    if plan.totals_differ:
                        self.stdout.write(
                            f"  user {user.id} {year} {masked}: upload "
                            f"{plan.upload.id} totals differ from the recorded account value; "
                            f"not adding its holdings to the existing ones."
                        )
                    if plan.status == capture.EXISTING:
                        skipped += 1
                        continue
                    added = self.write(user, year, plan)
                    if added is None:
                        skipped += 1
                        continue
                    self.print_holdings(user, year, plan, added)
                    self.stdout.write(
                        f"  user {user.id} {year} {masked}: account "
                        f"value already recorded; added {added} holding value(s) "
                        f"(upload {plan.upload.id} of "
                        f"{timezone.localtime(plan.upload.as_of):%Y-%m-%d})"
                    )
                    holdings_only += 1
                    holdings_created += added
                    continue
                if plan.status == capture.NO_UPLOAD:
                    stale += 1
                    self.stdout.write(
                        f"  user {user.id} {masked}: no upload in "
                        f"{year} window — skipped (closed account or backfill "
                        f"needed manually)."
                    )
                    continue
                self.print_passed_over(user, plan)
                if plan.status == capture.UNUSABLE:
                    unusable += 1
                    self.stdout.write(self.style.WARNING(
                        f"  user {user.id} {masked}: none of its "
                        f"{plan.candidates} upload(s) in the {year} window has "
                        f"a usable value — enter the year-end value manually "
                        f"on the History page."
                    ))
                    continue
                if plan.status == capture.LEFT_OUT:
                    missing += 1
                    self.stdout.write(self.style.WARNING(
                        f"  user {user.id} {masked}: "
                        f"{missing_note(plan.left_out)} — skipped (closed or rolled "
                        f"over?). Enter its value on the History page, or "
                        f"rerun with --final to record it."
                    ))
                    continue
                gap = plan.gap
                if plan.status == capture.WAITING:
                    waiting += 1
                    self.stdout.write(
                        f"  user {user.id} {masked}: closest upload "
                        f"({timezone.localtime(plan.upload.as_of):%Y-%m-%d}) is {gap:.1f} days "
                        f"from the year end; waiting for a closer upload (the "
                        f"January {WINDOW_LAST_DAY} run records the best one)."
                    )
                    continue
                added = self.write(user, year, plan)
                if added is None:
                    skipped += 1
                    continue
                self.print_holdings(user, year, plan, added)
                created += 1
                holdings_created += added
                self.stdout.write(
                    f"  user {user.id} {year} {masked}: recorded "
                    f"(upload of {timezone.localtime(plan.upload.as_of):%Y-%m-%d}, "
                    f"{gap:.1f} days from the year end) with {added} holding "
                    f"value(s)"
                )
                if plan.far:
                    far.append(f"user {user.id} {masked} ({gap:.1f} days)")
                    self.stdout.write(self.style.WARNING(
                        f"  user {user.id} {year} {masked}: the closest "
                        f"upload is {gap:.1f} days from the year end, so "
                        f"this value may differ from the real year-end value. "
                        f"Correct it on the History page if needed."
                    ))

        self.stdout.write(self.style.SUCCESS(
            f"Captured {created} account value(s) for {year}, with "
            f"{holdings_created} holding value(s); "
            f"{holdings_only} account(s) already had a value and got holding "
            f"values only; "
            f"{skipped} already existed; {stale} had no upload in the window; "
            f"{unusable} had no usable value; {waiting} waiting for a closer upload; "
            f"{missing} not in their institution's newest export; "
            f"{self.nonpositive} upload(s) passed over for a total of zero or less."
        ))
        if far:
            self.stdout.write(self.style.WARNING(
                f"Recorded more than {MAX_GAP_DAYS} days from the year end: "
                + ", ".join(far)))
            # Only a count here: the scheduler forwards this message to the
            # push monitor (Uptime Kuma), which is outside the app, so it must
            # not carry usernames or account numbers.
            raise CommandError(
                f"Recorded {len(far)} value(s) more than {MAX_GAP_DAYS} days from "
                f"the year end; see the command output and the History page.")
