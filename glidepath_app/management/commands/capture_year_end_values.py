"""Snapshot each account's latest-upload value into HistoricalValue.

Intended to run after January ends (run_scheduler runs it February 1-14), so
each year's Dec-31 value is captured from the most recent upload, including
statements for December uploaded in January. Existing entries are never
overwritten — manual backfills win.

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


def _year_window(year: int):
    """[start, end) of upload datetimes considered representative of the
    year's Dec-31 value: the year itself plus January of the next year."""
    start = datetime(year, 1, 1)
    end = datetime(year + 1, 2, 1)
    if settings.USE_TZ:
        start = timezone.make_aware(start)
        end = timezone.make_aware(end)
    return start, end


class Command(BaseCommand):
    help = (
        "Capture each account's value (from its latest upload within the "
        "target year, through January of the next year) as the year-end "
        "HistoricalValue. Skips accounts that already have an entry for the "
        "year, and accounts with no upload in that window."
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
        window_start, window_end = _year_window(year)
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
                latest_upload = (
                    AccountUpload.objects.filter(
                        user=user,
                        positions__account_number=account_number,
                        upload_datetime__gte=window_start,
                        upload_datetime__lt=window_end,
                    ).order_by("-upload_datetime").first()
                )
                if latest_upload is None:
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
                        upload=latest_upload, account_number=account_number):
                    parsed = _parse_money(position.current_value)
                    if parsed is None and (position.current_value or "").strip():
                        unparseable += 1  # junk like '--' or 'n/a', not just blank
                    else:
                        total += parsed or Decimal("0")
                if unparseable:
                    self.stdout.write(self.style.WARNING(
                        f"  {user.username} {account_number}: {unparseable} "
                        f"position(s) in {latest_upload.filename} have "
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
                self.stdout.write(
                    f"  {user.username} {year} {account_number}: {total:.2f}"
                )

        self.stdout.write(self.style.SUCCESS(
            f"Captured {created} account value(s) for {year}; "
            f"{skipped} already existed; {stale} had no upload in the window."
        ))
