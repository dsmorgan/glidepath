"""Multi-file account upload (#130): detect each file's source from its
content, import every file in its own transaction, and report per file.

Detection reads headers only, never the filename. A file nothing recognizes
(or that two formats both claim) is reported and stores nothing. The results
are plain dicts (messages already built, no file contents) so the view can
keep them in the session across the redirect.
"""
import csv
from io import StringIO

from .account_services import (
    NYSAVES_UNSTORABLE_SUFFIX, describe_unvalued, import_etrade_csv,
    import_fidelity_csv, parse_nysaves_csv, portfolio_membership, replaced_note,
)
from .models import AccountPosition, Portfolio

MAX_FILES = 10

SOURCE_LABELS = {'fidelity': 'Fidelity', 'etrade': 'E-Trade', 'nysaves': 'NYSaves'}
UNDETECTED = ("Could not tell which source this file came from (Fidelity, "
              "E-Trade or NYSaves), so nothing was stored.")


def _header_names(line: str) -> set:
    try:
        row = next(csv.reader(StringIO(line)), [])
    except csv.Error:
        return set()
    return {cell.strip() for cell in row}


def detect_upload_source(content: str):
    """'fidelity', 'etrade', 'nysaves' or None, judged by header content.

    E-Trade: a header row with ``Symbol`` and ``Value $`` near the top (the
    importer's own test; the file starts with an account summary).
    Fidelity: first row has Account Number and Symbol. NYSaves: first row has
    Account Number, Portfolio Name and Units. None when no format, or more
    than one, matches.
    """
    lines = [ln for ln in content.lstrip('﻿').splitlines()]
    found = set()
    if any('Value $' in ln and 'Symbol' in ln for ln in lines[:40]):
        found.add('etrade')
    first = next((ln for ln in lines if ln.strip()), '')
    headers = _header_names(first)
    if {'Account Number', 'Symbol'} <= headers:
        found.add('fidelity')
    if {'Account Number', 'Portfolio Name', 'Units'} <= headers:
        found.add('nysaves')
    return found.pop() if len(found) == 1 else None


def _nysaves_warnings(result: dict) -> list:
    warnings = []
    if result['unmatched']:
        unmatched = sorted(set(result['unmatched']))
        warnings.append(
            f"{len(unmatched)} portfolio name(s) did not match a known "
            f"NYSaves fund and were skipped: {', '.join(unmatched)}.")
    if result.get('errors'):
        too_big = [e for e in result['errors'] if e.endswith(NYSAVES_UNSTORABLE_SUFFIX)]
        unvalued_errs = [e for e in result['errors'] if e not in too_big]
        if unvalued_errs:
            warnings.append(
                f"{len(unvalued_errs)} position(s) could not be valued and were "
                f"skipped: {'; '.join(unvalued_errs)}. Refresh prices or supply "
                "Unit Price/Current Value, then re-upload.")
        if too_big:
            warnings.append(
                f"{len(too_big)} position(s) were skipped: {'; '.join(too_big)}. "
                "Correct Units or Unit Price, then re-upload.")
    warnings.extend(result.get('warnings') or [])
    return warnings


def import_one(file_obj, user, filename: str):
    """Import one file. Returns (result dict, set of account numbers stored)."""
    out = {'filename': filename, 'ok': False, 'source': '', 'source_label': '',
           'message': '', 'warnings': [], 'error': ''}
    try:
        raw = file_obj.read()
        content = raw.decode('utf-8-sig') if isinstance(raw, bytes) else raw
    except Exception:
        out['error'] = "Could not read this file as text, so nothing was stored."
        return out, set()
    source = detect_upload_source(content)
    if source is None:
        out['error'] = UNDETECTED
        return out, set()
    out['source'] = source
    out['source_label'] = SOURCE_LABELS[source]
    file_obj.seek(0)
    try:
        if source == 'nysaves':
            result = parse_nysaves_csv(file_obj, user, filename)
            upload = result['upload']
            out['message'] = " ".join(filter(None, [
                f"Imported {result['matched']} position(s).",
                replaced_note(result['replaced'])]))
            out['warnings'] = _nysaves_warnings(result)
        else:
            importer = import_fidelity_csv if source == 'fidelity' else import_etrade_csv
            upload = importer(file_obj, user, filename)
            out['message'] = " ".join(filter(None, [
                f"Imported {upload.entry_count} positions.",
                replaced_note(upload.replaced_uploads)]))
            unvalued = [
                {'account_number': p.account_number, 'ticker': p.symbol,
                 'text': p.current_value}
                for p in upload.positions.filter(current_value_decimal__isnull=True)]
            if unvalued:
                out['warnings'].append(
                    f"{len(unvalued)} position(s) have a blank or unreadable value "
                    "and will be left out of portfolio totals: "
                    f"{describe_unvalued(unvalued)}.")
    except ValueError as exc:
        out['error'] = str(exc)
        return out, set()
    except Exception as exc:
        out['error'] = f"Error uploading file: {exc}"
        return out, set()
    out['ok'] = True
    accounts = set(AccountPosition.objects.filter(upload=upload)
                   .values_list('account_number', flat=True))
    return out, accounts


def affected_portfolio_ids(user, account_numbers) -> list:
    """Ids of the user's portfolios whose members (whole-account or
    symbol-level) include any of these accounts."""
    account_numbers = set(account_numbers)
    if not account_numbers:
        return []
    return [str(p.id) for p in Portfolio.objects.filter(user=user).order_by('name')
            if portfolio_membership(p).accounts & account_numbers]


def import_files(files, user) -> dict:
    """Import each file on its own. Returns {'files': [...], 'portfolio_ids':
    [...]}; one bad file never stops the rest."""
    results, accounts = [], set()
    for file_obj in files:
        result, stored = import_one(file_obj, user, file_obj.name)
        results.append(result)
        accounts |= stored
    return {'files': results, 'portfolio_ids': affected_portfolio_ids(user, accounts)}
