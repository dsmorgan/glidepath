"""Snapshot each account's year-end value into HistoricalValue.

Uploads are position exports valued on the day you upload them, not
statements. So for each account the command picks the upload closest to
midnight on January 1: the newest one on or before December 31, or the
earliest January one if it is closer (or the only one). It reports the chosen
upload's date and how many days it is from the year end, and warns when that
gap is over 7 days. run_scheduler runs it January 8-21, so early January
uploads are in before the first run. Existing entries are never overwritten —
manual backfills win, and so does the first successful capture.

Only uploads made during the target year (through January of the next year)
qualify: an account whose newest upload is older than that — e.g. closed or
transferred — is skipped with a notice instead of being snapshotted at a
stale value that would then stick forever.
"""
from datetime import datetime
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from glidepath_app.account_services import _parse_money
from glidepath_app.models import (
    AccountPosition, AccountUpload, HistoricalValue, User,
)

# A year-end value taken from an upload further than this from midnight on
# January 1 gets a warning: markets can move a lot in a week.
MAX_GAP_DAYS = 7


def _year_window(year: int):
    """(start, year_end, end) of upload datetimes considered for the year's
    Dec-31 value: [start, end) covers the year itself plus January of the next
    year, and ``year_end`` is midnight on January 1 between them."""
    start = datetime(year, 1, 1)
    year_end = datetime(year + 1, 1, 1)
    end = datetime(year + 1, 2, 1)
    if settings.USE_TZ:
        start, year_end, end = (timezone.make_aware(d) for d in (start, year_end, end))
    return start, year_end, end


def closest_to_year_end(uploads, year_end):
    """The upload in ``uploads`` (a queryset inside the window) closest to
    ``year_end``: the newest before it, or the earliest from it on when that
    one is closer or the only one. Ties go to December."""
    before = uploads.filter(upload_datetime__lt=year_end).order_by("-upload_datetime").first()
    after = uploads.filter(upload_datetime__gte=year_end).order_by("upload_datetime").first()
    if before is None or after is None:
        return before or after
    if after.upload_datetime - year_end < year_end - before.upload_datetime:
        return after
    return before


class Command(BaseCommand):
    help = (
        "Capture each account's value as the year-end HistoricalValue, from "
        "the upload closest to midnight on January 1 (within the target year "
        "or January of the next year). Skips accounts that already have an "
        "entry for the year, and accounts with no upload in that window."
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

    def handle(self, *args, **options):
        year = options["year"] or (datetime.now().year - 1)
        window_start, year_end, window_end = _year_window(year)
        users = User.objects.filter(disabled=False)
        if options["username"]:
            users = users.filter(username=options["username"])

        created = skipped = stale = 0
        for user in users:
            account_numbers = (
                AccountPosition.objects.filter(upload__user=user)
                .values_list("account_number", flat=True).distinct()
            )
            for account_number in account_numbers:
                if HistoricalValue.objects.filter(
                    user=user, year=year, account_number=account_number
                ).exists():
                    skipped += 1
                    continue
                chosen = closest_to_year_end(
                    AccountUpload.objects.filter(
                        user=user,
                        positions__account_number=account_number,
                        upload_datetime__gte=window_start,
                        upload_datetime__lt=window_end,
                    ).distinct(),
                    year_end,
                )
                if chosen is None:
                    stale += 1
                    self.stdout.write(
                        f"  {user.username} {account_number}: no upload in "
                        f"{year} window — skipped (closed account or backfill "
                        f"needed manually)."
                    )
                    continue
                total = Decimal("0")
                unparseable = 0
                for position in AccountPosition.objects.filter(
                        upload=chosen, account_number=account_number):
                    parsed = _parse_money(position.current_value)
                    if parsed is None and (position.current_value or "").strip():
                        unparseable += 1  # junk like '--' or 'n/a', not just blank
                    else:
                        total += parsed or Decimal("0")
                if unparseable:
                    self.stdout.write(self.style.WARNING(
                        f"  {user.username} {account_number}: {unparseable} "
                        f"position(s) in {chosen.filename} have "
                        f"unparseable values — skipped rather than recording "
                        f"an understated total; enter the year-end value "
                        f"manually on the History page."
                    ))
                    continue
                if total <= 0:
                    continue
                HistoricalValue.objects.create(
                    user=user, year=year, account_number=account_number,
                    value=total.quantize(Decimal("0.01")),
                )
                created += 1
                gap_days = abs((chosen.upload_datetime - year_end).total_seconds()) / 86400
                self.stdout.write(
                    f"  {user.username} {year} {account_number}: {total:.2f} "
                    f"(upload of {chosen.upload_datetime:%Y-%m-%d}, "
                    f"{gap_days:.1f} days from the year end)"
                )
                if gap_days > MAX_GAP_DAYS:
                    self.stdout.write(self.style.WARNING(
                        f"  {user.username} {year} {account_number}: the closest "
                        f"upload is {gap_days:.1f} days from the year end, so "
                        f"this value may differ from the real year-end value. "
                        f"Correct it on the History page if needed."
                    ))

        self.stdout.write(self.style.SUCCESS(
            f"Captured {created} account value(s) for {year}; "
            f"{skipped} already existed; {stale} had no upload in the window."
        ))
