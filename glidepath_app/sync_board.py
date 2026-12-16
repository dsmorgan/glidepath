"""Data for the home page sync status board (#127).

One row per account (how fresh its data is, where to refresh it) and one row
per portfolio (value, worst drift from target, a status). Everything is scoped
to the user passed in; the view passes the acting user.
"""
from datetime import datetime
from decimal import Decimal

from django.utils import timezone

from . import file_dates
from .account_services import analyze_portfolio, current_uploads, missing_from_newer_exports
from .models import Account, AccountPosition, HistoricalValue, Portfolio

# Public sign-in pages, one per institution. Fixed constants: no user data
# ever goes into a URL.
INSTITUTION_LOGIN_URLS = {
    'fidelity': 'https://digital.fidelity.com/prgw/digital/login/full-page',
    'etrade': 'https://us.etrade.com/e/t/user/login',
    'nysaves': 'https://www.nysaves.org/nytpl/auth/llS.cs',
}

# A portfolio needs rebalancing when any category sits more than this many
# percentage points from its target.
REBALANCE_DRIFT_POINTS = Decimal('5')

STATUS_ON_PLAN = 'on_plan'
STATUS_REBALANCE = 'rebalance'
STATUS_NEEDS_DATA = 'needs_data'
STATUS_LABELS = {
    STATUS_ON_PLAN: 'On plan',
    STATUS_REBALANCE: 'Rebalance',
    STATUS_NEEDS_DATA: 'Needs data',
}


def _now():
    return timezone.now()


def mask_account_number(number: str) -> str:
    """The last 4 characters after an ellipsis, as everywhere else account
    numbers are shown."""
    return f"…{number[-4:]}" if number else ''


# Account states, in display text.
ACCT_CURRENT = 'current'
ACCT_STALE = 'stale'
ACCT_NO_UPLOADS = 'no_uploads'
ACCT_MISSING = 'missing'
ACCT_UNPARSED = 'unparsed'
ACCOUNT_STATE_LABELS = {
    ACCT_CURRENT: 'Current',
    ACCT_STALE: 'Stale',
    ACCT_NO_UPLOADS: 'No uploads',
    ACCT_MISSING: 'Not in newest export',
    ACCT_UNPARSED: 'Date unrecognized',  # the page adds "N days since upload"
}


def account_rows(user, now) -> list:
    accounts = list(Account.objects.filter(user=user).select_related('user'))
    snapshots = current_uploads(user, [a.account_number for a in accounts])
    # Once per user, not per portfolio.
    missing = missing_from_newer_exports(user, snapshots)
    rows = []
    for account in accounts:
        snap = snapshots.get(account.account_number)
        as_of = snap.as_of if snap else None
        age = file_dates.age_days(as_of, now)
        stale = file_dates.is_stale(as_of, now)
        if snap is None:
            state = ACCT_NO_UPLOADS
        elif account.account_number in missing:
            state = ACCT_MISSING
        elif snap.as_of_source == 'unparsed':
            state = ACCT_UNPARSED
        elif stale:
            state = ACCT_STALE
        else:
            state = ACCT_CURRENT
        rows.append({
            'account': account,
            'owner': account.user.username,
            'institution': account.get_institution_display(),
            'masked_number': mask_account_number(account.account_number),
            'as_of': as_of,
            'age_days': age,
            'state': state,
            'state_label': ACCOUNT_STATE_LABELS[state],
            # Accounts that will never be updated (no upload, left out of the
            # newest export) are not "due".
            # An unrecognized date falls back to the upload time, so its age
            # counts the same way.
            'due': state == ACCT_STALE or (state == ACCT_UNPARSED and stale),
            'login_url': INSTITUTION_LOGIN_URLS.get(account.institution),
        })
    # Most overdue first.
    rows.sort(key=lambda r: (not r['due'], -(r['age_days'] or 0)))
    return rows


def portfolio_status(analysis: dict, portfolio=None):
    """(status, worst_drift, reasons) for an analyze_portfolio() result.

    Needs data (reasons say why): no valued holdings, holdings without a
    value, a current snapshot older than STALE_AFTER_DAYS or missing, an
    account left out of a newer export, holdings in no asset category
    (unmapped funds), no rule set or rule band, or a missing birth year or
    enrollment/retirement age. Otherwise Rebalance when the worst category is
    off target by more than REBALANCE_DRIFT_POINTS percentage points, else On
    plan. This is the board's own threshold; the Rebalance page has its own
    tolerance. worst_drift is None when there is no target.
    """
    reasons = []
    targets = analysis.get('target_category_breakdown') or {}
    details = analysis.get('category_details') or []
    drifts = [abs(c['current_pct'] - c['target_pct']) for c in details if 'target_pct' in c]
    worst = max(drifts) if drifts else None
    rows = analysis.get('holdings_as_of') or []
    if analysis.get('invested_total', Decimal(0)) <= 0:
        reasons.append('no valued holdings')
    if analysis.get('unvalued'):
        reasons.append('unvalued holdings')
    if analysis.get('as_of_stale'):
        reasons.append('stale data')
    if any(r['as_of'] is None for r in rows):
        reasons.append('missing snapshot')
    if analysis.get('as_of_missing'):
        reasons.append('account missing from newest export')
    if portfolio is not None:
        if portfolio.ruleset_id is None:
            reasons.append('no rule set')
        elif not portfolio.year_born or not (
                portfolio.enrollment_age if portfolio.account_type == 'education'
                else portfolio.retirement_age):
            reasons.append('missing birth year or age')
    if not targets and 'no rule set' not in reasons and 'missing birth year or age' not in reasons:
        reasons.append('no rule set' if portfolio is None else 'no matching rule band')
    if analysis.get('unmapped'):
        reasons.append('unmapped funds')
    if reasons:
        return STATUS_NEEDS_DATA, worst, reasons
    if worst is not None and worst > REBALANCE_DRIFT_POINTS:
        return STATUS_REBALANCE, worst, []
    return STATUS_ON_PLAN, worst, []


def portfolio_rows(user, now) -> list:
    rows = []
    for portfolio in Portfolio.objects.filter(user=user):
        analysis = analyze_portfolio(portfolio)  # one call per portfolio
        status, worst, reasons = portfolio_status(analysis, portfolio)
        rows.append({
            'portfolio': portfolio,
            'value': analysis['total_value'],
            'as_of': analysis['as_of'],
            'age_days': file_dates.age_days(analysis['as_of'], now),
            'worst_drift': worst,
            'status': status,
            'status_label': STATUS_LABELS[status],
            'reasons': ', '.join(reasons),
        })
    return rows


def year_end_prompt_year(user, accounts, now):
    """Last year, in January (Eastern), when an account that existed at the
    year end (any upload dated before Jan 1) has no account-level year-end
    value for it; otherwise None. Accounts that will never be
    updated (no upload, left out of the newest export) are skipped."""
    local = timezone.localtime(now)
    if local.month != 1:
        return None
    year = local.year - 1
    new_year = timezone.make_aware(datetime(local.year, 1, 1))
    candidates = {a['account'].account_number for a in accounts
                  if a['state'] not in (ACCT_NO_UPLOADS, ACCT_MISSING)}
    # Existed at the year end: any upload of the account dated before Jan 1.
    due = set(AccountPosition.objects.filter(
        upload__user=user, upload__as_of__lt=new_year, account_number__in=candidates,
    ).values_list('account_number', flat=True))
    if not due:
        return None
    # Account entries only: holding entries (account + symbol) never stand
    # in for a missing account entry (ADR-0015).
    have = set(HistoricalValue.objects.filter(user=user, year=year, symbol='')
               .exclude(account_number='').values_list('account_number', flat=True))
    return year if any(n not in have for n in due) else None


def year_end_prompt(user, now=None):
    """``year_end_prompt_year`` for a page without the board (History,
    #132): builds the account rows only in January."""
    now = now or _now()
    if timezone.localtime(now).month != 1:
        return None
    return year_end_prompt_year(user, account_rows(user, now), now)


def build_board(user, now=None) -> dict:
    now = now or _now()
    accounts = account_rows(user, now)
    return {
        'accounts': accounts,
        'due': [a for a in accounts if a['due']],
        'portfolios': portfolio_rows(user, now),
        'year_end_year': year_end_prompt_year(user, accounts, now),
        'stale_after_days': file_dates.STALE_AFTER_DAYS,
        'drift_points': REBALANCE_DRIFT_POINTS,
    }
