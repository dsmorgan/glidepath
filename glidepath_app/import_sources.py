"""Bookmarklet import sources (#128, ADR-0016).

``/import/<source>/submit/`` takes a JSON body from a bookmarklet:

    {token, accounts: [{account_number, account_name, positions: [{...}]}]}

or, for NYSaves only, the Send bookmarklet's original single-account shape
``{token, account_number, account_name, positions}``, which existing
bookmarklets still post. Each source maps a position's fields onto its
importer's CSV columns and runs the same importer a CSV upload does, so a
bookmarklet import is stored, replaced (#120) and valued exactly like one.

Each source has its own token scope, and a source's import may only touch
account numbers that are new to the user or already that source's
(``institution_conflicts``), so a token for one source can't take over
another institution's accounts. ``"preview": true`` checks a body and
reports what it would do without storing anything.
"""

from dataclasses import dataclass
from typing import Callable

from django.utils import timezone

from .account_services import (
    clean_account_number, describe_unvalued, ingest_fidelity_rows, ingest_nysaves_rows,
)
from .models import Account, AccountPosition, AccountUpload, ImportToken

NO_ACCOUNT_NUMBER = (
    "No account number found on the page. Open an account's holdings view and try again."
)
# AccountPosition.account_number and account_name lengths.
MAX_ACCOUNT_NUMBER = 50
MAX_ACCOUNT_NAME = 200
# Far more than a family's accounts; the 64 KB body cap is the other bound.
MAX_ACCOUNTS = 50
MAX_POSITIONS = 1000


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


def submitted_accounts(payload: dict, single_account_shape: bool = False) -> list:
    """The accounts in a request body, checked; raises PayloadError.

    Every account needs a non-blank account number (#188, cleaned with
    ``clean_account_number``) that appears only once, and at least one
    position object; a body holds at most MAX_ACCOUNTS accounts and
    MAX_POSITIONS positions. ``single_account_shape`` also accepts the
    original NYSaves body.
    """
    if 'accounts' in payload:
        accounts = payload['accounts']
        if not isinstance(accounts, list) or not accounts:
            raise PayloadError('No accounts provided.')
    elif single_account_shape:
        accounts = [{key: payload.get(key) for key in ('account_number', 'account_name', 'positions')}]
    else:
        raise PayloadError('No accounts provided.')
    if len(accounts) > MAX_ACCOUNTS:
        raise PayloadError(f'Too many accounts: send at most {MAX_ACCOUNTS} at a time.')
    result, seen = [], set()
    for account in accounts:
        if not isinstance(account, dict):
            raise PayloadError('Each account must be an object.')
        number = clean_account_number(account.get('account_number'))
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
    if sum(len(a.positions) for a in result) > MAX_POSITIONS:
        raise PayloadError(f'Too many positions: send at most {MAX_POSITIONS} at a time.')
    return result


def last4(number: str) -> str:
    return number[-4:]


def current_institutions(user, numbers=None) -> dict:
    """{number: institution} for the user's accounts that some upload still
    holds (``last_as_of`` set): the institution of each one's current
    snapshot (ADR-0012)."""
    rows = Account.objects.filter(user=user, last_as_of__isnull=False)
    if numbers is not None:
        rows = rows.filter(account_number__in=set(numbers))
    return dict(rows.values_list('account_number', 'institution'))


def institution_holders(user, upload_type: str, numbers, institutions=None) -> dict:
    """{number: sorted other upload types} for the submitted numbers this
    user already holds under another institution.

    An Account row of a different ``institution`` that some upload still
    holds, or a position in an upload of another type, makes a number another
    source's; importing it here would make this source's upload the account's
    current snapshot (ADR-0012) and flip ``Account.institution``. A row whose
    uploads were all deleted (``last_as_of`` cleared by ``sync_accounts``)
    doesn't count, so deleting the old uploads frees the number. An account
    whose current snapshot is already this source's (``Account.institution``
    equals ``upload_type``, ``last_as_of`` set) is this source's, even when
    older uploads from its previous institution still hold it: that is an
    account that moved (#198).

    ``institutions`` is ``current_institutions(user)`` read before an import
    changed the rows; by default it is read now. The bookmarklet endpoint and
    CSV uploads (#198) share this rule.
    """
    numbers = set(numbers)
    if institutions is None:
        institutions = current_institutions(user, numbers)
    held = {}
    for number in numbers:
        institution = institutions.get(number)
        if institution and institution != upload_type:
            held.setdefault(number, set()).add(institution)
    for number, institution in (
            AccountPosition.objects.filter(upload__user=user, account_number__in=numbers)
            .exclude(upload__upload_type=upload_type)
            .values_list('account_number', 'upload__upload_type').distinct()):
        held.setdefault(number, set()).add(institution)
    return {number: sorted(types) for number, types in sorted(held.items())
            if institutions.get(number) != upload_type}


def institution_conflicts(user, upload_type: str, numbers) -> list:
    """The submitted numbers this user already holds under another
    institution (``institution_holders``), sorted."""
    return list(institution_holders(user, upload_type, numbers))


def conflict_error(conflicts) -> str:
    endings = ', '.join(last4(n) for n in conflicts)
    return (f"Nothing was imported: Glidepath already has account(s) ending {endings} from "
            "another institution. Check that you're on the right site.")


def omitted_from_latest_export(user, upload_type: str, numbers):
    """Accounts in the user's latest dated export of this source that a post
    leaves out, as (masked endings, export) or ([], None). Not an error: the
    left-out accounts keep their earlier holdings."""
    export = (AccountUpload.objects.filter(user=user, upload_type=upload_type, as_of_source='file')
              .order_by('-as_of', '-upload_datetime').first())
    if export is None:
        return [], None
    held = set(export.positions.values_list('account_number', flat=True))
    return sorted(last4(n) for n in held - set(numbers)), export


def omitted_note(label, endings, export) -> str:
    if not endings:
        return ''
    local = timezone.localtime(export.as_of)
    day = f"{local:%b} {local.day}, {local.year}"
    return (f"Your latest {label} export ({day}) also has account(s) ending {', '.join(endings)}; "
            "this import leaves them out, so they keep their earlier holdings.")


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
    scope: str           # the ImportToken scope that may post here
    upload_type: str     # AccountUpload.upload_type and Account.institution it writes
    template: str
    send_bookmarklet: str
    ingest: Callable
    single_account_shape: bool = False  # accept the pre-#128 NYSaves body


SOURCES = {
    'nysaves': ImportSource('nysaves', 'NYSaves', ImportToken.SCOPE_NYSAVES_IMPORT, 'nysaves',
                            'glidepath_app/nysaves_import.html', 'nysaves-send', _ingest_nysaves,
                            single_account_shape=True),
    'fidelity': ImportSource('fidelity', 'Fidelity', ImportToken.SCOPE_FIDELITY_IMPORT, 'fidelity',
                             'glidepath_app/fidelity_import.html', 'fidelity-send', _ingest_fidelity),
}
