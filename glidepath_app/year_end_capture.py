"""Year-end capture: which upload gives each account its Dec 31 value (#132).

One code path for the ``capture_year_end_values`` command and the History
page's capture action. ``plan_account`` decides, without writing anything,
what capture would do for one account; ``write`` records a plan. The command
prints its plans as it goes; the History page shows them as a preview and,
on confirm, plans again and records only if nothing changed (``fingerprint``).

The rules (ADR-0005, ADR-0015, and the command's docstring): per account the
usable upload whose as-of date is closest to midnight on January 1, within
the target year or January of the next; blank, zero, negative or
unparseable totals fall through to the next-closest upload. An account whose
best upload is more than ``MAX_GAP_DAYS`` from the year end waits unless the
caller takes the best available (``take_far``); one a newer export of the
same institution left out is skipped unless the caller takes it
(``take_left_out``). Existing entries are never overwritten: an account that
already has its account entry gets only its missing holding entries, under
the stricter top-up rule in ``_plan_top_up``.
"""
import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from django.utils import timezone
from django.utils.crypto import salted_hmac

from .account_services import is_pending_activity_symbol, missing_from_newer_exports
from .models import AccountPosition, AccountUpload, HistoricalValue

# A year-end value taken from an upload further than this from midnight on
# January 1 gets a warning: markets can move a lot in a week.
MAX_GAP_DAYS = 7
# The scheduler runs the capture on these January days. Runs before the last
# day wait for an upload within MAX_GAP_DAYS; the last day takes the best.
WINDOW_FIRST_DAY = 8
WINDOW_LAST_DAY = 21

CENT = Decimal("0.01")

# Plan statuses.
RECORD = "record"                # records the account entry and its holdings
TOP_UP = "top_up"                # account entry exists; adds holding entries
EXISTING = "existing"            # account entry exists; nothing to add
NO_UPLOAD = "no_upload"          # no upload in the year's window
UNUSABLE = "unusable"            # no upload in the window has a usable total
LEFT_OUT = "left_out"            # a newer export no longer lists the account
WAITING = "waiting"              # best upload is more than MAX_GAP_DAYS away
EARLY = "early"                  # History page only: would write, but it is
                                 # before the scheduled capture's first day
WRITES = (RECORD, TOP_UP)
# Statuses the History page lets you record anyway (the command's --final,
# or running before the scheduled capture starts).
OPT_IN = (LEFT_OUT, WAITING, EARLY)


def year_window(year: int):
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


def gap_days(upload, year_end) -> float:
    return abs((upload.as_of - year_end).total_seconds()) / 86400


def waiting_rule_applies(year: int, today: date) -> bool:
    """True while the scheduled capture of last year still waits for a close
    upload: before January ``WINDOW_LAST_DAY``. An earlier year takes the
    best available, like the command's ``--year``."""
    return year == today.year - 1 and today < date(year + 1, 1, WINDOW_LAST_DAY)


def before_capture_window(year: int, today: date) -> bool:
    """True before January ``WINDOW_FIRST_DAY`` for last year: the scheduled
    capture hasn't started, so an early-January upload closer to the year
    end may still arrive. Values are never overwritten, so the History page
    records nothing then unless you tick it."""
    return year == today.year - 1 and today < date(year + 1, 1, WINDOW_FIRST_DAY)


def account_numbers(user):
    """Every account number in the user's uploads."""
    # order_by() clears Meta.ordering, whose columns would otherwise make
    # DISTINCT return one row per position.
    return list(
        AccountPosition.objects.filter(upload__user=user)
        .values_list("account_number", flat=True).order_by().distinct()
    )


def capture_years(user, today: date) -> list:
    """Years the History page offers, newest first: last year, plus each
    earlier year with an upload in its window (the year or the next
    January). The current year hasn't ended."""
    years = {today.year - 1}
    for as_of in AccountUpload.objects.filter(user=user).values_list("as_of", flat=True):
        local = timezone.localdate(as_of)
        years.add(local.year)
        if local.month == 1:
            years.add(local.year - 1)
    return sorted((y for y in years if 1900 <= y < today.year), reverse=True)


@dataclass
class PassedOver:
    """An upload skipped for its total: ``unparseable`` positions, or (when
    0) a total of zero or less."""
    upload: AccountUpload
    unparseable: int


@dataclass
class AccountPlan:
    account_number: str
    status: str
    candidates: int = 0
    passed_over: list = field(default_factory=list)
    upload: AccountUpload = None      # the chosen upload
    total: Decimal = None             # its unrounded total for the account
    gap: float = None                 # days between it and the year end
    left_out: AccountUpload = None    # the newer export that left it out
    recorded: Decimal = None          # the existing account entry's value
    holdings: dict = field(default_factory=dict)      # all, unrounded
    new_holdings: dict = field(default_factory=dict)  # to create, in cents
    differing: int = 0                # existing holding entries that differ
    totals_differ: bool = False       # top-up refused: totals don't match
    key: str = ""                     # form key for the account (account_key)
    held: str = ""                    # EARLY: the status a tick restores

    @property
    def value(self):
        return None if self.total is None else self.total.quantize(CENT)

    @property
    def far(self) -> bool:
        return self.gap is not None and self.gap > MAX_GAP_DAYS

    @property
    def difference(self) -> Decimal:
        """The account total minus all its holdings, in cents."""
        return (self.total - sum(self.holdings.values(), Decimal("0"))).quantize(CENT)



def upload_total(account_number, upload):
    """(total, unparseable) for the account's positions in ``upload``.
    Blank values count as nothing; junk like '--' counts as unparseable."""
    total = Decimal("0")
    unparseable = 0
    for position in AccountPosition.objects.filter(
            upload=upload, account_number=account_number):
        parsed = position.current_value_decimal  # parsed at import
        if parsed is None and (position.current_value or "").strip():
            unparseable += 1
        else:
            total += parsed or Decimal("0")
    return total, unparseable


def holding_totals(account_number, upload) -> dict:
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


def existing_holdings(user, year, account_number) -> dict:
    return dict(HistoricalValue.objects.filter(
        user=user, year=year, account_number=account_number,
    ).exclude(symbol="").values_list("symbol", "value"))


def _fill_holdings(plan, user, year):
    """The chosen upload's holdings, which of them to create (never one that
    exists), and how many existing holding entries differ from it."""
    plan.holdings = holding_totals(plan.account_number, plan.upload)
    existing = existing_holdings(user, year, plan.account_number)
    plan.differing = sum(1 for symbol, value in existing.items()
                         if symbol in plan.holdings
                         and plan.holdings[symbol].quantize(CENT) != value)
    plan.new_holdings = {symbol: value.quantize(CENT)
                         for symbol, value in plan.holdings.items()
                         if symbol not in existing}


def account_key(user, account_number) -> str:
    """The account's key in the History page's form: stable, per user, and
    not the number (like the upload page's ``move_key``, #198)."""
    return salted_hmac("glidepath.year_end_capture", f"{user.pk}:{account_number}",
                       algorithm="sha256").hexdigest()[:24]


def plan_account(user, year, account_number, *, take_far, take_left_out,
                 holdings_only=False):
    """What capture would do for the account; writes nothing. None when
    ``holdings_only`` and the account has no account entry for the year."""
    plan = _plan_account(user, year, account_number, take_far=take_far,
                         take_left_out=take_left_out, holdings_only=holdings_only)
    if plan is not None:
        plan.key = account_key(user, account_number)
    return plan


def _plan_account(user, year, account_number, *, take_far, take_left_out,
                  holdings_only):
    window_start, year_end, window_end = year_window(year)
    recorded = HistoricalValue.objects.filter(
        user=user, year=year, account_number=account_number, symbol="").first()
    if holdings_only and recorded is None:
        return None
    candidates = by_closeness(
        AccountUpload.objects.filter(
            user=user,
            positions__account_number=account_number,
            as_of__gte=window_start,
            as_of__lt=window_end,
        ).distinct(),
        year_end,
    )
    if recorded is not None:
        return _plan_top_up(user, year, account_number, recorded.value,
                            candidates, year_end, window_end)
    plan = AccountPlan(account_number, NO_UPLOAD, candidates=len(candidates))
    if not candidates:
        return plan
    for upload in candidates:
        total, unparseable = upload_total(account_number, upload)
        if unparseable or total <= 0:
            plan.passed_over.append(PassedOver(upload, unparseable))
            continue
        plan.upload, plan.total = upload, total
        break
    if plan.upload is None:
        plan.status = UNUSABLE
        return plan
    plan.gap = gap_days(plan.upload, year_end)
    # A newer export of the same institution (within the window) that no
    # longer lists the account: closed or rolled over, so its last value may
    # also be counted in another account.
    plan.left_out = missing_from_newer_exports(
        user, {account_number: plan.upload}, before=window_end
    ).get(account_number)
    _fill_holdings(plan, user, year)
    if plan.left_out is not None and not take_left_out:
        plan.status = LEFT_OUT
    elif plan.far and not take_far:
        plan.status = WAITING
    else:
        plan.status = RECORD
    return plan


def _plan_top_up(user, year, account_number, recorded, candidates,
                 year_end, window_end):
    """Holding entries for an account that already has its account entry,
    from the closest usable upload if it is within MAX_GAP_DAYS of the
    year end and no newer export left the account out. Once the account
    has holding entries, only an upload whose total matches the recorded
    account value may add more, so one year's holdings never mix two
    uploads."""
    plan = AccountPlan(account_number, EXISTING, candidates=len(candidates),
                       recorded=recorded)
    existing = existing_holdings(user, year, account_number)
    for upload in candidates:
        if gap_days(upload, year_end) > MAX_GAP_DAYS:
            return plan
        total, unparseable = upload_total(account_number, upload)
        if unparseable or total <= 0:
            continue
        if missing_from_newer_exports(
                user, {account_number: upload}, before=window_end
        ).get(account_number) is not None:
            return plan
        if not set(holding_totals(account_number, upload)) - set(existing):
            return plan  # nothing to add
        plan.upload, plan.total = upload, total
        plan.gap = gap_days(upload, year_end)
        if existing and abs(total - recorded) > CENT:
            plan.totals_differ = True
            return plan
        _fill_holdings(plan, user, year)
        plan.status = TOP_UP
        return plan
    return plan


def opt_in(plan):
    """Record a left-out or waiting account anyway, from its best upload, or
    an early one as planned."""
    if plan.status == EARLY:
        plan.status = plan.held
    elif plan.status in OPT_IN:
        plan.status = RECORD


def write(user, year, plan) -> int:
    """Record the plan's account entry (RECORD) and new holding entries;
    returns how many holding entries it created. Run it inside
    ``transaction.atomic()`` so the account entry and its holdings land
    together."""
    if plan.status not in WRITES:
        return 0
    if plan.status == RECORD:
        HistoricalValue.objects.create(
            user=user, year=year, account_number=plan.account_number,
            value=plan.value)
    HistoricalValue.objects.bulk_create([
        HistoricalValue(user=user, year=year, account_number=plan.account_number,
                        symbol=symbol, value=value)
        for symbol, value in plan.new_holdings.items()
    ])
    return len(plan.new_holdings)


def still_unwritten(user, year, plan) -> bool:
    """True while none of what the plan would write exists yet. Checked
    inside the confirm transaction, so a concurrent capture or manual entry
    refuses the confirm instead of failing on the unique constraint."""
    entries = HistoricalValue.objects.filter(
        user=user, year=year, account_number=plan.account_number)
    if plan.status == RECORD and entries.filter(symbol="").exists():
        return False
    return not entries.filter(symbol__in=list(plan.new_holdings)).exists()


def fingerprint(user, year, take_far, plans) -> str:
    """A digest of everything a preview shows. The confirm plans again and
    records only when the digest still matches, so it records exactly what
    the preview showed."""
    def upload_ref(upload):
        return None if upload is None else [str(upload.pk), upload.as_of.isoformat()]

    def text(amount):
        return None if amount is None else str(amount)

    payload = [str(user.pk), year, take_far, [
        [p.account_number, p.status, p.candidates, upload_ref(p.upload),
         text(p.total), upload_ref(p.left_out), text(p.recorded),
         sorted((s, str(v)) for s, v in p.holdings.items()),
         sorted((s, str(v)) for s, v in p.new_holdings.items()),
         p.differing, p.totals_differ, p.held,
         [[str(o.upload.pk), o.unparseable] for o in p.passed_over]]
        for p in plans
    ]]
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def plan_user(user, year, today):
    """(plans, take_far) for the History page: every account of the user,
    sorted by account number. Left-out accounts are never taken
    automatically; far ones wait while ``waiting_rule_applies``; before
    the scheduled capture starts (``before_capture_window``) every write
    waits for a tick (EARLY)."""
    take_far = not waiting_rule_applies(year, today)
    plans = [plan_account(user, year, number, take_far=take_far, take_left_out=False)
             for number in sorted(account_numbers(user))]
    if before_capture_window(year, today):
        for plan in plans:
            if plan.status in WRITES:
                plan.held, plan.status = plan.status, EARLY
    return plans, take_far
