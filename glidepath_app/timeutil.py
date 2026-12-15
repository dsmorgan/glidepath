"""Calendar helpers in the project time zone (ADR-0011).

Application code asks these helpers, or ``timezone.now()``, for the time.
It does not call ``datetime.now()`` or ``date.today()``: those read the
process clock and return naive values.
"""
from django.utils import timezone


def current_calendar_year() -> int:
    """The current calendar year in ``settings.TIME_ZONE``."""
    return timezone.localdate().year
