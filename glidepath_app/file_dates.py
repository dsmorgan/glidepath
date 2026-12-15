"""As-of dates for holdings uploads.

Brokerage exports carry the time they were generated as text at the end of the
file. ``parse_file_datetime`` turns that text into an aware datetime, and
``as_of_for_storage`` converts it to what a ``DateTimeField`` stores under the
current ``USE_TZ`` setting, so this module works with naive or aware storage.
"""
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

# A current snapshot older than this gets a stale warning. Brokerages close
# statements monthly and the modeling page already warns at 30 days, so an
# export more than a month old means drift and rebalance figures are working
# from last month's prices.
STALE_AFTER_DAYS = 30

# A file date more than this far after the upload time can't be right (the
# file can't be generated after it was uploaded); allow for clock skew.
FUTURE_TOLERANCE = timedelta(days=1)

_MONTHS = {
    name: number
    for number, names in enumerate([
        ("jan", "january"), ("feb", "february"), ("mar", "march"),
        ("apr", "april"), ("may",), ("jun", "june"), ("jul", "july"),
        ("aug", "august"), ("sep", "sept", "september"), ("oct", "october"),
        ("nov", "november"), ("dec", "december"),
    ], start=1)
    for name in names
}

_ZONES = {
    "ET": "America/New_York", "EST": "America/New_York", "EDT": "America/New_York",
    "CT": "America/Chicago", "CST": "America/Chicago", "CDT": "America/Chicago",
    "MT": "America/Denver", "MST": "America/Denver", "MDT": "America/Denver",
    "PT": "America/Los_Angeles", "PST": "America/Los_Angeles",
    "PDT": "America/Los_Angeles",
    "UTC": "UTC", "GMT": "UTC",
}
# US brokerages stamp exports in Eastern time; assume it when no zone is given.
_DEFAULT_ZONE = "America/New_York"

# "Nov-08-2025", "Nov 12 2025", "November 8, 2025"
_NAMED_DATE = re.compile(
    r"\b(?P<mon>[A-Za-z]{3,9})\.?[-\s]+(?P<day>\d{1,2}),?[-\s]+(?P<year>\d{4})\b")
# "11/08/2025"
_NUMERIC_DATE = re.compile(r"\b(?P<mon>\d{1,2})/(?P<day>\d{1,2})/(?P<year>\d{4})\b")
# "7:54 p.m", "05:44 PM", "19:54"
_TIME = re.compile(
    r"\b(?P<hour>\d{1,2}):(?P<minute>\d{2})(?::(?P<second>\d{2}))?"
    r"(?:\s*(?P<ampm>[aApP])\.?\s*[mM]\.?)?")
_ZONE = re.compile(r"\b(" + "|".join(_ZONES) + r")\b")


def parse_file_datetime(text):
    """The aware datetime in a brokerage export's date line, or None.

    Handles Fidelity ("Date downloaded Nov-08-2025 7:54 p.m ET") and E-Trade
    ("Generated at Nov 12 2025 05:44 PM ET"), plus numeric dates. Without a
    time the date's midnight is used; without a zone, Eastern time.
    """
    if not text:
        return None
    # The first "<word> <day> <year>" whose word is a month: a word such as
    # "Period" before a real date must not hide it.
    match = month = None
    for candidate in _NAMED_DATE.finditer(text):
        month = _MONTHS.get(candidate["mon"].lower())
        if month:
            match = candidate
            break
    if match is None:
        match = _NUMERIC_DATE.search(text)
        month = int(match["mon"]) if match else None
    if not match or not month:
        return None
    rest = text[match.end():]
    hour = minute = second = 0
    time_match = _TIME.search(rest)
    if time_match:
        hour, minute = int(time_match["hour"]), int(time_match["minute"])
        second = int(time_match["second"] or 0)
        ampm = (time_match["ampm"] or "").lower()
        if ampm:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if ampm == "p" else 0)
    zone_match = _ZONE.search(rest)
    zone = ZoneInfo(_ZONES[zone_match[1]] if zone_match else _DEFAULT_ZONE)
    try:
        return datetime(int(match["year"]), month, int(match["day"]),
                        hour, minute, second, tzinfo=zone)
    except ValueError:  # Feb-30, 25:00, and the like
        return None


def as_of_for_storage(value):
    """``value`` (aware) as a DateTimeField stores it: aware when USE_TZ is
    on, otherwise naive in the default time zone."""
    if settings.USE_TZ:
        return value
    return timezone.make_naive(value, timezone.get_default_timezone())


def file_as_of(raw_text, upload_time=None):
    """(as_of, source) for an export's raw date text.

    ``source`` is ``'file'`` when the text parsed, else ``'unparsed'`` with
    ``as_of`` set to ``upload_time`` (default now). A parsed date after the
    upload time is treated as unparsed: a file can't predate its own date.
    """
    upload_time = upload_time or timezone.now()
    parsed = parse_file_datetime(raw_text)
    if parsed is not None:
        stored = as_of_for_storage(parsed)
        if stored <= upload_time + FUTURE_TOLERANCE:
            return stored, "file"
    return upload_time, "unparsed"


def age_days(as_of, now=None):
    """Whole days since ``as_of`` (0 for a future value), or None."""
    if as_of is None:
        return None
    now = now or timezone.now()
    return max((now - as_of).days, 0)


def is_stale(as_of, now=None):
    days = age_days(as_of, now)
    return days is not None and days > STALE_AFTER_DAYS


def local_date(value):
    """The calendar date of ``value`` in the current time zone."""
    if timezone.is_aware(value):
        value = timezone.localtime(value)
    return value.date()
