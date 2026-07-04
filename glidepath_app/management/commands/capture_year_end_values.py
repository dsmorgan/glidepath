"""Snapshot each account's latest-upload value into HistoricalValue.

Intended to run in early January (cron or by hand) so each year's Dec-31
value is captured from the most recent upload. Existing entries are never
overwritten — manual backfills win.
"""
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand

from glidepath_app.models import (
    AccountPosition, AccountUpload, HistoricalValue, User,
)


def _clean_value(raw: str) -> Decimal:
    raw = (raw or "").replace("$", "").replace(",", "").strip()
    try:
        return Decimal(raw) if raw else Decimal("0")
    except InvalidOperation:
        return Decimal("0")


class Command(BaseCommand):
    help = (
        "Capture each account's value (from its latest upload) as the "
        "year-end HistoricalValue. Skips accounts that already have an "
        "entry for the year."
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
        users = User.objects.filter(disabled=False)
        if options["username"]:
            users = users.filter(username=options["username"])

        created = skipped = 0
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
                        user=user, positions__account_number=account_number
                    ).order_by("-upload_datetime").first()
                )
                if latest_upload is None:
                    continue
                total = sum(
                    (_clean_value(p.current_value) for p in
                     AccountPosition.objects.filter(
                         upload=latest_upload, account_number=account_number)),
                    Decimal("0"),
                )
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
            f"{skipped} already existed."
        ))
