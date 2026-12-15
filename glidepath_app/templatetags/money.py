"""Money formatting for templates."""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django import template

register = template.Library()

CENT = Decimal('0.01')


@register.filter
def dollars(value):
    """Format an amount as "$1,500.00", or "-$1,500.00" when negative.

    Rounds half up to the cent, like ``floatformat``. A value that rounds to
    zero has no minus sign. ``None`` renders as an empty string; NaN and
    infinity render as "n/a"; other non-numbers pass through unchanged.
    """
    if value is None:
        return ''
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return value
    if not amount.is_finite():
        return 'n/a'
    amount = amount.quantize(CENT, rounding=ROUND_HALF_UP)
    sign = '-' if amount < 0 else ''
    return f"{sign}${abs(amount):,.2f}"
