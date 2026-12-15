"""Money formatting for templates."""

from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def dollars(value):
    """Format an amount as "$1,500.00", or "-$1,500.00" when negative."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return value
    sign = '-' if amount < 0 else ''
    return f"{sign}${abs(amount):,.2f}"
