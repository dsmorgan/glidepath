"""Neutralize spreadsheet formulas in user-derived CSV cells.

A spreadsheet treats a cell that starts with ``=``, ``+``, ``-`` or ``@`` (or
a tab or carriage return) as a formula, so text from an upload such as
``=HYPERLINK(...)`` would run when someone opens an exported CSV. Prefixing
``'`` makes the spreadsheet show it as text.

Apply csv_safe() to cells that hold user-derived text (account numbers,
symbols, category names, text from an upload). Leave numbers and amounts
Glidepath formats itself alone, so negative amounts stay numbers.
"""

FORMULA_PREFIXES = ('=', '+', '-', '@', '\t', '\r')


def csv_safe(value):
    """Return ``value`` with a leading ``'`` if it is a string a spreadsheet
    would read as a formula; return anything else unchanged."""
    if isinstance(value, str) and value.startswith(FORMULA_PREFIXES):
        return "'" + value
    return value


def csv_unsafe(value):
    """Exact inverse of csv_safe(): strip one leading ``'`` only when the next
    character is one csv_safe() guards, so export then re-import round-trips."""
    if isinstance(value, str) and value.startswith("'") and value[1:].startswith(FORMULA_PREFIXES):
        return value[1:]
    return value
