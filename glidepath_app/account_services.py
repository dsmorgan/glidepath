"""Service functions for importing and managing account position CSV uploads and portfolio analysis."""

import csv
import logging
from datetime import date
import re
import unicodedata
from io import StringIO
from decimal import Decimal, ROUND_HALF_UP, ROUND_FLOOR
from django.db import transaction
from django.utils import timezone
from .timeutil import current_calendar_year
from django.db.models import Sum, DecimalField
from django.db.models.functions import Coalesce
from . import file_dates
from .money import parse_amount
from .models import (
    Account, AccountUpload, AccountPosition, User, Portfolio, Fund,
    FundProvider, VirtualFund,
)

logger = logging.getLogger(__name__)


def normalize_symbol(symbol: str) -> str:
    """
    Normalize a symbol by removing non-alphanumeric characters except hyphens.

    Examples:
        "FCASH**" -> "FCASH"
        "BTC" -> "BTC"
    """
    if not symbol:
        return ""
    # Remove ** and other special characters, keep only letters, numbers, and hyphens
    normalized = re.sub(r'[^A-Za-z0-9-]', '', symbol)
    return normalized.strip()


def is_pending_activity_symbol(symbol: str) -> bool:
    """True for Fidelity's "Pending activity" pseudo-position (not a holding)."""
    return re.sub(r'[^a-z]', '', (symbol or '').lower()) == 'pendingactivity'


# What extract_file_datetime returns for a file with no date line.
DATE_NOT_FOUND = "Date not found in file"


def extract_file_datetime(file_content: str) -> str:
    """
    Extract the file datetime string from the CSV content.

    Supports both formats:
    - Fidelity: "Date downloaded Nov-08-2025 7:54 p.m ET"
    - E-Trade: "Generated at Nov 12 2025 05:44 PM ET"
    """
    lines = file_content.strip().split('\n')

    # Look for the date line in the last few lines
    for line in reversed(lines[-5:]):
        # Check for Fidelity format
        if 'Date downloaded' in line:
            date_str = line.strip().strip('"')
            return date_str
        # Check for E-Trade format
        elif 'Generated at' in line:
            date_str = line.strip().strip('"')
            return date_str

    return DATE_NOT_FOUND


def is_valid_position_row(row: dict) -> bool:
    """
    Check if a CSV row represents a valid position (has a symbol).

    Returns False for:
    - Rows where only first column has data
    - Rows with blank Symbol field
    - Informational/footer rows
    """
    symbol = (row.get('Symbol') or '').strip()

    # Must have a symbol
    if not symbol:
        return False

    # Must have account number
    if not clean_account_number(row.get('Account Number')):
        return False

    return True


def has_no_date_line(file_datetime) -> bool:
    """True when an export had no date line (``extract_file_datetime`` found
    none), so its ``file_datetime`` text says nothing about the data."""
    text = (file_datetime or '').strip()
    return not text or text == DATE_NOT_FOUND


def replace_superseded_uploads(user, upload_type, account_numbers, as_of,
                               as_of_source, file_datetime) -> int:
    """Delete the user's earlier uploads that a new upload makes redundant.

    Call it inside the importer's transaction, just before creating the new
    upload, so a failed import never loses the earlier one.

    Replacement never keys on the filename: two accounts exported under the
    same default name are different snapshots. An earlier upload is replaced
    only when it is the same snapshot of the same accounts (ADR-0012):

    - same user, source (``upload_type``) and ``as_of_source``;
    - the same data date:
      - ``file``: an equal ``as_of`` (the export's own timestamp);
      - ``unparsed`` with a date line: equal date-line text (the brokerage's
        stamp of that export, in a format we don't read);
      - ``upload`` (NYSaves) and ``unparsed`` with no date line: ``as_of`` is
        the import time, so only an earlier one of these from the same local
        calendar day (``TIME_ZONE``) counts. A no-date-line text never matches
        a file that has one, and an import from another day is kept as
        history for year-end capture;
    - every account it holds is also in the new upload, so replacing it never
      drops an account. A different account never replaces another.

    Returns the count deleted.
    """
    candidates = AccountUpload.objects.filter(
        user=user, upload_type=upload_type, as_of_source=as_of_source)
    if as_of_source == 'file':
        same_data = list(candidates.filter(as_of=as_of))
    elif as_of_source == 'unparsed' and not has_no_date_line(file_datetime):
        same_data = list(candidates.filter(file_datetime=file_datetime))
    else:
        day = file_dates.local_date(as_of)
        same_data = [
            u for u in candidates
            if file_dates.local_date(u.as_of) == day
            and (as_of_source != 'unparsed' or has_no_date_line(u.file_datetime))
        ]
    if not same_data:
        return 0
    held = _accounts_by_upload(user, upload_type)
    new_accounts = set(account_numbers)
    redundant = [u.pk for u in same_data if held.get(u.pk, set()) <= new_accounts]
    AccountUpload.objects.filter(pk__in=redundant).delete()
    return len(redundant)


def replaced_note(count: int) -> str:
    """The sentence an import result shows for replaced uploads, or ''."""
    if not count:
        return ''
    noun = 'upload' if count == 1 else 'uploads'
    return f"Replaced {count} earlier {noun} of the same data."


@transaction.atomic
def import_fidelity_csv(file_obj, user: User, filename: str) -> AccountUpload:
    """
    Import a Fidelity portfolio positions CSV file.

    Args:
        file_obj: File object containing CSV data
        user: User who is uploading the file
        filename: Original filename of the upload

    Returns:
        AccountUpload object

    Raises:
        ValueError: If CSV format is invalid or required data is missing
    """
    # Read the file content
    try:
        content = file_obj.read()
        if isinstance(content, bytes):
            content = content.decode('utf-8-sig')  # Handle BOM if present
    except Exception as e:
        raise ValueError(f"Error reading file: {str(e)}")

    # Extract file datetime from the bottom of the file
    file_datetime = extract_file_datetime(content)

    # Parse CSV
    csv_file = StringIO(content)
    try:
        reader = csv.DictReader(csv_file)
        rows = list(reader)
    except Exception as e:
        raise ValueError(f"Error parsing CSV: {str(e)}")

    if not rows:
        raise ValueError("CSV file is empty")

    # Filter valid position rows
    valid_rows = [row for row in rows if is_valid_position_row(row)]

    if not valid_rows:
        raise ValueError("No valid position data found in CSV file")

    as_of, as_of_source = file_dates.file_as_of(file_datetime)
    return _store_fidelity_rows(valid_rows, user, filename, file_datetime, as_of, as_of_source)


@transaction.atomic
def ingest_fidelity_rows(rows, user: User, filename: str) -> AccountUpload:
    """Store Fidelity positions sent by the bookmarklet (#128).

    ``rows`` are mappings with the positions CSV's column names, so they go
    through the same filter and storage as ``import_fidelity_csv``. The page
    has no export date, so the holdings are as of the import (``upload``), and
    a new import replaces an earlier same-day one of the same accounts.
    """
    valid_rows = [row for row in rows if is_valid_position_row(row)]
    if not valid_rows:
        raise ValueError("No valid position data found")
    return _store_fidelity_rows(valid_rows, user, filename, 'Bookmarklet import',
                                timezone.now(), 'upload')


def _store_fidelity_rows(valid_rows, user, filename, file_datetime, as_of, as_of_source):
    """Create the upload and positions; call inside the importer's transaction."""
    # A file can hold several accounts; an identical re-export replaces the
    # earlier upload, other accounts' uploads stay.
    replaced = replace_superseded_uploads(
        user, 'fidelity',
        {clean_account_number(row.get('Account Number')) for row in valid_rows},
        as_of, as_of_source, file_datetime)
    # Create AccountUpload record
    upload = AccountUpload.objects.create(
        user=user,
        file_datetime=file_datetime,
        as_of=as_of,
        as_of_source=as_of_source,
        upload_type='fidelity',
        filename=filename,
        entry_count=len(valid_rows)
    )

    # Create AccountPosition records
    for row in valid_rows:
        AccountPosition.objects.create(
            upload=upload,
            account_number=clean_account_number(row.get('Account Number')),
            account_name=(row.get('Account Name') or '').strip(),
            symbol=normalize_symbol(row.get('Symbol') or ''),
            description=(row.get('Description') or '').strip(),
            quantity=(row.get('Quantity') or '').strip(),
            last_price=(row.get('Last Price') or '').strip(),
            last_price_change=(row.get('Last Price Change') or '').strip(),
            current_value=(row.get('Current Value') or '').strip(),
            todays_gain_loss_dollar=(row.get("Today's Gain/Loss Dollar") or '').strip(),
            todays_gain_loss_percent=(row.get("Today's Gain/Loss Percent") or '').strip(),
            total_gain_loss_dollar=(row.get('Total Gain/Loss Dollar') or '').strip(),
            total_gain_loss_percent=(row.get('Total Gain/Loss Percent') or '').strip(),
            percent_of_account=(row.get('Percent Of Account') or '').strip(),
            cost_basis_total=(row.get('Cost Basis Total') or '').strip(),
            average_cost_basis=(row.get('Average Cost Basis') or '').strip(),
            type=(row.get('Type') or '').strip(),
        )

    sync_accounts(user)
    upload.replaced_uploads = replaced  # for the import result message
    return upload


def extract_account_info_etrade(lines: list) -> tuple:
    """
    Extract account number and name from E-Trade CSV.

    E-Trade format has account info on line 3 (index 2):
    "Rollover IRA -5250",194737.20,...

    Returns tuple of (account_number, account_name)
    """
    if len(lines) < 3:
        raise ValueError("E-Trade file format is invalid: too few lines")

    # Account info is on line 3 (index 2)
    account_line = lines[2].strip()

    # Remove quotes and extract the account info
    account_info = clean_account_number(account_line.split(',')[0].strip().strip('"'))

    # Full string is both account_number and account_name
    return (account_info, account_info)


def is_cash_like_symbol(symbol: str) -> bool:
    """
    Check if a symbol represents cash/money market positions.

    These should be handled specially: quantity = value, all other fields blank.
    """
    cash_symbols = {'CASH', 'CORE', 'SPAXX', 'FDRXX', 'FCASH'}
    return symbol.upper() in cash_symbols or symbol.endswith('**')


def parse_etrade_positions(file_content: str) -> tuple:
    """
    Parse E-Trade CSV file and extract positions.

    Returns tuple of (account_number, account_name, positions_list)

    Positions list contains dicts with mapped fields.
    """
    lines = file_content.strip().split('\n')

    # Extract account info from line 3 (index 2)
    account_number, account_name = extract_account_info_etrade(lines)

    # Find the actual data header line (has "Value $" column)
    header_index = None
    for i, line in enumerate(lines):
        if 'Value $' in line and 'Symbol' in line:
            header_index = i
            break

    if header_index is None:
        raise ValueError("Could not find data header row in E-Trade file")

    # Parse CSV from header line onwards
    csv_content = '\n'.join(lines[header_index:])
    csv_file = StringIO(csv_content)
    reader = csv.DictReader(csv_file)

    positions = []
    for row in reader:
        # Stop at blank lines (check if all values are empty)
        symbol = (row.get('Symbol') or '').strip()
        if not symbol:
            break

        # Skip TOTAL row
        if symbol.upper() == 'TOTAL':
            continue

        # Skip if symbol doesn't look like a valid ticker (too many special chars)
        # This helps filter out malformed rows from the end of file
        if not all(c.isalnum() or c in '-.' for c in symbol):
            continue

        # Map E-Trade columns to our AccountPosition fields
        value = (row.get('Value $') or '').strip()

        # For cash-like symbols, quantity = value, everything else blank
        if is_cash_like_symbol(symbol):
            position = {
                'account_number': account_number,
                'account_name': account_name,
                'symbol': normalize_symbol(symbol),
                'description': '',
                'quantity': value,  # Quantity = Value for cash
                'last_price': '',
                'last_price_change': '',
                'current_value': value,
                'todays_gain_loss_dollar': '',
                'todays_gain_loss_percent': '',
                'total_gain_loss_dollar': (row.get('Total Gain $') or '').strip() if not is_cash_like_symbol(symbol) else '',
                'total_gain_loss_percent': (row.get('Total Gain %') or '').strip() if not is_cash_like_symbol(symbol) else '',
                'percent_of_account': '',
                'cost_basis_total': '',
                'average_cost_basis': '',
                'type': '',
            }
        else:
            position = {
                'account_number': account_number,
                'account_name': account_name,
                'symbol': normalize_symbol(symbol),
                'description': '',
                'quantity': (row.get('Quantity') or '').strip(),
                'last_price': (row.get('Last Price $') or '').strip(),
                'last_price_change': (row.get('Change $') or '').strip(),
                'current_value': value,
                'todays_gain_loss_dollar': (row.get('Day\'s Gain $') or '').strip(),
                'todays_gain_loss_percent': (row.get('Change %') or '').strip(),
                'total_gain_loss_dollar': (row.get('Total Gain $') or '').strip(),
                'total_gain_loss_percent': (row.get('Total Gain %') or '').strip(),
                'percent_of_account': '',
                'cost_basis_total': '',
                'average_cost_basis': (row.get('Price Paid $') or '').strip(),
                'type': '',
            }

        positions.append(position)

    return (account_number, account_name, positions)


@transaction.atomic
def import_etrade_csv(file_obj, user: User, filename: str) -> AccountUpload:
    """
    Import an E-Trade portfolio positions CSV file.

    E-Trade format:
    - Account summary on line 3
    - Headers on line 11
    - Data lines 12+ until blank line
    - Date/time on last line

    Args:
        file_obj: File object containing CSV data
        user: User who is uploading the file
        filename: Original filename of the upload

    Returns:
        AccountUpload object

    Raises:
        ValueError: If CSV format is invalid or required data is missing
    """
    # Read the file content
    try:
        content = file_obj.read()
        if isinstance(content, bytes):
            content = content.decode('utf-8-sig')
    except Exception as e:
        raise ValueError(f"Error reading file: {str(e)}")

    # Extract file datetime (supports both Fidelity and E-Trade formats)
    file_datetime = extract_file_datetime(content)

    # Parse positions
    try:
        account_number, account_name, positions = parse_etrade_positions(content)
    except Exception as e:
        raise ValueError(f"Error parsing E-Trade CSV: {str(e)}")

    if not positions:
        raise ValueError("No valid position data found in E-Trade CSV file")

    as_of, as_of_source = file_dates.file_as_of(file_datetime)
    replaced = replace_superseded_uploads(
        user, 'etrade', {p['account_number'] for p in positions},
        as_of, as_of_source, file_datetime)
    # Create AccountUpload record
    upload = AccountUpload.objects.create(
        user=user,
        file_datetime=file_datetime,
        as_of=as_of,
        as_of_source=as_of_source,
        upload_type='etrade',
        filename=filename,
        entry_count=len(positions)
    )

    # Create AccountPosition records
    for position in positions:
        AccountPosition.objects.create(
            upload=upload,
            account_number=position['account_number'],
            account_name=position['account_name'],
            symbol=position['symbol'],
            description=position['description'],
            quantity=position['quantity'],
            last_price=position['last_price'],
            last_price_change=position['last_price_change'],
            current_value=position['current_value'],
            todays_gain_loss_dollar=position['todays_gain_loss_dollar'],
            todays_gain_loss_percent=position['todays_gain_loss_percent'],
            total_gain_loss_dollar=position['total_gain_loss_dollar'],
            total_gain_loss_percent=position['total_gain_loss_percent'],
            percent_of_account=position['percent_of_account'],
            cost_basis_total=position['cost_basis_total'],
            average_cost_basis=position['average_cost_basis'],
            type=position['type'],
        )

    sync_accounts(user)
    upload.replaced_uploads = replaced  # for the import result message
    return upload


def clean_account_number(value) -> str:
    """An account number with format and control characters removed, then stripped (#188).

    Drops every Unicode format character (category Cf: zero-width space,
    joiners, bidi overrides such as U+202E, BOM), which ``str.strip()``
    keeps, and every control character (Cc), so a number made only of them
    counts as blank and none is stored or shown. Every importer uses it.
    Returns '' for anything but a string.
    """
    if not isinstance(value, str):
        return ''
    return ''.join(c for c in value if unicodedata.category(c) not in ('Cf', 'Cc')).strip()


def _parse_money(value: str):
    """Parse a money/number string into a Decimal, or None (see money.parse_amount)."""
    return parse_amount(value)


# A units-only import is valued at the fund's stored price; warn when that price
# is older than this many days (or has no recorded date).
NYSAVES_STALE_PRICE_DAYS = 7

# Ends the row error for a computed value that cannot be stored.
NYSAVES_UNSTORABLE_SUFFIX = "value is too large or invalid to store"

NYSAVES_CSV_COLUMNS = [
    "Account Number", "Account Name", "Portfolio Name",
    "Units", "Unit Price", "Current Value",
]


@transaction.atomic
def parse_nysaves_csv(file_obj, user: User, filename: str) -> dict:
    """
    Import a NYSaves 529 holdings CSV (a purpose-built format, since NYSaves has
    no export feature).

    Expected columns: Account Number, Account Name, Portfolio Name, Units,
    Unit Price (optional), Current Value (optional).

    Each "Portfolio Name" is matched case-insensitively to a VirtualFund under the
    NYSaves provider. When Unit Price is omitted, the most recent scraped unit
    price for the matched fund is used; Current Value is derived (units x price)
    when not supplied.

    Returns a dict: {upload, matched (int), unmatched (list of raw portfolio names),
    total_rows (int)}.

    Raises:
        ValueError: if the provider/catalog is missing, the file is malformed, or
        no rows match a known NYSaves fund.
    """
    try:
        content = file_obj.read()
        if isinstance(content, bytes):
            content = content.decode('utf-8-sig')
    except Exception as e:
        raise ValueError(f"Error reading file: {str(e)}")

    reader = csv.DictReader(StringIO(content))
    if not reader.fieldnames:
        raise ValueError("CSV file is empty")
    # "Account Number " in the header must still name the column.
    reader.fieldnames = [(h or '').strip() for h in reader.fieldnames]

    headers = {(h or '').strip() for h in reader.fieldnames}
    missing = [c for c in ("Account Number", "Portfolio Name", "Units") if c not in headers]
    if missing:
        raise ValueError(f"NYSaves CSV is missing required column(s): {', '.join(missing)}")

    return ingest_nysaves_rows(reader, user, filename)


@transaction.atomic
def ingest_nysaves_rows(rows, user: User, filename: str,
                        file_datetime: str = "Manual NYSaves entry") -> dict:
    """Match NYSaves holding rows to seeded VirtualFunds and persist them.

    `rows` is an iterable of mappings with the NYSaves columns (Account Number,
    Account Name, Portfolio Name, Units required; Unit Price, Current Value
    optional). Shared by the CSV importer (parse_nysaves_csv) and the bookmarklet
    import endpoint. Returns {upload, matched, unmatched, errors, total_rows};
    raises ValueError if the catalog is missing, a row has a blank Account
    Number, or nothing could be imported.
    """
    provider = FundProvider.objects.filter(slug='nysaves').first()
    if provider is None:
        raise ValueError(
            "NYSaves provider is not configured. Run migrations to seed the fund catalog."
        )

    # Case-insensitive lookup of NYSaves virtual funds by name.
    fund_by_name = {
        vf.name.strip().lower(): vf
        for vf in VirtualFund.objects.filter(provider=provider)
    }

    matched_positions = []
    unmatched = []
    errors = []
    warnings = []
    total_rows = 0
    today = timezone.localdate()

    for row in rows:
        portfolio_name = (row.get('Portfolio Name') or '').strip()
        account_number = clean_account_number(row.get('Account Number'))
        if not portfolio_name and not account_number:
            continue  # skip blank/footer rows
        total_rows += 1

        # Positions with no account number can't be told apart from another
        # blank-number import or put in a portfolio by account (#188), so the
        # whole import is refused rather than the row skipped.
        if not account_number:
            raise ValueError(
                f"No positions were imported: the {portfolio_name} row has no Account "
                "Number. Fill in the Account Number on every row and upload again."
            )

        fund = fund_by_name.get(portfolio_name.lower())
        if fund is None:
            unmatched.append(portfolio_name)
            continue

        label = f"{portfolio_name} (acct {account_number})"

        # Units are required and must be a valid number — never store a value we
        # could not parse, or it silently becomes $0 in portfolio analysis.
        units = _parse_money(row.get('Units'))
        if units is None:
            errors.append(f"{label}: missing or invalid Units")
            continue

        unit_price = _parse_money(row.get('Unit Price'))
        if unit_price is None:
            unit_price = fund.unit_price  # fall back to latest scraped price (may be None)
            if unit_price is not None and _parse_money(row.get('Current Value')) is None:
                age = (today - fund.price_as_of).days if fund.price_as_of else None
                if age is None:
                    problem = "its price has no recorded date"
                elif age < 0:
                    problem = f"its price is dated in the future ({fund.price_as_of.isoformat()})"
                elif age > NYSAVES_STALE_PRICE_DAYS:
                    problem = (f"its price is from {fund.price_as_of.isoformat()} "
                               f"({age} days old, limit {NYSAVES_STALE_PRICE_DAYS})")
                else:
                    problem = None
                if problem:
                    warnings.append(
                        f"{fund.name} (acct {account_number}) was valued at the stored "
                        f"unit price {unit_price}, but {problem}. Refresh prices or "
                        "supply Unit Price/Current Value, then re-upload."
                    )

        current_value = _parse_money(row.get('Current Value'))
        price_from_fund = False
        if current_value is None:
            if unit_price is not None:
                current_value = units * unit_price
                price_from_fund = _parse_money(row.get('Unit Price')) is None
                raw_value = str(row.get('Current Value') or '').strip()
                if raw_value:
                    warnings.append(
                        f"{fund.slug} (acct {account_number}): Current Value could not be read, so the "
                        "holding was valued at units \u00d7 price "
                        f"({units} \u00d7 {unit_price})."
                    )
            else:
                # No explicit value and no price available -> can't value this holding.
                errors.append(
                    f"{label}: no Unit Price/Current Value and no refreshed price available"
                )
                continue

        # A computed value (units x price) can reach the storage limit; reject it
        # like any other value that can't be stored, rather than saving NULL.
        if parse_amount(str(current_value)) is None:
            errors.append(f"{label}: {NYSAVES_UNSTORABLE_SUFFIX}")
            continue

        matched_positions.append({
            'fund': fund,
            'account_number': account_number,
            'account_name': (row.get('Account Name') or '').strip(),
            'quantity': str(units),
            'last_price': str(unit_price) if unit_price is not None else '',
            'current_value': str(current_value),
            # A value computed from the fund's stored price is as of that
            # price's date, not the import's (ADR-0014).
            'price_as_of': fund.price_as_of if price_from_fund else None,
        })

    if not matched_positions:
        problems = []
        if unmatched:
            problems.append("unmatched portfolio names: " + ", ".join(sorted(set(unmatched))))
        if errors:
            problems.append("; ".join(errors))
        if problems:
            raise ValueError("No positions could be imported. " + " | ".join(problems))
        raise ValueError("No valid position data found in NYSaves CSV file")

    # NYSaves has no export: the holdings are read from the live account page
    # (or typed in), so they are as of the import itself. A new import of the
    # same accounts replaces an earlier one only from the same local day.
    as_of = timezone.now()
    replaced = replace_superseded_uploads(
        user, 'nysaves', {pos['account_number'] for pos in matched_positions},
        as_of, 'upload', file_datetime)
    upload = AccountUpload.objects.create(
        user=user,
        file_datetime=file_datetime,
        as_of=as_of,
        as_of_source='upload',
        upload_type='nysaves',
        account_type='education',
        fund_provider=provider,
        filename=filename,
        entry_count=len(matched_positions),
    )

    for pos in matched_positions:
        fund = pos['fund']
        AccountPosition.objects.create(
            upload=upload,
            virtual_fund=fund,
            account_number=pos['account_number'],
            account_name=pos['account_name'],
            symbol=fund.slug,
            description=fund.name,
            quantity=pos['quantity'],
            last_price=pos['last_price'],
            current_value=pos['current_value'],
            price_as_of=pos['price_as_of'],
        )

    sync_accounts(user)
    return {
        'upload': upload,
        'matched': len(matched_positions),
        'unmatched': unmatched,
        'errors': errors,
        'warnings': warnings,
        'total_rows': total_rows,
        'replaced': replaced,
    }


def explode_virtual_fund(virtual_fund, value: Decimal, quantity: Decimal) -> list:
    """Look through a virtual-fund holding into its underlying asset categories.

    Returns a list of (AssetCategory, composition_percentage, value_portion,
    quantity_portion). Value and quantity are split pro-rata by composition
    percentage, so portions sum back to the whole holding and each portion's
    value/quantity preserves the fund's unit price.
    """
    comps = list(virtual_fund.composition.select_related('asset_category__asset_class').all())
    # Normalize to the composition's actual total, so a composition that does not
    # sum to 100% neither leaks nor invents value (the portions still add up to
    # the whole holding). Callers surface a warning via composition_warning().
    total_pct = sum((c.percentage for c in comps), Decimal('0'))
    if total_pct <= 0:
        # Empty or all-zero composition: nothing to look through. Callers fall
        # back to "Unknown" so the value is not silently lost.
        return []
    scale = Decimal('100') / total_pct
    contributions = []
    for comp in comps:
        effective_pct = comp.percentage * scale
        fraction = effective_pct / Decimal('100')
        contributions.append((
            comp.asset_category,
            effective_pct,
            value * fraction,
            quantity * fraction,
        ))
    return contributions


def _split_to_cents(total: Decimal, portions: list) -> list:
    """Split `total` into whole-cent parts proportional to `portions`.

    The portions are first scaled so they sum to `total`, then rounded with the
    largest-remainder method, so the result always sums exactly to `total`
    rounded to cents, whatever the raw portions add up to.
    """
    cent = Decimal('0.01')
    target = int((total / cent).to_integral_value(rounding=ROUND_HALF_UP))
    portion_sum = sum(portions, Decimal('0'))
    if portion_sum == 0:
        scaled = [Decimal(target) if i == 0 else Decimal(0) for i in range(len(portions))]
    else:
        scaled = [p / portion_sum * target for p in portions]
    floors = [int(x.to_integral_value(rounding=ROUND_FLOOR)) for x in scaled]
    leftover = target - sum(floors)
    order = sorted(range(len(portions)), key=lambda i: scaled[i] - floors[i], reverse=True)
    for i in order[:max(leftover, 0)]:
        floors[i] += 1
    return [Decimal(f) * cent for f in floors]


def composition_warning(virtual_fund):
    """A warning string if the fund's composition does not sum to 100%, else None."""
    total = virtual_fund.composition_total()
    if total == Decimal('100'):
        return None
    if total <= 0:
        return (
            f"{virtual_fund.name}: composition is empty or sums to 0%, so its holdings "
            "are shown as Unknown. Fix it in the fund admin."
        )
    return (
        f"{virtual_fund.name}: composition percentages sum to {total}%, not 100%. "
        "Holdings were scaled to the composition's total; fix it in the fund admin."
    )


PRICE_IMPORTED = 'imported'
PRICE_REFRESHED = 'refreshed'


class Valuation:
    """What one holding is worth now, and the price behind it (ADR-0014).

    ``value`` is None when the holding can't be valued. ``priced_as_of`` is
    the date of the price behind ``value``: the refreshed unit price's date,
    or for an imported value the holdings date (or the older stored price's
    date when the import valued the row at one, ``AccountPosition.price_as_of``).
    ``source`` is ``PRICE_REFRESHED`` or ``PRICE_IMPORTED``. ``note`` says why a newer
    price on file wasn't used, else None. ``refused`` is why, as a code
    (``REFUSED_FUTURE``, ``REFUSED_UNITS``, ``REFUSED_LIMIT``); for
    ``REFUSED_LIMIT``, ``reference``/``reference_day`` are the imported price
    and its date and ``change`` is the signed move (0.31 = 31% up).
    """

    __slots__ = ('value', 'quantity', 'price', 'priced_as_of', 'source', 'note',
                 'refused', 'reference', 'reference_day', 'change')

    def __init__(self, value, quantity, price, priced_as_of, source, note=None):
        self.value = value
        self.quantity = quantity
        self.price = price
        self.priced_as_of = priced_as_of
        self.source = source
        self.note = note
        self.refused = None
        self.reference = None
        self.reference_day = None
        self.change = None

    @property
    def refreshed(self) -> bool:
        return self.source == PRICE_REFRESHED


# A refreshed price more than this fraction above or below the price behind
# the imported value looks wrong (a feed swap, a name collision, a typo such
# as 2345 for 23.45), so the holding keeps its imported value (ADR-0014).
PRICE_CHANGE_LIMIT = Decimal('0.25')
# When the imported value is more than this many days older than the newer
# price, a move past the limit is more likely real, so the note asks for a
# re-import instead of saying the price looks wrong.
PRICE_GAP_REIMPORT_DAYS = 90

REFUSED_FUTURE = 'future'
REFUSED_UNITS = 'units'
REFUSED_LIMIT = 'limit'


def _day_text(day) -> str:
    return f"{day:%b} {day.day}, {day.year}"


def _within_accepted_price(fund, price, price_day, imported_day) -> bool:
    """True when an admin accepted a price for ``fund`` dated after the
    holdings' imported price and no later than ``price_day``, and ``price`` is
    within ``PRICE_CHANGE_LIMIT`` of it (ADR-0014)."""
    accepted, accepted_day = fund.accepted_unit_price, fund.accepted_price_as_of
    if accepted is None or accepted <= 0 or accepted_day is None:
        return False
    if not imported_day < accepted_day <= price_day:
        return False
    return abs(price / accepted - 1) <= PRICE_CHANGE_LIMIT


def value_position(position) -> Valuation:
    """Value a holding from the newest price on file (ADR-0014).

    A virtual-fund (529) holding is worth units x the fund's refreshed
    ``unit_price`` when that price's date is later than the date of the
    price behind the imported value: the position's own ``price_as_of`` when
    the import valued it at an older stored price, else the holdings date
    (the upload's ``as_of`` as a local date). Otherwise, and for every real
    ticker (Glidepath stores no ticker prices), it keeps the imported value.

    A newer price is also refused, keeping the imported value with a note,
    when it is dated after today, when the units can't be read, or when it
    is more than ``PRICE_CHANGE_LIMIT`` away from the imported price. Notes
    are added only for holdings with an imported value; one without is
    already reported as unvalued. Exact Decimal; rounding is left to the
    caller.

    An admin can accept a price past the limit (``accept_fund_price``). A
    price within the limit of the fund's accepted price is then used too, for
    holdings imported before the accepted price's date and up to the newer
    price's date; an import after it has its own price to check against.
    """
    holdings_day = file_dates.local_date(position.upload.as_of)
    imported_day = holdings_day
    if position.price_as_of is not None and position.price_as_of < holdings_day:
        imported_day = position.price_as_of
    value = position.current_value_decimal
    quantity = position.quantity_decimal
    imported = Valuation(value, quantity, position.last_price_decimal, imported_day,
                         PRICE_IMPORTED)
    fund = position.virtual_fund if position.virtual_fund_id else None
    if (fund is None or fund.unit_price is None or fund.unit_price <= 0
            or fund.price_as_of is None or fund.price_as_of <= imported_day):
        return imported

    price, price_day = fund.unit_price, fund.price_as_of

    def keep(code, reason):
        imported.refused = code
        if value is not None:
            imported.note = f"{position.account_number} · {position.symbol}: {reason}"
        return imported

    if price_day > timezone.localdate():
        return keep(REFUSED_FUTURE,
            f"the unit price {price} is dated {_day_text(price_day)}, after today, so "
            "it keeps its imported value. Check the price on the Virtual Funds page.")
    if quantity is None:
        return keep(
            REFUSED_UNITS,
            "units couldn't be read, so it keeps its imported value instead of the "
            f"{_day_text(price_day)} price.")
    # The price behind the imported value: value / units, else the file's price.
    reference = position.last_price_decimal
    if value is not None and quantity > 0:
        reference = value / quantity
    if (reference is not None and reference > 0
            and abs(price / reference - 1) > PRICE_CHANGE_LIMIT
            and not _within_accepted_price(fund, price, price_day, imported_day)):
        change = abs(price / reference - 1)
        imported.reference, imported.reference_day = reference, imported_day
        imported.change = price / reference - 1
        percent = f"{change * 100:.0f}%"
        if (price_day - imported_day).days > PRICE_GAP_REIMPORT_DAYS:
            # Over a long gap a large move can be real: the holdings are
            # simply old, so ask for a fresh import rather than blame the price.
            return keep(
                REFUSED_LIMIT,
                f"the newer {_day_text(price_day)} price {price} is {percent} from "
                f"the imported one ({reference:.4f} of {_day_text(imported_day)}); "
                "re-import to use it, or an admin can accept the price on the Virtual "
                "Funds page. It keeps its imported value until then.")
        return keep(
            REFUSED_LIMIT,
            f"price looks wrong: the {_day_text(price_day)} unit price {price} is "
            f"{percent} away from the imported price {reference:.4f} of "
            f"{_day_text(imported_day)} (limit {PRICE_CHANGE_LIMIT * 100:.0f}%), so it "
            "keeps its imported value. If the price is right, an admin can accept it "
            "on the Virtual Funds page, or re-import the holdings.")
    return Valuation(quantity * price, quantity, price, price_day, PRICE_REFRESHED)


def _current_fund_positions(fund_ids) -> list:
    """Every user's current-snapshot positions (``current_uploads``) that hold
    one of ``fund_ids``."""
    from django.db.models import Q
    accounts = {}
    for user_id, number in (AccountPosition.objects.filter(virtual_fund_id__in=fund_ids)
                            .values_list('upload__user_id', 'account_number')
                            .order_by().distinct()):
        accounts.setdefault(user_id, set()).add(number)
    where = Q()
    for user in User.objects.filter(id__in=accounts):
        for number, upload in current_uploads(user, accounts[user.id]).items():
            where |= Q(upload=upload, account_number=number)
    if not where:
        return []
    return list(AccountPosition.objects.filter(where, virtual_fund_id__in=fund_ids)
                .select_related('upload', 'virtual_fund'))


def pending_price_changes(funds) -> list:
    """The funds among ``funds`` whose current unit price some current holding
    refuses only because it is more than ``PRICE_CHANGE_LIMIT`` from the
    imported price (ADR-0014): the prices an admin may accept.

    Each entry: ``fund``, ``price``, ``price_as_of``, ``holdings`` (how many
    holdings refuse it), and ``reference``, ``reference_day``, ``change`` and
    ``percent`` (signed text such as "+31%") for the holding with the largest
    move. Ordered by fund name. Future-dated and undated prices never appear:
    they can't be accepted.
    """
    funds = {fund.pk: fund for fund in funds}
    pending = {}
    for position in _current_fund_positions(list(funds)):
        # Value against the fund as listed, so the entry shows the price the
        # caller has (and an accept form posts back).
        position.virtual_fund = funds[position.virtual_fund_id]
        valuation = value_position(position)
        if valuation.refused != REFUSED_LIMIT:
            continue
        fund = position.virtual_fund
        entry = pending.setdefault(fund.pk, {
            'fund': fund, 'price': fund.unit_price, 'price_as_of': fund.price_as_of,
            'holdings': 0, 'change': None})
        entry['holdings'] += 1
        if entry['change'] is None or abs(valuation.change) > abs(entry['change']):
            entry.update(reference=valuation.reference,
                         reference_day=valuation.reference_day,
                         change=valuation.change,
                         percent=f"{valuation.change * 100:+.0f}%")
    return sorted(pending.values(), key=lambda e: e['fund'].name)


def accept_fund_price(fund_id, price, price_as_of, now=None) -> bool:
    """Accept a virtual fund's unit price past ``PRICE_CHANGE_LIMIT`` (admin
    only; the caller checks). Accepts only when ``price`` and ``price_as_of``
    are still the fund's stored price, so a page shown before a refresh can't
    accept a price the admin never saw, and only for a dated price no later
    than today and above zero. Returns True when accepted."""
    if (price is None or price <= 0 or price_as_of is None
            or price_as_of > timezone.localdate()):
        return False
    with transaction.atomic():
        fund = VirtualFund.objects.filter(pk=fund_id).first()
        if (fund is None or fund.unit_price is None or fund.unit_price <= 0
                or fund.unit_price != price or fund.price_as_of != price_as_of):
            return False
        fund.accepted_unit_price = fund.unit_price
        fund.accepted_price_as_of = fund.price_as_of
        fund.price_accepted_at = now or timezone.now()
        fund.save(update_fields=['accepted_unit_price', 'accepted_price_as_of',
                                 'price_accepted_at'])
    return True


REVOKED = 'revoked'
REVOKE_NONE = 'none'
REVOKE_STALE = 'stale'


def revoke_fund_price(fund_id, price, price_as_of) -> str:
    """Revoke an admin's acceptance of a virtual fund's unit price (admin
    only; the caller checks), so holdings check newer prices against their
    imported prices again (ADR-0014, #199).

    Revokes only when ``price`` and ``price_as_of`` are still the fund's
    accepted price, so a page shown before another acceptance can't revoke
    one the admin never saw. Returns ``REVOKED``, ``REVOKE_NONE`` (no such
    fund, or it has no acceptance) or ``REVOKE_STALE``."""
    with transaction.atomic():
        fund = VirtualFund.objects.filter(pk=fund_id).first()
        if fund is None or fund.accepted_unit_price is None:
            return REVOKE_NONE
        if (price is None or fund.accepted_unit_price != price
                or fund.accepted_price_as_of != price_as_of):
            return REVOKE_STALE
        fund.accepted_unit_price = None
        fund.accepted_price_as_of = None
        fund.price_accepted_at = None
        fund.save(update_fields=['accepted_unit_price', 'accepted_price_as_of',
                                 'price_accepted_at'])
    return REVOKED


def resolve_position_asset_categories(position) -> list:
    """Resolve an AccountPosition to its asset-category contributions.

    Returns a list of (AssetCategory, effective_percentage, effective_value):
    - virtual-fund (529) positions explode via VirtualFundComposition
    - real-ticker positions map to their Fund.category at 100%
    - unmapped positions, and positions with no readable value, return an
      empty list (get_portfolio_analysis reports the latter as a warning)
    Values come from ``value_position`` (a refreshed 529 price when newer).
    """
    valuation = value_position(position)
    value = valuation.value
    if value is None:
        return []
    quantity = valuation.quantity or Decimal('0')

    if position.virtual_fund_id:
        return [
            (category, pct, value_portion)
            for (category, pct, value_portion, _qty) in
            explode_virtual_fund(position.virtual_fund, value, quantity)
        ]

    fund = Fund.objects.filter(ticker=position.symbol).first()
    if fund and fund.category:
        return [(fund.category, Decimal('100'), value)]
    return []


def ranks_above(a: AccountUpload, b: AccountUpload) -> bool:
    """True when snapshot ``a`` is newer than snapshot ``b`` (ADR-0012).

    Dated snapshots compare by ``as_of``, the data's own date, with upload
    time breaking ties. When either side's file date wasn't recognized, its
    ``as_of`` is only the upload time, which says nothing about how old the
    data is, so the two compare by upload time instead.
    """
    if 'unparsed' in (a.as_of_source, b.as_of_source):
        return (a.upload_datetime, str(a.pk)) > (b.upload_datetime, str(b.pk))
    return (a.as_of, a.upload_datetime, str(a.pk)) > (b.as_of, b.upload_datetime, str(b.pk))


def newest_snapshot(uploads):
    """The current snapshot among ``uploads``, or None.

    ``ranks_above`` isn't transitive when unparsed and dated uploads mix, so
    pick the newest dated snapshot (by as_of) and the newest unparsed one (by
    upload time) first; the unparsed one wins only if it was uploaded after
    the dated one.
    """
    dated = [u for u in uploads if u.as_of_source != 'unparsed']
    unparsed = [u for u in uploads if u.as_of_source == 'unparsed']
    best = None
    for upload in dated:
        if best is None or ranks_above(upload, best):
            best = upload
    best_unparsed = None
    for upload in unparsed:
        if best_unparsed is None or ranks_above(upload, best_unparsed):
            best_unparsed = upload
    if best is None:
        return best_unparsed
    if best_unparsed is not None and ranks_above(best_unparsed, best):
        return best_unparsed
    return best


def _accounts_by_upload(user, upload_type=None, account_numbers=None) -> dict:
    """{upload_id: set of account numbers} for the user's uploads, optionally
    limited to some upload type and account numbers."""
    rows = AccountPosition.objects.filter(upload__user=user)
    if upload_type:
        rows = rows.filter(upload__upload_type=upload_type)
    if account_numbers is not None:
        rows = rows.filter(account_number__in=account_numbers)
    held = {}
    for upload_id, number in (rows.values_list('upload_id', 'account_number')
                              .order_by().distinct()):
        held.setdefault(upload_id, set()).add(number)
    return held


def current_uploads(user, account_numbers, upload_type=None) -> dict:
    """{account_number: AccountUpload}: each account's current snapshot.

    The current snapshot is the newest upload holding the account by the
    file's own date (``newest_snapshot``), not by upload time, so an older
    export uploaded later never replaces a newer one (ADR-0012). Accounts no
    upload holds are left out.
    """
    wanted = set(account_numbers)
    if not wanted:
        return {}
    held = _accounts_by_upload(user, upload_type, wanted)
    uploads = AccountUpload.objects.in_bulk(list(held))
    candidates = {}
    for upload_id, upload in uploads.items():
        for number in held[upload_id]:
            candidates.setdefault(number, []).append(upload)
    return {number: newest_snapshot(found) for number, found in candidates.items()}


def missing_from_newer_exports(user, snapshots: dict, before=None) -> dict:
    """{account_number: AccountUpload} for accounts left out of a newer export.

    An account is missing when a newer upload of the same institution shares
    at least one account with the account's current snapshot but doesn't hold
    the account: the export it used to appear in no longer lists it (closed,
    rolled over, or filtered out). Sources that export one account per file
    (E-Trade, NYSaves) never share an account with a different one, so they
    never trigger this. The value is the newest such upload. ``before``
    ignores uploads with an as_of at or after it.
    """
    if not snapshots:
        return {}
    held = _accounts_by_upload(user)
    uploads = AccountUpload.objects.in_bulk(list(held))
    missing = {}
    for number, snapshot in snapshots.items():
        siblings = held.get(snapshot.pk, set()) - {number}
        if not siblings:
            continue
        newer = [
            u for u in uploads.values()
            if u.upload_type == snapshot.upload_type and u.pk != snapshot.pk
            and number not in held[u.pk] and held[u.pk] & siblings
            and (before is None or u.as_of < before)
            and ranks_above(u, snapshot)
        ]
        if newer:
            missing[number] = newest_snapshot(newer)
    return missing


def sync_accounts(user) -> None:
    """Create or update the user's Account rows from their uploads.

    Call after anything that adds or removes uploads. Name, institution,
    account type and ``last_as_of`` follow the current snapshot; tax type and
    beneficiary are set only when the account is first seen, so later edits
    stick. An account no upload holds any more keeps its row with
    ``last_as_of`` cleared.
    """
    numbers = (AccountPosition.objects.filter(upload__user=user)
               .values_list('account_number', flat=True).order_by().distinct())
    current = current_uploads(user, numbers)
    existing = {a.account_number: a for a in Account.objects.filter(user=user)}
    for number, upload in current.items():
        position = upload.positions.filter(account_number=number).first()
        name = position.account_name if position else ''
        account = existing.pop(number, None)
        if account is None:
            account = Account(user=user, account_number=number)
            if upload.upload_type == 'nysaves':
                # NYSaves accounts are 529s, and their account name is the
                # beneficiary's name (the bookmarklet reads it from the page).
                account.tax_type = '529'
                account.beneficiary = name
        account.name = name
        account.institution = upload.upload_type
        account.account_type = upload.account_type
        account.last_as_of = upload.as_of
        account.save()
    for account in existing.values():
        if account.last_as_of is not None:
            account.last_as_of = None
            account.save(update_fields=['last_as_of', 'updated_at'])


class Membership:
    """Which holdings a portfolio takes (#113).

    ``whole``: account numbers included whole, so every position in the
    account's current snapshot counts, including ones bought later
    (PortfolioAccount). ``symbols``: {account_number: set of symbols} for
    accounts included symbol by symbol (PortfolioItem). An account is in one
    or the other, never both: a whole-account membership covers any symbol
    rows the account still has.
    """

    def __init__(self, whole=(), symbols=None):
        self.whole = set(whole)
        self.symbols = {acct: set(syms) for acct, syms in (symbols or {}).items()
                        if acct not in self.whole}

    @property
    def accounts(self) -> set:
        return self.whole | set(self.symbols)

    def includes(self, account_number, symbol) -> bool:
        return (account_number in self.whole
                or symbol in self.symbols.get(account_number, ()))

    def __bool__(self) -> bool:
        return bool(self.whole or self.symbols)


def portfolio_membership(portfolio: Portfolio) -> Membership:
    """The portfolio's members. Whole-account rows whose account belongs to
    someone else are ignored, so a stray row can never pull in another user's
    holdings."""
    from .models import PortfolioAccount
    whole = (PortfolioAccount.objects
             .filter(portfolio=portfolio, account__user_id=portfolio.user_id)
             .values_list('account__account_number', flat=True))
    symbols = {}
    for number, symbol in portfolio.items.values_list('account_number', 'symbol'):
        symbols.setdefault(number, set()).add(symbol)
    return Membership(whole, symbols)


def member_holdings(portfolio: Portfolio, upload_type=None, membership=None) -> dict:
    """The positions a portfolio holds now.

    Returns ``membership``, ``snapshots`` ({account_number: current
    AccountUpload}, see ``current_uploads``), ``included`` (member positions
    in those snapshots, ordered by account and symbol) and ``excluded``
    (positions in a symbol-level member account's snapshot that the
    portfolio leaves out, pending activity aside). Whole-account members
    never exclude anything: a holding bought later is included as soon as a
    snapshot lists it.
    """
    from django.db.models import Q
    membership = membership if membership is not None else portfolio_membership(portfolio)
    snapshots = current_uploads(portfolio.user, membership.accounts, upload_type)
    included, excluded = [], []
    if snapshots:
        where = Q()
        for number, upload in snapshots.items():
            where |= Q(upload=upload, account_number=number)
        positions = (AccountPosition.objects.filter(where)
                     .select_related('virtual_fund__provider', 'upload')
                     .order_by('account_number', 'symbol', 'id'))
        for position in positions:
            if membership.includes(position.account_number, position.symbol):
                included.append(position)
            elif not is_pending_activity_symbol(position.symbol):
                excluded.append(position)
    return {'membership': membership, 'snapshots': snapshots,
            'included': included, 'excluded': excluded}


def member_pairs(portfolio: Portfolio) -> set:
    """{(account_number, symbol)} the portfolio covers: every symbol-level
    member, plus each whole-account member's current holdings."""
    holdings = member_holdings(portfolio)
    pairs = {(acct, sym) for acct, syms in holdings['membership'].symbols.items()
             for sym in syms}
    pairs |= {(p.account_number, p.symbol) for p in holdings['included']}
    return pairs


def uncovered_holdings(portfolio: Portfolio, excluded: list) -> list:
    """The excluded positions no other portfolio of the owner includes.

    A holding left out of this portfolio but kept in another one was split
    off on purpose; one in no portfolio at all (often a fund bought after the
    portfolio was set up) is money nothing tracks. Each entry is
    {'account_number', 'ticker', 'value'}; value is the Decimal current value
    or None when unvalued (``value_position``).
    """
    if not excluded:
        return []
    from .models import PortfolioAccount, PortfolioItem
    others_whole = set(
        PortfolioAccount.objects
        .filter(portfolio__user_id=portfolio.user_id, account__user_id=portfolio.user_id)
        .exclude(portfolio=portfolio)
        .values_list('account__account_number', flat=True))
    others_pairs = set(
        PortfolioItem.objects.filter(portfolio__user_id=portfolio.user_id)
        .exclude(portfolio=portfolio)
        .values_list('account_number', 'symbol'))
    return [
        {'account_number': p.account_number, 'ticker': p.symbol,
         'value': value_position(p).value}
        for p in excluded
        if p.account_number not in others_whole
        and (p.account_number, p.symbol) not in others_pairs
    ]


def excluded_warning(uncovered: list):
    """One warning line for holdings in a member account that no portfolio
    includes, or None."""
    if not uncovered:
        return None
    shown = []
    for item in uncovered[:UNVALUED_LIST_LIMIT]:
        value = item['value']
        amount = f"${value:,.2f}" if value is not None else "no value"
        shown.append(f"{item['account_number']} · {item['ticker']} ({amount})")
    listed = '; '.join(shown)
    if len(uncovered) > UNVALUED_LIST_LIMIT:
        listed += f"; and {len(uncovered) - UNVALUED_LIST_LIMIT} more"
    return (
        f"{len(uncovered)} holding(s) in this portfolio's accounts are in no "
        f"portfolio and are left out of its totals and drift: {listed}. "
        "Edit the portfolio to add them, or include the whole account so "
        "holdings bought later count automatically."
    )


def holdings_as_of(account_numbers, uploads: dict, missing: dict | None = None,
                   now=None) -> list:
    """Per-account as-of rows for display: account_number, institution,
    as_of (None when no upload holds the account), source, age_days, stale,
    unparsed, missing_from (the newer export that left the account out,
    see ``missing_from_newer_exports``), and priced_as_of / priced_partly
    (filled by ``analyze_portfolio``: the oldest refreshed price date used in
    the account, and whether other holdings there kept imported values)."""
    now = now or timezone.now()
    missing = missing or {}
    rows = []
    for number in sorted(set(account_numbers)):
        upload = uploads.get(number)
        as_of = upload.as_of if upload else None
        rows.append({
            'account_number': number,
            'institution': upload.upload_type if upload else None,
            'as_of': as_of,
            'source': upload.as_of_source if upload else None,
            'age_days': file_dates.age_days(as_of, now),
            'stale': file_dates.is_stale(as_of, now),
            'unparsed': bool(upload) and upload.as_of_source == 'unparsed',
            'missing_from': missing.get(number),
            'priced_as_of': None,
            'priced_partly': False,
        })
    return rows


def missing_note(upload) -> str:
    """'not in the newest Fidelity export of Nov 10, 2025' for display."""
    day = file_dates.local_date(upload.as_of)
    return (f"not in the newest {upload.get_upload_type_display()} export of "
            f"{day:%b} {day.day}, {day.year}")


def _with_prices(rows: list, priced_by_account: dict) -> list:
    """Fill each holdings_as_of row's priced_as_of and priced_partly from
    {account_number: {'refreshed': [price dates], 'imported': count}}."""
    for row in rows:
        sources = priced_by_account.get(row['account_number'])
        if sources and sources['refreshed']:
            row['priced_as_of'] = min(sources['refreshed'])
            row['priced_partly'] = sources['imported'] > 0
    return rows


def _as_of_summary(rows: list) -> dict:
    """The analysis keys that describe how current the holdings are. ``as_of``
    is the OLDEST current snapshot: a total is only as fresh as its stalest
    part. ``priced_as_of`` is the oldest refreshed price date in any account
    (None when every value is as imported, ADR-0014); ``priced_partly`` is
    True when some holdings kept imported values alongside it."""
    dated = [r['as_of'] for r in rows if r['as_of'] is not None]
    priced = [r['priced_as_of'] for r in rows if r.get('priced_as_of') is not None]
    return {
        'holdings_as_of': rows,
        'as_of': min(dated) if dated else None,
        'priced_as_of': min(priced) if priced else None,
        'priced_partly': bool(priced) and any(
            r.get('priced_as_of') is None or r.get('priced_partly')
            for r in rows if r['as_of'] is not None),
        'as_of_stale': any(r['stale'] for r in rows),
        'as_of_missing': any(r['missing_from'] for r in rows),
        'stale_after_days': file_dates.STALE_AFTER_DAYS,
    }


CENT = Decimal('0.01')
# Unvalued holdings listed by name in the warning before "and N more".
UNVALUED_LIST_LIMIT = 10


def _cents(amount: Decimal) -> Decimal:
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def describe_unvalued(unvalued: list) -> str:
    """List unvalued holdings as "ACCT · SYMBOL (value "--")", capped at
    UNVALUED_LIST_LIMIT entries."""
    shown = []
    for item in unvalued[:UNVALUED_LIST_LIMIT]:
        text = (item['text'] or '').strip()
        detail = f'value "{text}"' if text else 'no value'
        shown.append(f"{item['account_number']} · {item['ticker']} ({detail})")
    listed = '; '.join(shown)
    if len(unvalued) > UNVALUED_LIST_LIMIT:
        listed += f"; and {len(unvalued) - UNVALUED_LIST_LIMIT} more"
    return listed


def unvalued_warning(unvalued: list):
    """One warning line for holdings whose value is blank or not a number."""
    if not unvalued:
        return None
    return (
        f"{len(unvalued)} holding(s) could not be valued and are left out of every "
        f"total, allocation, and projection: {describe_unvalued(unvalued)}. "
        "Upload a newer file that has a value for each holding."
    )


def float_payload(value):
    """Copy an analysis structure with every Decimal turned into a float.

    The analysis is computed in Decimal (analyze_portfolio). This is the one
    place it becomes float, for the consumers that need plain numbers: the
    Chart.js payloads the templates emit with |json_script, and the Monte Carlo
    simulation (via Portfolio.get_balance_info).
    """
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: float_payload(v) for k, v in value.items()}
    if isinstance(value, list):
        return [float_payload(v) for v in value]
    return value


def get_portfolio_analysis(portfolio: Portfolio) -> dict:
    """analyze_portfolio() with money and percentages as floats (float_payload)."""
    return float_payload(analyze_portfolio(portfolio))


def analyze_portfolio(portfolio: Portfolio) -> dict:
    """
    Analyze a portfolio and generate breakdown data for charts and tables.

    All money and percentages are Decimal; get_portfolio_analysis() is the
    float version for charts and templates.

    Returns a dict with:
    - class_breakdown: Class-level allocation (current)
    - category_breakdown: Category-level allocation (current)
    - target_class_breakdown: Target class allocation from glidepath rule
    - target_category_breakdown: Target category allocation from glidepath rule
    - category_details: Detailed breakdown by category with symbols and subtotals
    - total_value: Total portfolio value
    - unvalued: holdings whose stored value is blank or not a number; they
      are left out of every total and reported in warnings

    Each holding is valued by ``value_position`` (ADR-0014): a 529 holding at
    a refreshed unit price newer than its holdings date, else as imported.
    Symbol rows carry ``priced_as_of`` and ``price_source``; ``priced_as_of``
    at the top level and in ``holdings_as_of`` rows is the oldest refreshed
    price date used (None when every value is as imported).
    """
    from datetime import datetime

    # The portfolio's members (whole accounts and single symbols) resolved
    # against each account's current snapshot (#113, ADR-0012).
    membership = portfolio_membership(portfolio)
    if not membership:
        return {
            'class_breakdown': {},
            'category_breakdown': {},
            'ticker_breakdown': {},
            'category_details': [],
            'total_value': Decimal('0.00'),
            'pending_activity': [],
            'pending_total': Decimal('0'),
            'unmapped_negative': [],
            'unmapped_negative_total': Decimal('0'),
            'invested_total': Decimal('0'),
            'unvalued': [],
            'unmapped': [],
            'excluded_holdings': [],
            'price_notes': [],
            'warnings': [],
            # Keys the full return has, so callers can read them either way.
            'target_class_breakdown': {},
            'target_category_breakdown': {},
            'current_year': current_calendar_year(),
            'year_born': portfolio.year_born,
            'retirement_age': portfolio.retirement_age,
            'years_to_retirement': None,
            'retirement_status': None,
            'account_type': portfolio.account_type,
            'years_to_enrollment': portfolio.years_to_enrollment,
            'enrollment_age': portfolio.enrollment_age,
            'enrollment_status': None,
            **_as_of_summary([]),
        }

    holdings = member_holdings(portfolio, membership=membership)
    portfolio_accounts = membership.accounts
    latest_uploads = holdings['snapshots']

    # Aggregate positions by (account_number, symbol) to track per-account holdings
    # Key: (account_number, symbol) -> Dict with value and quantity
    symbol_account_data = {}  # (account_number, symbol) -> {'value': Decimal, 'quantity': Decimal}
    # Fidelity "Pending activity" rows are not holdings: keep them out of the
    # allocation and rebalance math, but report them so the UI can show them.
    pending_activity = []
    # Rows whose value was blank or unreadable at import (NULL Decimal): not
    # counted as $0, but reported.
    unvalued = []
    # Valued holdings per account by price source, for the "priced as of"
    # display (ADR-0014), and notes on newer prices that couldn't be used.
    priced_by_account = {}
    price_notes = []
    for position in holdings['included']:
        account_number, symbol = position.account_number, position.symbol
        # A 529 holding is revalued at a refreshed unit price newer than its
        # holdings date; everything else keeps the imported value (ADR-0014).
        valuation = value_position(position)
        if valuation.note:
            price_notes.append(valuation.note)
        current_value = valuation.value
        if current_value is None:
            unvalued.append({
                'account_number': account_number,
                'ticker': symbol,
                'text': position.current_value or '',
            })
            continue
        quantity = valuation.quantity or Decimal('0')

        if is_pending_activity_symbol(symbol):
            pending_activity.append({
                'account_number': account_number,
                'ticker': symbol,
                'value': current_value,
            })
            continue

        sources = priced_by_account.setdefault(account_number, {'refreshed': [], 'imported': 0})
        if valuation.refreshed:
            sources['refreshed'].append(valuation.priced_as_of)
        else:
            sources['imported'] += 1

        # Store per-account data
        key = (account_number, symbol)
        entry = symbol_account_data.setdefault(
            key, {'value': Decimal('0'), 'quantity': Decimal('0'), 'virtual_fund': None,
                  'priced_as_of': None, 'price_source': None}
        )
        entry['value'] += current_value
        entry['quantity'] += quantity
        # One row per (account, symbol) in practice; if several, show the
        # oldest price date, and "refreshed" only when every part is.
        if entry['priced_as_of'] is None or valuation.priced_as_of < entry['priced_as_of']:
            entry['priced_as_of'] = valuation.priced_as_of
        if entry['price_source'] in (None, valuation.source):
            entry['price_source'] = valuation.source
        else:
            entry['price_source'] = PRICE_IMPORTED
        if position.virtual_fund_id:
            entry['virtual_fund'] = position.virtual_fund

    # Holdings in a member account that this portfolio leaves out and no
    # other portfolio includes: warned about, never counted.
    excluded = uncovered_holdings(portfolio, holdings['excluded'])

    warnings = list(price_notes)
    warned_funds = set()
    unvalued_message = unvalued_warning(unvalued)
    if unvalued_message:
        warnings.append(unvalued_message)
    excluded_message = excluded_warning(excluded)
    if excluded_message:
        warnings.append(excluded_message)

    # Build breakdowns by looking up fund information
    class_breakdown = {}  # class_name -> total value
    category_breakdown = {}  # class_name:category_name -> total value
    ticker_breakdown = {}  # ticker -> total value
    category_details = {}  # class_name:category_name -> {'total': value, 'symbols': [...]}
    # Negative positions with no asset category (margin debit, cash owed): like
    # pending activity they count in the account total but not in the
    # allocation base, so they never skew the shares or turn into a "buy".
    unmapped_negative = []
    # Holdings with no asset category, put in the "Other"/"Unknown" fallback
    # buckets below (not the real "Other" asset class).
    unmapped = []

    for (account_number, symbol), account_data in symbol_account_data.items():
        # Round each holding to whole cents once, so the parts shown and the
        # total are built from the same figure.
        value = _cents(account_data['value'])
        quantity = account_data['quantity']
        price_info = {'priced_as_of': account_data['priced_as_of'],
                      'price_source': account_data['price_source']}

        # Update total value tracking for ticker
        if symbol not in ticker_breakdown:
            ticker_breakdown[symbol] = Decimal('0')
        ticker_breakdown[symbol] += value

        # Virtual-fund (e.g. 529) positions look through to multiple categories.
        virtual_fund = account_data.get('virtual_fund')
        if virtual_fund is not None:
            if virtual_fund.pk not in warned_funds:
                warned_funds.add(virtual_fund.pk)
                comp_warning = composition_warning(virtual_fund)
                if comp_warning:
                    warnings.append(comp_warning)
            contributions = explode_virtual_fund(virtual_fund, value, quantity)
            if contributions:
                # Whole-cent portions that sum exactly to the holding's value, so
                # category subtotals add up to the total (no cent leaks).
                cent_values = _split_to_cents(value, [c[2] for c in contributions])
                for (category, _comp_pct, _raw_value, portion_qty), portion_value in zip(
                        contributions, cent_values):
                    asset_class = category.asset_class
                    category_key = f"{asset_class.name}:{category.name}"
                    class_breakdown[asset_class.name] = (
                        class_breakdown.get(asset_class.name, Decimal('0')) + portion_value
                    )
                    category_breakdown[category_key] = (
                        category_breakdown.get(category_key, Decimal('0')) + portion_value
                    )
                    details = category_details.setdefault(category_key, {
                        'asset_class': asset_class.name,
                        'category_name': category.name,
                        'total': Decimal('0'),
                        'symbols': [],
                    })
                    details['total'] += portion_value
                    details['symbols'].append({
                        'account_number': account_number,
                        'ticker': symbol,
                        'value': portion_value,
                        'quantity': portion_qty,
                        'fund_name': virtual_fund.name,
                        'preference': None,
                        'is_recommended': False,
                        # Plan product, not a ticker — the UI renders these by
                        # fund name and skips ticker-recommendation styling.
                        'is_virtual': True,
                        **price_info,
                    })
                continue
            # A virtual fund with no composition rows falls through to "Unknown" below.

        # Look up fund to get class and category
        fund = Fund.objects.filter(ticker=symbol).first()

        if value < 0 and not (fund and fund.category):
            ticker_breakdown[symbol] -= value  # not part of the invested total
            unmapped_negative.append({
                'account_number': account_number,
                'ticker': symbol,
                'value': value,
                'category': 'Other' if fund else 'Unknown',
            })
            continue

        if fund and fund.category:
            # Fund exists with a category assigned
            category = fund.category
            asset_class = category.asset_class

            # Create composite key: AssetClass:Category (e.g., "Stocks:International Market")
            category_key = f"{asset_class.name}:{category.name}"

            # Track class breakdown
            if asset_class.name not in class_breakdown:
                class_breakdown[asset_class.name] = Decimal('0')
            class_breakdown[asset_class.name] += value

            # Track category breakdown (using composite key to distinguish same-named categories)
            if category_key not in category_breakdown:
                category_breakdown[category_key] = Decimal('0')
            category_breakdown[category_key] += value

            # Track category details (using composite key to distinguish same-named categories)
            if category_key not in category_details:
                category_details[category_key] = {
                    'asset_class': asset_class.name,
                    'category_name': category.name,  # Store original category name separately
                    'total': Decimal('0'),
                    'symbols': []  # Changed to list for per-account entries
                }
            category_details[category_key]['total'] += value
            category_details[category_key]['symbols'].append({
                'account_number': account_number,
                'ticker': symbol,
                'value': value,
                'quantity': quantity,
                'fund_name': fund.name if fund else None,
                'preference': fund.preference if fund else None,
                'is_recommended': fund.is_recommended() if fund else False,
                **price_info,
            })
        elif fund:
            # Fund exists but has no category assigned - treat as "Other"
            unmapped.append({'account_number': account_number, 'ticker': symbol})
            category_key = 'Other'
            if category_key not in category_details:
                category_details[category_key] = {
                    'asset_class': 'Other',
                    'category_name': 'Other',
                    'total': Decimal('0'),
                    'symbols': []  # Changed to list for per-account entries
                }
            category_details[category_key]['total'] += value
            category_details[category_key]['symbols'].append({
                'account_number': account_number,
                'ticker': symbol,
                'value': value,
                'quantity': quantity,
                'fund_name': fund.name,
                'preference': fund.preference,
                'is_recommended': fund.is_recommended(),
                **price_info,
            })
            if 'Other' not in class_breakdown:
                class_breakdown['Other'] = Decimal('0')
            class_breakdown['Other'] += value
            if 'Other' not in category_breakdown:
                category_breakdown['Other'] = Decimal('0')
            category_breakdown['Other'] += value
        else:
            # Fund does not exist in database - treat as "Unknown"
            unmapped.append({'account_number': account_number, 'ticker': symbol})
            category_key = 'Unknown'
            if category_key not in category_details:
                category_details[category_key] = {
                    'asset_class': 'Unknown',
                    'category_name': 'Unknown',
                    'total': Decimal('0'),
                    'symbols': []  # Changed to list for per-account entries
                }
            category_details[category_key]['total'] += value
            category_details[category_key]['symbols'].append({
                'account_number': account_number,
                'ticker': symbol,
                'value': value,
                'quantity': quantity,
                'fund_name': None,
                'preference': None,
                'is_recommended': False,
                **price_info,
            })
            if 'Unknown' not in class_breakdown:
                class_breakdown['Unknown'] = Decimal('0')
            class_breakdown['Unknown'] += value
            if 'Unknown' not in category_breakdown:
                category_breakdown['Unknown'] = Decimal('0')
            category_breakdown['Unknown'] += value

    # Calculate total value
    # `invested_total` (no pending activity, no unmapped negative positions) is
    # the base for allocation percentages and rebalancing; `total_value` also
    # includes both so it matches the brokerage's account total.
    invested_total = sum(ticker_breakdown.values(), Decimal('0'))
    pending_total = sum((p['value'] for p in pending_activity), Decimal('0'))
    unmapped_negative_total = sum((p['value'] for p in unmapped_negative), Decimal('0'))
    total_value = invested_total + pending_total + unmapped_negative_total

    # Calculate target allocations from glidepath rule if available
    # Do this BEFORE formatting so we can add missing categories
    current_year = current_calendar_year()

    target_class_breakdown = {}
    target_category_breakdown = {}
    years_to_retirement = None
    matching_rule = None

    # Resolve the rule time-window value. Education and retirement now share one
    # convention: the band's offset is "years from the milestone" (negative =
    # before it, 0 = the milestone, positive = after it), so both derive the
    # window the same way -- current_year - year_born - age. Retirement keys on
    # retirement_age; education keys on enrollment_age (college start).
    time_window = None
    if portfolio.ruleset and portfolio.year_born:
        if portfolio.account_type == 'education':
            if portfolio.enrollment_age is not None:
                time_window = current_year - portfolio.year_born - portfolio.enrollment_age
        elif portfolio.retirement_age:
            # Negative value = before retirement, Positive = after retirement
            years_to_retirement = current_year - portfolio.year_born - portfolio.retirement_age
            time_window = years_to_retirement

    if portfolio.ruleset and time_window is not None:
        # Find the glidepath rule whose band contains the time-window value
        from .models import GlidepathRule
        matching_rule = GlidepathRule.objects.filter(
            ruleset=portfolio.ruleset,
            gt_retire_age__lte=time_window,
            lt_retire_age__gt=time_window
        ).first()

        if matching_rule:
            # Get class allocations
            for class_alloc in matching_rule.class_allocations.all():
                target_class_breakdown[class_alloc.asset_class.name] = class_alloc.percentage

            # Get category allocations
            for cat_alloc in matching_rule.category_allocations.all():
                # Use composite key to distinguish categories with same name in different asset classes
                category_key = f"{cat_alloc.asset_category.asset_class.name}:{cat_alloc.asset_category.name}"
                target_category_breakdown[category_key] = cat_alloc.percentage

                # Ensure all categories from glidepath rule are in category_details
                # even if they have no actual holdings
                if category_key not in category_details:
                    category_details[category_key] = {
                        'asset_class': cat_alloc.asset_category.asset_class.name,
                        'category_name': cat_alloc.asset_category.name,
                        'total': Decimal('0'),
                        'symbols': []  # Changed to list for per-account entries
                    }

    # Now format ALL category details for template (including newly added empty categories)
    formatted_category_details = []
    for category_key in sorted(category_details.keys()):
        details = category_details[category_key]
        subtotal = _cents(details['total'])

        # Calculate current percentage (always, even without glidepath rule)
        current_pct = (
            (subtotal / invested_total * 100).quantize(CENT, rounding=ROUND_HALF_UP)
            if invested_total > 0 else Decimal('0')
        )

        symbols = []
        for symbol_data in sorted(details['symbols'],
                                  key=lambda x: (x.get('account_number', ''), x.get('ticker', ''))):
            symbol_value = _cents(symbol_data.get('value', Decimal('0')))
            symbol_quantity = symbol_data.get('quantity', Decimal('0'))
            symbols.append({
                'account_number': symbol_data.get('account_number'),
                'ticker': symbol_data.get('ticker'),
                'value': symbol_value,
                'quantity': symbol_quantity,
                'price': (_cents(symbol_value / symbol_quantity)
                          if symbol_quantity > 0 else Decimal('0')),
                'fund_name': symbol_data.get('fund_name'),
                'preference': symbol_data.get('preference'),
                'is_recommended': symbol_data.get('is_recommended', False),
                'is_virtual': symbol_data.get('is_virtual', False),
                'priced_as_of': symbol_data.get('priced_as_of'),
                'price_source': symbol_data.get('price_source'),
            })

        formatted_category_details.append({
            'category': details.get('category_name', category_key),  # Use category_name for display
            'asset_class': details['asset_class'],
            'subtotal': subtotal,
            'current_pct': current_pct,  # Always include current percentage
            'symbols': symbols,
        })

    # Add target and difference information to category details if we have a matching rule
    if matching_rule:
        for category_item in formatted_category_details:
            # Use composite key to look up target percentage
            category_key = f"{category_item['asset_class']}:{category_item['category']}"
            target_pct = target_category_breakdown.get(category_key, Decimal('0'))
            target_dollar = (invested_total * target_pct / 100) if target_pct > 0 else Decimal('0')

            category_item['target_pct'] = _cents(target_pct)
            # current_pct is already calculated above, no need to recalculate
            category_item['target_dollar'] = _cents(target_dollar)
            # Positive = under target, negative = over target
            category_item['difference'] = _cents(target_dollar - category_item['subtotal'])

    # Calculate retirement status display text
    retirement_status = None
    if years_to_retirement is not None:
        if years_to_retirement < 0:
            retirement_status = f"{abs(years_to_retirement)} years until retirement"
        elif years_to_retirement == 0:
            retirement_status = "Retirement this year!"
        else:
            retirement_status = f"{years_to_retirement} years past retirement"

    # Education analogue of retirement_status, keyed on years to enrollment.
    yte = portfolio.years_to_enrollment
    enrollment_status = None
    if yte is not None:
        if yte > 0:
            enrollment_status = f"{yte} years to enrollment"
        elif yte == 0:
            enrollment_status = "Enrolling this year!"
        else:
            enrollment_status = f"{abs(yte)} years into college"


    return {
        'class_breakdown': class_breakdown,
        'category_breakdown': category_breakdown,
        'target_class_breakdown': target_class_breakdown,
        'target_category_breakdown': target_category_breakdown,
        'category_details': formatted_category_details,
        'warnings': warnings,
        'total_value': total_value,
        'invested_total': invested_total,
        'pending_total': pending_total,
        'unmapped_negative_total': unmapped_negative_total,
        'current_year': current_year,
        'year_born': portfolio.year_born,
        'retirement_age': portfolio.retirement_age,
        'years_to_retirement': years_to_retirement,
        'retirement_status': retirement_status,
        'account_type': portfolio.account_type,
        # Note: positive = enrollment still ahead — the OPPOSITE sign of
        # years_to_retirement above (negative = before retirement).
        'years_to_enrollment': portfolio.years_to_enrollment,
        'enrollment_age': portfolio.enrollment_age,
        'enrollment_status': enrollment_status,
        'pending_activity': pending_activity,
        'unmapped_negative': unmapped_negative,
        **_as_of_summary(_with_prices(holdings_as_of(
            portfolio_accounts, latest_uploads,
            missing_from_newer_exports(portfolio.user, latest_uploads)), priced_by_account)),
        'unvalued': unvalued,
        'unmapped': unmapped,
        'excluded_holdings': excluded,
        # Newer prices not used, and why (also in warnings), ADR-0014.
        'price_notes': price_notes,
    }


def _education_provider_ids(portfolio: Portfolio) -> set:
    """FundProviders backing the portfolio's virtual-fund holdings.

    Empty when the portfolio has no mapped 529 positions yet (in that case
    there is also no sell cash, so no buy recommendations are generated).
    """
    return {
        position.virtual_fund.provider_id
        for position in member_holdings(portfolio)['included']
        if position.virtual_fund_id is not None
    }


def _recommended_funds_for_category(portfolio: Portfolio, asset_class_name: str,
                                    category_name: str, provider_ids: set | None = None) -> list:
    """Funds to suggest for buying into a category.

    Retirement portfolios trade real tickers, so suggest Funds ranked 1-10.
    Education (529) portfolios can only exchange within the plan's own
    products, so suggest active VirtualFunds FROM THE PORTFOLIO'S OWN
    PROVIDER(S) whose composition includes the category — manual per-category
    preference first, then the funds most concentrated in that category.
    composition_pct is surfaced so the UI can show that a blended fund moves
    other categories too.
    """
    from .models import AssetCategory, VirtualFundComposition

    if portfolio.account_type == 'education':
        compositions = (
            VirtualFundComposition.objects
            .filter(
                asset_category__asset_class__name=asset_class_name,
                asset_category__name=category_name,
                virtual_fund__is_active=True,
                # 0% rows exist only to make compositions sum to 100; a fund
                # with no exposure to the category is never a way to buy it.
                percentage__gt=0,
            )
            .select_related('virtual_fund')
        )
        if provider_ids:
            compositions = compositions.filter(virtual_fund__provider_id__in=provider_ids)
        ranked = sorted(
            compositions,
            key=lambda c: (
                c.preference if c.preference is not None else 256,
                -c.percentage,
            ),
        )
        # Every manually-ranked fund is shown (an admin rank is a promise);
        # unranked funds top the list up to 4 by concentration.
        manually_ranked = [c for c in ranked if c.preference is not None]
        unranked = [c for c in ranked if c.preference is None]
        selected = manually_ranked + unranked[:max(0, 4 - len(manually_ranked))]
        return [
            {
                'ticker': None,
                'fund_name': comp.virtual_fund.name,
                'preference': comp.preference,
                'is_recommended': True,
                'is_virtual': True,
                'composition_pct': float(comp.percentage),
            }
            for comp in selected
        ]

    asset_category = AssetCategory.objects.filter(
        asset_class__name=asset_class_name,
        name=category_name,
    ).prefetch_related('funds').first()
    if not asset_category:
        return []
    return [
        {
            'ticker': fund.ticker,
            'fund_name': fund.name,
            'preference': fund.preference,
            'is_recommended': True,
        }
        for fund in asset_category.funds.filter(
            preference__gte=1, preference__lte=10
        ).order_by('preference')
    ]


def _dec(amount) -> Decimal:
    """An analysis number as Decimal (floats go through str, so 0.1 stays 0.1)."""
    return amount if isinstance(amount, Decimal) else Decimal(str(amount))


def _to_cents(amount) -> int:
    """Dollar amount (float or Decimal) -> whole cents, rounded half-up."""
    return int(Decimal(str(amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) * 100)


def _from_cents(cents: int) -> float:
    """Whole cents -> dollars as a float with exactly two decimal places."""
    return float(Decimal(cents) / 100)


def _plan_sell(category_details: list, category_name: str, asset_class_name: str,
               amount_cents: int):
    """Allocate a sell of up to `amount_cents` across accounts, largest balance first.

    Only accounts with a positive balance in the category are sold from, and no
    account is asked for more than it holds. Returns
    (allocations, funds, sold_cents): `sold_cents` is the sum of the allocations
    shown, which can be less than `amount_cents` when holdings run out.
    """
    account_holdings = {}  # account_number -> value in cents
    funds = []
    for cat_detail in category_details:
        if cat_detail['category'] == category_name and cat_detail['asset_class'] == asset_class_name:
            symbols = cat_detail.get('symbols', [])
            for symbol_item in symbols:
                acct = symbol_item.get('account_number')
                account_holdings[acct] = (
                    account_holdings.get(acct, 0) + _to_cents(symbol_item.get('value', 0)))
            # Worst fund (highest preference number) first
            funds = sorted(
                symbols,
                key=lambda x: x.get('preference') if x.get('preference') is not None else 256,
                reverse=True)
            break

    allocations = []
    remaining = amount_cents
    for account_number, balance in sorted(account_holdings.items(), key=lambda x: x[1], reverse=True):
        if remaining <= 0 or balance <= 0:
            break
        sell_from_account = min(remaining, balance)
        allocations.append({'account_number': account_number, 'amount': sell_from_account})
        remaining -= sell_from_account
    if remaining > 0:
        logger.warning(
            "Rebalance sell of %s:%s capped by holdings: requested %d cents, sold %d",
            asset_class_name, category_name, amount_cents, amount_cents - remaining)
    return allocations, funds, amount_cents - remaining


def calculate_rebalance_recommendations(portfolio: Portfolio, tolerance,
                                        analysis: dict | None = None) -> dict:
    """
    Calculate rebalance recommendations based on tolerance threshold with account-aware allocation.

    For Sells: Identifies which accounts to sell from (largest balance first) until target is met
    For Buys: After sells are determined, allocates available cash from smallest account to largest deficit

    Args:
        portfolio: Portfolio instance
        tolerance: Tolerance threshold as percentage (e.g., 2.0 for 2%)
        analysis: analyze_portfolio(portfolio), if the caller already has it

    Returns:
        dict with:
        - recommendations: list of buy/sell actions with account allocations
        - total_buys: total dollar amount to buy
        - total_sells: total dollar amount to sell
        - net_balanced: whether sells and buys are balanced

    Trade amounts are computed in whole cents, so every reported amount is the
    exact sum of its account allocations and net_balanced compares the totals
    the user sees, not unrounded floats. Holdings with no readable value are
    left out and listed in `notes`.
    """
    # Decimal analysis: every amount below stays Decimal until it becomes
    # whole cents, and the returned amounts become floats only via _from_cents.
    analysis_data = analysis if analysis is not None else analyze_portfolio(portfolio)
    tolerance = Decimal(str(tolerance))
    if tolerance.is_nan():
        raise ValueError("tolerance must be a number")

    if not analysis_data.get('target_category_breakdown'):
        return {
            'recommendations': [],
            'total_buys': 0,
            'total_sells': 0,
            'net_balanced': True,
            'message': 'No glidepath rule assigned or retirement age not set'
        }

    notes = []
    if analysis_data.get('unvalued'):
        notes.append(
            f"{len(analysis_data['unvalued'])} holding(s) could not be valued and are "
            "not part of this plan.")
    for label, key in (('pending activity', 'pending_total'),
                       ('unmapped negative balance', 'unmapped_negative_total')):
        amount = _dec(analysis_data.get(key, 0))
        if amount:
            sign = '-' if amount < 0 else ''
            notes.append(f"{sign}${abs(amount):,.2f} {label} is not part of this plan.")

    # Pending activity, unmapped negative positions, and unvalued holdings are
    # excluded from rebalance math (see analyze_portfolio).
    total_value = _dec(analysis_data.get('invested_total', analysis_data['total_value']))
    if total_value <= 0:
        return {
            'recommendations': [],
            'total_buys': 0,
            'total_sells': 0,
            'net_balanced': True,
            'message': 'Portfolio has no value',
            'notes': notes,
        }

    # Build list of all categories with their metrics
    all_categories = []
    any_category_exceeded = False

    for category_item in analysis_data['category_details']:
        category_name = category_item['category']
        asset_class = category_item['asset_class']
        actual_pct = _dec(category_item.get('current_pct', 0))
        target_pct = _dec(category_item.get('target_pct', 0))
        actual_dollar = _dec(category_item['subtotal'])
        target_dollar = (total_value * target_pct / 100) if target_pct > 0 else Decimal('0')

        # Calculate percentage difference (target - actual)
        pct_diff = target_pct - actual_pct
        dollar_diff = target_dollar - actual_dollar

        # Check if exceeds tolerance
        exceeds_tolerance = abs(pct_diff) > tolerance

        if exceeds_tolerance and category_name not in ['Other', 'Unknown']:
            any_category_exceeded = True

        all_categories.append({
            'category': category_name,
            'asset_class': asset_class,
            'actual_pct': actual_pct,
            'target_pct': target_pct,
            'actual_dollar': actual_dollar,
            'target_dollar': target_dollar,
            'pct_diff': pct_diff,
            'dollar_diff': dollar_diff,
            'diff_cents': _to_cents(dollar_diff),
            'exceeds_tolerance': exceeds_tolerance,
        })

    # Sort by pct_diff (low to high: most oversized to most undersized)
    all_categories.sort(key=lambda x: x['pct_diff'])

    # Identify categories to rebalance
    rebalance_categories = []

    for cat in all_categories:
        include = False

        if cat['category'] == 'Other':
            # Include Other if ANY category exceeded AND Other value > $1
            include = any_category_exceeded and cat['actual_dollar'] > 1
        elif cat['category'] == 'Unknown':
            # Include Unknown only if it exceeds tolerance
            include = cat['exceeds_tolerance']
        else:
            # Regular categories: include if exceeds tolerance
            include = cat['exceeds_tolerance']

        if include:
            rebalance_categories.append(cat)

    # Calculate recommendations from rebalance categories with account-aware allocation.
    # All money below is integer cents (see _to_cents) so sums are exact.
    recommendations = []
    total_sells = 0

    # Track available cash (cents) in each account from sells
    account_cash_available = {}

    # Process SELLS first to determine account allocations
    for cat in rebalance_categories:
        if cat['diff_cents'] < 0:
            # Need to sell
            category_name = cat['category']
            asset_class_name = cat['asset_class']
            sell_amount_needed = -cat['diff_cents']

            allocations, category_funds, sold = _plan_sell(
                analysis_data['category_details'], category_name, asset_class_name,
                sell_amount_needed)
            if sold <= 0:
                continue
            account_allocations = []
            for alloc in allocations:
                acct = alloc['account_number']
                account_cash_available[acct] = account_cash_available.get(acct, 0) + alloc['amount']
                account_allocations.append({
                    'account_number': acct, 'amount': _from_cents(alloc['amount'])})

            total_sells += sold
            recommendations.append({
                'action': 'Sell',
                'amount': _from_cents(sold),
                'category': category_name,
                'asset_class': asset_class_name,
                'tagged': True,
                'account_allocations': account_allocations,
                'funds': float_payload(category_funds)
            })

    # Process BUYS with account-aware allocation
    buy_list = [cat for cat in rebalance_categories if cat['diff_cents'] > 0]

    # Also add untagged categories that need balancing
    untagged_categories = [cat for cat in all_categories if cat not in rebalance_categories]

    # Net the tagged sells against the tagged buy deficits. Rebalancing is a
    # cash-neutral exchange, so any imbalance is closed by also trading
    # categories that are within tolerance (never past their own target).
    planned_buys = sum(cat['diff_cents'] for cat in buy_list)
    net = total_sells - planned_buys
    if net > 0:
        # More sells than buys - add buy recommendations for untagged categories
        remaining = net
        for cat in reversed(untagged_categories):
            if remaining <= 0:
                break
            max_buy = cat['diff_cents']
            if max_buy > 0:
                buy_amount = min(remaining, max_buy)
                buy_list.append({
                    'category': cat['category'],
                    'asset_class': cat['asset_class'],
                    'diff_cents': buy_amount,
                    'is_untagged': True
                })
                remaining -= buy_amount

    elif net < 0:
        # More buys than sells - add sell recommendations for untagged categories
        remaining = abs(net)
        for cat in untagged_categories:
            if remaining <= 0:
                break
            max_sell = -cat['diff_cents']
            if max_sell > 0:
                sell_amount = min(remaining, max_sell)

                allocations, category_funds, sold = _plan_sell(
                    analysis_data['category_details'], cat['category'], cat['asset_class'],
                    sell_amount)
                if sold <= 0:
                    continue
                account_allocations = []
                for alloc in allocations:
                    acct = alloc['account_number']
                    account_cash_available[acct] = account_cash_available.get(acct, 0) + alloc['amount']
                    account_allocations.append({
                        'account_number': acct, 'amount': _from_cents(alloc['amount'])})

                total_sells += sold
                recommendations.append({
                    'action': 'Sell',
                    'amount': _from_cents(sold),
                    'category': cat['category'],
                    'asset_class': cat['asset_class'],
                    'tagged': False,
                    'account_allocations': account_allocations,
                    'funds': float_payload(category_funds)
                })
                remaining -= sold

    # Sort buy_list by deficit amount (largest first)
    buy_list.sort(key=lambda x: x['diff_cents'], reverse=True)

    # Now allocate available cash to buys
    # Sort accounts by available cash (smallest first)
    sorted_accounts_by_cash = sorted(account_cash_available.items(), key=lambda x: x[1])

    # 529 buys must come from the portfolio's own plan(s); resolve once.
    education_provider_ids = (
        _education_provider_ids(portfolio) if portfolio.account_type == 'education' else None
    )

    # Cents already allocated to each buy recommendation, keyed by (asset_class, category)
    buy_allocated = {}

    for account_number, available_cash in sorted_accounts_by_cash:
        remaining_cash = available_cash

        # Apply this account's cash to buy categories (starting with largest deficit)
        for buy_cat in buy_list:
            if remaining_cash <= 0:
                break

            buy_amount = buy_cat['diff_cents']
            buy_key = (buy_cat['asset_class'], buy_cat['category'])
            # Check if this buy recommendation already exists
            existing_rec = next((r for r in recommendations if r['action'] == 'Buy' and
                               r['category'] == buy_cat['category'] and
                               r['asset_class'] == buy_cat['asset_class']), None)

            if existing_rec:
                # Add to existing recommendation
                if 'account_allocations' not in existing_rec:
                    existing_rec['account_allocations'] = []

                # Calculate how much has already been allocated to this category
                remaining_to_allocate = buy_amount - buy_allocated[buy_key]

                # Only allocate if we haven't reached the category target yet
                if remaining_to_allocate > 0:
                    allocate_amount = min(remaining_cash, remaining_to_allocate)
                    existing_rec['account_allocations'].append({
                        'account_number': account_number,
                        'amount': _from_cents(allocate_amount)
                    })
                    buy_allocated[buy_key] += allocate_amount
                    remaining_cash -= allocate_amount
            else:
                # Create new buy recommendation
                allocate_amount = min(remaining_cash, buy_amount)

                # Get recommended funds
                recommended_funds = []
                try:
                    recommended_funds = _recommended_funds_for_category(
                        portfolio, buy_cat['asset_class'], buy_cat['category'],
                        provider_ids=education_provider_ids)
                except Exception:
                    logger.warning(
                        "Failed to load recommended funds for %s:%s",
                        buy_cat.get('asset_class'), buy_cat.get('category'), exc_info=True,
                    )

                recommendations.append({
                    'action': 'Buy',
                    'amount': _from_cents(allocate_amount),  # final funded total set below
                    'category': buy_cat['category'],
                    'asset_class': buy_cat['asset_class'],
                    'tagged': not buy_cat.get('is_untagged', False),
                    'account_allocations': [{
                        'account_number': account_number,
                        'amount': _from_cents(allocate_amount)
                    }],
                    'funds': recommended_funds
                })
                buy_allocated[buy_key] = allocate_amount
                remaining_cash -= allocate_amount

    # A buy is only actionable up to the cash the sells free — report the funded
    # amount (not the raw category deficit) so the plan stays cash-neutral.
    total_buys = 0
    for rec in recommendations:
        if rec['action'] == 'Buy':
            funded = buy_allocated[(rec['asset_class'], rec['category'])]
            rec['amount'] = _from_cents(funded)
            total_buys += funded

    return {
        'recommendations': recommendations,
        'total_buys': _from_cents(total_buys),
        'total_sells': _from_cents(total_sells),
        'net_balanced': total_sells == total_buys,
        'notes': notes,
    }
