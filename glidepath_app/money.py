"""Parse money and quantity text from brokerage exports into Decimal.

Brokerage files carry amounts as display text: ``$1,234.56``, ``-$12.00``,
``(1,234.56)`` for a negative, and placeholders such as ``--`` or ``n/a``
when the brokerage has no figure. Glidepath parses that text once, when a
position is stored, and keeps the result in Decimal columns. Text that is not
a number parses to ``None``, never to zero, so analysis can flag the row
instead of counting it as $0.
"""

from decimal import Decimal, InvalidOperation

# Matches the AccountPosition Decimal columns (max_digits=20, decimal_places=6):
# anything at or above this magnitude does not fit and is treated as unreadable.
AMOUNT_MAX_DIGITS = 20
AMOUNT_DECIMAL_PLACES = 6
AMOUNT_LIMIT = Decimal(10) ** (AMOUNT_MAX_DIGITS - AMOUNT_DECIMAL_PLACES)


def parse_amount(text):
    """Return ``text`` as a Decimal, or None when it is blank or not a number.

    Accepts ``$`` signs, thousands separators, a leading ``+`` or ``-`` (before
    or after the ``$``), a Unicode minus sign, and accounting-style parentheses
    for negatives. Rejects NaN, infinity, and values too large for the
    AccountPosition columns.
    """
    if text is None:
        return None
    if isinstance(text, Decimal):
        value = text
    else:
        s = str(text).strip()
        negative = False
        if s.startswith('(') and s.endswith(')'):
            negative = True
            s = s[1:-1]
        s = (s.replace('−', '-').replace('$', '').replace(',', '')
             .replace(' ', ''))
        if not s:
            return None
        try:
            value = Decimal(s)
        except InvalidOperation:
            return None
        if negative:
            if value < 0:
                return None  # "(-5)" is ambiguous
            value = -value
    if not value.is_finite() or abs(value) >= AMOUNT_LIMIT:
        return None
    return value
