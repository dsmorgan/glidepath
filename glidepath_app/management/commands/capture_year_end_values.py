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

Existing entries are never overwritten — manual backfills win, and so does the
first capture.

Only uploads whose as-of date falls in the target year (through January of
the next year) qualify: an account whose newest upload is older than that — e.g. closed or
transferred — is skipped with a notice instead of being snapshotted at a
stale value that would then stick forever.
"""
from datetime import date, datetime
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from glidepath_app.account_services import (
    missing_from_newer_exports, missing_note,
)
from glidepath_app.models import (
    AccountPosition, AccountUpload, HistoricalValue, User,
)

# A year-end value taken from an upload further than this from midnight on
# January 1 gets a warning: markets can move a lot in a week.
MAX_GAP_DAYS = 7
# The scheduler runs the capture on these January days. Runs before the last
# day wait for an upload within MAX_GAP_DAYS; the last day takes the best.
WINDOW_FIRST_DAY = 8
WINDOW_LAST_DAY = 21


def _year_window(year: int):
    """(start, year_end, end) of upload as-of datetimes considered for the year's
    Dec-31 value: [start, end) covers the year itself plus January of the next
    year, and ``year_end`` is midnight on January 1 between them."""
    start = datetime(year, 1, 1)
    year_end = datetime(year + 1, 1, 1)
    end = datetime(year + 1, 2, 1)
    start, year_end, end = (timezone.make_aware(d) for d in (start, year_end, end))
    return start, year_end, end


def by_closeness(uploads, year_end):
    """``uploads`` sorted from closest to midnight on January 1 to furthest.
    On a tie the December upload comes first."""
    def key(upload):
        delta = upload.as_of - year_end
        return (abs(delta.total_seconds()), delta.total_seconds() >= 0)
    return sorted(uploads, key=key)


def _mask(account_number: str) -> str:
    """The account number with all but its last 4 characters hidden, for
    output that ends up in logs. A number of 4 characters or fewer is hidden
    entirely."""
    text = str(account_number)
    return "****" + (text[-4:] if len(text) > 4 else "")


def _today() -> date:
    return timezone.localdate()


def gap_days(upload, year_end) -> float:
    return abs((upload.as_of - year_end).total_seconds()) / 86400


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

    def account_total(self, user, account_number, upload):
        """The account's total in ``upload``, or None (with a warning for
        unparseable values) when it has no usable value."""
        total = Decimal("0")
        unparseable = 0
        for position in AccountPosition.objects.filter(
                upload=upload, account_number=account_number):
            parsed = position.current_value_decimal  # parsed at import
            if parsed is None and (position.current_value or "").strip():
                unparseable += 1  # junk like '--' or 'n/a', not just blank
            else:
                total += parsed or Decimal("0")
        if unparseable:
            self.stdout.write(self.style.WARNING(
                f"  user {user.id} {_mask(account_number)}: {unparseable} "
                f"position(s) in upload {upload.id} have unparseable values — "
                f"not using that upload rather than recording an understated "
                f"total."
            ))
            return None
        if total <= 0:
            return None
        return total

    def handle(self, *args, **options):
        today = _today()
        explicit_year = options["year"] is not None
        year = options["year"] or (today.year - 1)
        final = (options["final"] or explicit_year
                 or today >= date(year + 1, 1, WINDOW_LAST_DAY))
        window_start, year_end, window_end = _year_window(year)
        users = User.objects.filter(disabled=False)
        if options["username"]:
            users = users.filter(username=options["username"])

        created = skipped = stale = unusable = waiting = missing = 0
        far = []
        for user in users:
            # order_by() clears Meta.ordering, whose columns would otherwise
            # make DISTINCT return one row per position.
            account_numbers = (
                AccountPosition.objects.filter(upload__user=user)
                .values_list("account_number", flat=True).order_by().distinct()
            )
            for account_number in account_numbers:
                if HistoricalValue.objects.filter(
                    user=user, year=year, account_number=account_number
                ).exists():
                    skipped += 1
                    continue
                candidates = by_closeness(
                    AccountUpload.objects.filter(
                        user=user,
                        positions__account_number=account_number,
                        as_of__gte=window_start,
                        as_of__lt=window_end,
                    ).distinct(),
                    year_end,
                )
                if not candidates:
                    stale += 1
                    self.stdout.write(
                        f"  user {user.id} {_mask(account_number)}: no upload in "
                        f"{year} window — skipped (closed account or backfill "
                        f"needed manually)."
                    )
                    continue
                chosen = total = None
                for upload in candidates:
                    total = self.account_total(user, account_number, upload)
                    if total is not None:
                        chosen = upload
                        break
                if chosen is None:
                    unusable += 1
                    self.stdout.write(self.style.WARNING(
                        f"  user {user.id} {_mask(account_number)}: none of its "
                        f"{len(candidates)} upload(s) in the {year} window has "
                        f"a usable value — enter the year-end value manually "
                        f"on the History page."
                    ))
                    continue
                # A newer export of the same institution (within the window)
                # that no longer lists the account: closed or rolled over, so
                # its last value may also be counted in another account.
                left_out = missing_from_newer_exports(
                    user, {account_number: chosen}, before=window_end
                ).get(account_number)
                if left_out is not None and not options["final"]:
                    missing += 1
                    self.stdout.write(self.style.WARNING(
                        f"  user {user.id} {_mask(account_number)}: "
                        f"{missing_note(left_out)} — skipped (closed or rolled "
                        f"over?). Enter its value on the History page, or "
                        f"rerun with --final to record it."
                    ))
                    continue
                gap = gap_days(chosen, year_end)
                if gap > MAX_GAP_DAYS and not final:
                    waiting += 1
                    self.stdout.write(
                        f"  user {user.id} {_mask(account_number)}: closest upload "
                        f"({timezone.localtime(chosen.as_of):%Y-%m-%d}) is {gap:.1f} days "
                        f"from the year end; waiting for a closer upload (the "
                        f"January {WINDOW_LAST_DAY} run records the best one)."
                    )
                    continue
                HistoricalValue.objects.create(
                    user=user, year=year, account_number=account_number,
                    value=total.quantize(Decimal("0.01")),
                )
                created += 1
                self.stdout.write(
                    f"  user {user.id} {year} {_mask(account_number)}: recorded "
                    f"(upload of {timezone.localtime(chosen.as_of):%Y-%m-%d}, "
                    f"{gap:.1f} days from the year end)"
                )
                if gap > MAX_GAP_DAYS:
                    far.append(f"user {user.id} {_mask(account_number)} ({gap:.1f} days)")
                    self.stdout.write(self.style.WARNING(
                        f"  user {user.id} {year} {_mask(account_number)}: the closest "
                        f"upload is {gap:.1f} days from the year end, so "
                        f"this value may differ from the real year-end value. "
                        f"Correct it on the History page if needed."
                    ))

        self.stdout.write(self.style.SUCCESS(
            f"Captured {created} account value(s) for {year}; "
            f"{skipped} already existed; {stale} had no upload in the window; "
            f"{unusable} had no usable value; {waiting} waiting for a closer upload; "
            f"{missing} not in their institution's newest export."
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
