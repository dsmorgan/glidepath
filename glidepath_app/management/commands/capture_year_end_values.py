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
first capture.

An upload whose total for the account is zero or less is passed over with a
line naming the account (masked) and the upload id, and counted in the summary.

Only uploads whose as-of date falls in the target year (through January of
the next year) qualify: an account whose newest upload is older than that — e.g. closed or
transferred — is skipped with a notice instead of being snapshotted at a
stale value that would then stick forever.
"""
from datetime import date, datetime
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from django.db import transaction

from glidepath_app.account_services import (
    is_pending_activity_symbol, missing_from_newer_exports, missing_note,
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
        parser.add_argument(
            "--holdings-only", action="store_true",
            help="Only add holding values to accounts that already have the "
                 "year's account value (a one-time backfill for years captured "
                 "before holding values existed); record nothing else.",
        )

    def account_total(self, user, account_number, upload, quiet=False):
        """The account's total in ``upload``, or None when it has no usable
        value: a warning for unparseable values, a note for a total of zero
        or less (counted in the summary). ``quiet`` drops both."""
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
            if quiet:
                return None
            self.stdout.write(self.style.WARNING(
                f"  user {user.id} {_mask(account_number)}: {unparseable} "
                f"position(s) in upload {upload.id} have unparseable values — "
                f"not using that upload rather than recording an understated "
                f"total."
            ))
            return None
        if total <= 0:
            if quiet:
                return None
            self.nonpositive += 1
            self.stdout.write(
                f"  user {user.id} {_mask(account_number)}: upload {upload.id} "
                f"totals zero or less for the account — not using that upload."
            )
            return None
        return total

    def holding_totals(self, account_number, upload) -> dict:
        """{symbol: Decimal} for the account's positions in ``upload`` whose
        symbol totals more than zero. Several rows for one symbol add up.
        Blank symbols and pending activity (not a holding) are left out."""
        totals = {}
        for position in AccountPosition.objects.filter(
                upload=upload, account_number=account_number):
            symbol = (position.symbol or "").strip()
            if not symbol or is_pending_activity_symbol(symbol):
                continue
            totals[symbol] = totals.get(symbol, Decimal("0")) + (
                position.current_value_decimal or Decimal("0"))
        return {s: v for s, v in totals.items() if v > 0}

    def record_holdings(self, user, year, account_number, upload, total) -> int:
        """Create the missing holding entries for the account from ``upload``;
        returns how many were created. Never overwrites an entry. When it
        creates any, says by how much the upload's holdings fall short of (or
        exceed) the account ``total``."""
        holdings = self.holding_totals(account_number, upload)
        existing = self.existing_holdings(user, year, account_number)
        differing = sum(1 for symbol, value in existing.items()
                        if symbol in holdings
                        and holdings[symbol].quantize(Decimal("0.01")) != value)
        if differing:
            self.stdout.write(
                f"  user {user.id} {year} {_mask(account_number)}: {differing} "
                f"existing holding value(s) differ from upload {upload.id}; "
                f"kept them."
            )
        rows = [
            HistoricalValue(user=user, year=year, account_number=account_number,
                            symbol=symbol, value=value.quantize(Decimal("0.01")))
            for symbol, value in holdings.items()
            if symbol not in existing
        ]
        HistoricalValue.objects.bulk_create(rows)
        difference = (total - sum(holdings.values(), Decimal("0"))).quantize(Decimal("0.01"))
        if rows and difference:
            self.stdout.write(
                f"  user {user.id} {year} {_mask(account_number)}: holding values "
                f"differ from the account value by {difference} (pending "
                f"activity, blank symbols, or holdings of zero or less)."
            )
        return len(rows)

    @staticmethod
    def existing_holdings(user, year, account_number) -> dict:
        return dict(HistoricalValue.objects.filter(
            user=user, year=year, account_number=account_number,
        ).exclude(symbol="").values_list("symbol", "value"))

    def _holdings_only(self, user, year, account_number, candidates,
                       year_end, window_end) -> int:
        """Holding entries for an account that already has its account entry,
        from the closest usable upload if it is within MAX_GAP_DAYS of the
        year end and no newer export left the account out. Once the account
        has holding entries, only an upload whose total matches the recorded
        account value may add more, so one year's holdings never mix two
        uploads. Returns how many were created."""
        recorded = HistoricalValue.objects.get(
            user=user, year=year, account_number=account_number, symbol="").value
        existing = self.existing_holdings(user, year, account_number)
        for upload in candidates:
            if gap_days(upload, year_end) > MAX_GAP_DAYS:
                return 0
            total = self.account_total(user, account_number, upload, quiet=True)
            if total is None:
                continue
            if missing_from_newer_exports(
                    user, {account_number: upload}, before=window_end
            ).get(account_number) is not None:
                return 0
            if not set(self.holding_totals(account_number, upload)) - set(existing):
                return 0  # nothing to add
            if existing and abs(total - recorded) > Decimal("0.01"):
                self.stdout.write(
                    f"  user {user.id} {year} {_mask(account_number)}: upload "
                    f"{upload.id} totals differ from the recorded account value; "
                    f"not adding its holdings to the existing ones."
                )
                return 0
            added = self.record_holdings(user, year, account_number, upload, total)
            if added:
                self.stdout.write(
                    f"  user {user.id} {year} {_mask(account_number)}: account "
                    f"value already recorded; added {added} holding value(s) "
                    f"(upload {upload.id} of "
                    f"{timezone.localtime(upload.as_of):%Y-%m-%d})"
                )
            return added
        return 0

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
        holdings_created = holdings_only = 0
        self.nonpositive = 0
        far = []
        for user in users:
            # order_by() clears Meta.ordering, whose columns would otherwise
            # make DISTINCT return one row per position.
            account_numbers = (
                AccountPosition.objects.filter(upload__user=user)
                .values_list("account_number", flat=True).order_by().distinct()
            )
            for account_number in account_numbers:
                recorded = HistoricalValue.objects.filter(
                    user=user, year=year, account_number=account_number)
                has_value = recorded.filter(symbol="").exists()
                if options["holdings_only"] and not has_value:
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
                if has_value:
                    # The account entry exists (a manual backfill, or a
                    # capture from before holding entries): add the missing
                    # holding entries only from a close upload no newer
                    # export left out, and stay quiet otherwise.
                    added = self._holdings_only(user, year, account_number,
                                                candidates, year_end, window_end)
                    if added:
                        holdings_only += 1
                        holdings_created += added
                    else:
                        skipped += 1
                    continue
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
                with transaction.atomic():
                    HistoricalValue.objects.create(
                        user=user, year=year, account_number=account_number,
                        value=total.quantize(Decimal("0.01")),
                    )
                    added = self.record_holdings(user, year, account_number, chosen, total)
                created += 1
                holdings_created += added
                self.stdout.write(
                    f"  user {user.id} {year} {_mask(account_number)}: recorded "
                    f"(upload of {timezone.localtime(chosen.as_of):%Y-%m-%d}, "
                    f"{gap:.1f} days from the year end) with {added} holding "
                    f"value(s)"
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
