"""Parse money and quantity text from brokerage exports into Decimal.

Brokerage files carry amounts as display text: ``$1,234.56``, ``-$12.00``,
``(1,234.56)`` for a negative, and placeholders such as ``--`` or ``n/a``
when the brokerage has no figure. Glidepath parses that text once, when a
position is stored, and keeps the result in Decimal columns. Text that is not
a number parses to ``None``, never to zero, so analysis can flag the row
instead of counting it as $0.
"""

from decimal import Decimal

# The AccountPosition Decimal columns (max_digits=20, decimal_places=6).
AMOUNT_MAX_DIGITS = 20
AMOUNT_DECIMAL_PLACES = 6
# Amounts must be below 10**12. SQLite stores these columns as REAL (15
# significant digits); Django reads them back rounded to 15 digits and then
# quantizes to 6 places within 20 digits, so a value near 10**14 saves but
# fails on every later read. 10**12 leaves room for that rounding.
AMOUNT_LIMIT_EXPONENT = 12
AMOUNT_LIMIT = Decimal(10) ** AMOUNT_LIMIT_EXPONENT


def parse_amount(text):
    """Return ``text`` as a Decimal, or None when it is blank or not a number.

    Accepts ``$`` signs, thousands separators, a leading ``+`` or ``-`` (before
    or after the ``$``), a Unicode minus sign, and accounting-style parentheses
    for negatives. Rejects NaN, infinity, and amounts of AMOUNT_LIMIT or more
    in either sign.
    """
    if text is None:
        return None
    try:
        return _parse(text)
    except ArithmeticError:
        # Decimal signals (InvalidOperation, Overflow) on bad or extreme input.
        return None


def _parse(text):
    negative = False
    if isinstance(text, Decimal):
        value = text
    else:
        s = str(text).strip()
        if s.startswith('(') and s.endswith(')'):
            negative = True
            s = s[1:-1]
        s = (s.replace('−', '-').replace('$', '').replace(',', '')
             .replace(' ', ''))
        if not s:
            return None
        value = Decimal(s)  # InvalidOperation for non-numbers
    # Check the magnitude with adjusted() before any arithmetic: abs() or
    # negation of a huge exponent such as 1e1000000 raises Overflow.
    if not value.is_finite() or value.adjusted() >= AMOUNT_LIMIT_EXPONENT:
        return None
    if negative:
        if value < 0:
            return None  # "(-5)" is ambiguous
        value = -value
    return value
