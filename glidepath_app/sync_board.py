"""Data for the home page sync status board (#127).

One row per account (how fresh its data is, where to refresh it) and one row
per portfolio (value, worst drift from target, a status). Everything is scoped
to the user passed in; the view passes the acting user.
"""
from decimal import Decimal

from django.utils import timezone

from . import file_dates
from .account_services import analyze_portfolio
from .models import Account, HistoricalValue, Portfolio

# Public sign-in pages, one per institution. Fixed constants: no user data
# ever goes into a URL.
INSTITUTION_LOGIN_URLS = {
    'fidelity': 'https://login.fidelity.com/',
    'etrade': 'https://us.etrade.com/e/t/user/login',
    'nysaves': 'https://www.nysaves.org/',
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
    """Last 4 characters only, as everywhere else account numbers are shown."""
    return f"…{number[-4:]}" if number else ''


def account_rows(user, now) -> list:
    rows = []
    for account in Account.objects.filter(user=user).select_related('user'):
        as_of = account.last_as_of
        age = file_dates.age_days(as_of, now)
        rows.append({
            'account': account,
            'owner': account.user.username,
            'institution': account.get_institution_display(),
            'masked_number': mask_account_number(account.account_number),
            'as_of': as_of,
            'age_days': age,
            'stale': file_dates.is_stale(as_of, now),
            'no_data': as_of is None,
            'login_url': INSTITUTION_LOGIN_URLS.get(account.institution),
        })
    # Most overdue first; accounts with no data lead.
    rows.sort(key=lambda r: (not r['no_data'], -(r['age_days'] or 0)))
    return rows


def portfolio_status(analysis: dict):
    """(status, worst_drift) for an analyze_portfolio() result.

    Needs data: no valued holdings, any current snapshot older than
    STALE_AFTER_DAYS (or an account with none), or no rule set / no rule band
    for the portfolio, so there is no target to compare. Otherwise Rebalance
    when the worst category is off target by more than REBALANCE_DRIFT_POINTS
    percentage points, else On plan. worst_drift is None when there is no
    target.
    """
    has_target = bool(analysis['target_category_breakdown'])
    drifts = [abs(c['current_pct'] - c['target_pct'])
              for c in analysis['category_details'] if 'target_pct' in c]
    worst = max(drifts) if drifts else None
    rows = analysis['holdings_as_of']
    no_values = analysis['invested_total'] <= 0
    stale = analysis['as_of_stale'] or any(r['as_of'] is None for r in rows)
    if no_values or stale or not has_target:
        return STATUS_NEEDS_DATA, worst
    if worst is not None and worst > REBALANCE_DRIFT_POINTS:
        return STATUS_REBALANCE, worst
    return STATUS_ON_PLAN, worst


def portfolio_rows(user) -> list:
    rows = []
    for portfolio in Portfolio.objects.filter(user=user):
        analysis = analyze_portfolio(portfolio)  # one call per portfolio
        status, worst = portfolio_status(analysis)
        rows.append({
            'portfolio': portfolio,
            'value': analysis['total_value'],
            'as_of': analysis['as_of'],
            'age_days': file_dates.age_days(analysis['as_of']),
            'worst_drift': worst,
            'status': status,
            'status_label': STATUS_LABELS[status],
        })
    return rows


def year_end_prompt_year(user, accounts, now):
    """Last year, in January, when any of the user's accounts has no
    year-end value for it; otherwise None."""
    local = timezone.localtime(now)
    if local.month != 1 or not accounts:
        return None
    year = local.year - 1
    have = set(HistoricalValue.objects.filter(user=user, year=year)
               .exclude(account_number='').values_list('account_number', flat=True))
    if any(a['account'].account_number not in have for a in accounts):
        return year
    return None


def build_board(user, now=None) -> dict:
    now = now or _now()
    accounts = account_rows(user, now)
    return {
        'accounts': accounts,
        'due': [a for a in accounts if a['stale'] or a['no_data']],
        'portfolios': portfolio_rows(user),
        'year_end_year': year_end_prompt_year(user, accounts, now),
        'stale_after_days': file_dates.STALE_AFTER_DAYS,
        'drift_points': REBALANCE_DRIFT_POINTS,
    }
