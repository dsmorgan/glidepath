"""Bookmarklet import sources (#128, ADR-0014).

``/import/<source>/submit/`` takes a JSON body from a bookmarklet:

    {token, accounts: [{account_number, account_name, positions: [{...}]}]}

or the NYSaves Send bookmarklet's original single-account shape,
``{token, account_number, account_name, positions}``, which existing
bookmarklets still post. Each source maps a position's fields onto its
importer's CSV columns and runs the same importer a CSV upload does, so a
bookmarklet import is stored, replaced (#120) and valued exactly like one.

Each source has its own token scope: a token works only for the source it
was created for.
"""

from dataclasses import dataclass
from typing import Callable

from .account_services import describe_unvalued, ingest_fidelity_rows, ingest_nysaves_rows
from .models import ImportToken

NO_ACCOUNT_NUMBER = (
    "No account number found on the page. Open an account's holdings view and try again."
)
# AccountPosition.account_number and account_name lengths.
MAX_ACCOUNT_NUMBER = 50
MAX_ACCOUNT_NAME = 200


class PayloadError(ValueError):
    """A request body the endpoint refuses with HTTP 400; the message is shown."""


@dataclass(frozen=True)
class SubmittedAccount:
    number: str
    name: str
    positions: list


def text(value) -> str:
    """A position field as text: strings stripped, numbers as written, else ''."""
    if isinstance(value, bool):
        return ''
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value.strip()
    return ''


def submitted_accounts(payload: dict) -> list:
    """The accounts in a request body, checked; raises PayloadError.

    Every account needs a non-blank account number (#188) that appears only
    once, and at least one position object.
    """
    if 'accounts' in payload:
        accounts = payload['accounts']
        if not isinstance(accounts, list) or not accounts:
            raise PayloadError('No accounts provided.')
    else:
        accounts = [{key: payload.get(key) for key in ('account_number', 'account_name', 'positions')}]
    result, seen = [], set()
    for account in accounts:
        if not isinstance(account, dict):
            raise PayloadError('Each account must be an object.')
        number = account.get('account_number')
        number = number.strip() if isinstance(number, str) else ''
        if not number:
            raise PayloadError(NO_ACCOUNT_NUMBER)
        if len(number) > MAX_ACCOUNT_NUMBER:
            raise PayloadError('An account number is too long.')
        if number in seen:
            raise PayloadError('An account number appears more than once.')
        seen.add(number)
        name = account.get('account_name')
        name = name.strip()[:MAX_ACCOUNT_NAME] if isinstance(name, str) else ''
        positions = account.get('positions') or []
        if not isinstance(positions, list) or not positions:
            raise PayloadError('No positions provided.')
        if not all(isinstance(p, dict) for p in positions):
            raise PayloadError('Each position must be an object.')
        result.append(SubmittedAccount(number, name, positions))
    return result


def _rows(accounts, fields):
    return [
        {'Account Number': a.number, 'Account Name': a.name,
         **{column: text(p.get(field)) for field, column in fields.items()}}
        for a in accounts for p in a.positions
    ]


NYSAVES_FIELDS = {
    'portfolio_name': 'Portfolio Name',
    'units': 'Units',
    'unit_price': 'Unit Price',
    'current_value': 'Current Value',
}


def _ingest_nysaves(accounts, user) -> dict:
    if len(accounts) == 1:
        filename = f"NYSaves bookmarklet — acct {accounts[0].number}"
    else:
        filename = f"NYSaves bookmarklet — {len(accounts)} accounts"
    result = ingest_nysaves_rows(_rows(accounts, NYSAVES_FIELDS), user, filename,
                                 file_datetime='Bookmarklet import')
    return {key: result.get(key, []) for key in
            ('upload', 'matched', 'unmatched', 'errors', 'warnings', 'replaced')}


# Fidelity's positions CSV columns (the shape import_fidelity_csv reads).
FIDELITY_FIELDS = {
    'symbol': 'Symbol',
    'description': 'Description',
    'quantity': 'Quantity',
    'last_price': 'Last Price',
    'last_price_change': 'Last Price Change',
    'current_value': 'Current Value',
    'todays_gain_loss_dollar': "Today's Gain/Loss Dollar",
    'todays_gain_loss_percent': "Today's Gain/Loss Percent",
    'total_gain_loss_dollar': 'Total Gain/Loss Dollar',
    'total_gain_loss_percent': 'Total Gain/Loss Percent',
    'percent_of_account': 'Percent Of Account',
    'cost_basis_total': 'Cost Basis Total',
    'average_cost_basis': 'Average Cost Basis',
    'type': 'Type',
}


def _ingest_fidelity(accounts, user) -> dict:
    rows = _rows(accounts, FIDELITY_FIELDS)
    upload = ingest_fidelity_rows(rows, user, f"Fidelity bookmarklet — {len(accounts)} accounts")
    warnings = []
    skipped = len(rows) - upload.entry_count
    if skipped:
        warnings.append(f"{skipped} position(s) had no symbol and were skipped.")
    unvalued = [
        {'account_number': p.account_number, 'ticker': p.symbol, 'text': p.current_value}
        for p in upload.positions.filter(current_value_decimal__isnull=True)
    ]
    if unvalued:
        warnings.append(
            f"{len(unvalued)} position(s) have a blank or unreadable value and will be "
            f"left out of portfolio totals: {describe_unvalued(unvalued)}.")
    return {'upload': upload, 'matched': upload.entry_count, 'unmatched': [], 'errors': [],
            'warnings': warnings, 'replaced': upload.replaced_uploads}


@dataclass(frozen=True)
class ImportSource:
    slug: str
    label: str
    scope: str
    template: str
    send_bookmarklet: str
    ingest: Callable


SOURCES = {
    'nysaves': ImportSource('nysaves', 'NYSaves', ImportToken.SCOPE_NYSAVES_IMPORT,
                            'glidepath_app/nysaves_import.html', 'nysaves-send', _ingest_nysaves),
    'fidelity': ImportSource('fidelity', 'Fidelity', ImportToken.SCOPE_FIDELITY_IMPORT,
                             'glidepath_app/fidelity_import.html', 'fidelity-send', _ingest_fidelity),
}
