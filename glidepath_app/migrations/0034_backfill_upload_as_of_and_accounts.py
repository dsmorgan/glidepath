"""Backfill AccountUpload.as_of from the raw file date, and create an Account
for every account number a user's positions hold (#109, ADR-0012).

Self-contained: it carries its own copy of the file-date parser rather than
importing glidepath_app.file_dates, so later edits there can't change what
this migration did. It works with USE_TZ on or off: parsed dates are stored
the way the DateTimeField stores values under the current settings, and
fallbacks copy upload_datetime as stored.
"""
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import migrations
from django.utils import timezone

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
_NAMED_DATE = re.compile(
    r"\b(?P<mon>[A-Za-z]{3,9})\.?[-\s]+(?P<day>\d{1,2}),?[-\s]+(?P<year>\d{4})\b")
_NUMERIC_DATE = re.compile(r"\b(?P<mon>\d{1,2})/(?P<day>\d{1,2})/(?P<year>\d{4})\b")
_TIME = re.compile(
    r"\b(?P<hour>\d{1,2}):(?P<minute>\d{2})(?::(?P<second>\d{2}))?"
    r"(?:\s*(?P<ampm>[aApP])\.?\s*[mM]\.?)?")
_ZONE = re.compile(r"\b(" + "|".join(_ZONES) + r")\b")


def _parse(text):
    if not text:
        return None
    match = _NAMED_DATE.search(text)
    if match:
        month = _MONTHS.get(match["mon"].lower())
    else:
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
    zone = ZoneInfo(_ZONES[zone_match[1]] if zone_match else "America/New_York")
    try:
        parsed = datetime(int(match["year"]), month, int(match["day"]),
                          hour, minute, second, tzinfo=zone)
    except ValueError:
        return None
    if settings.USE_TZ:
        return parsed
    return timezone.make_naive(parsed, timezone.get_default_timezone())


def backfill(apps, schema_editor):
    AccountUpload = apps.get_model("glidepath_app", "AccountUpload")
    AccountPosition = apps.get_model("glidepath_app", "AccountPosition")
    Account = apps.get_model("glidepath_app", "Account")

    for upload in AccountUpload.objects.all().iterator():
        if upload.upload_type == "nysaves":
            # Read from the live account page (or typed in): as of the import.
            as_of, source = upload.upload_datetime, "upload"
        else:
            parsed = _parse(upload.file_datetime)
            if parsed is not None and parsed <= upload.upload_datetime + timedelta(days=1):
                as_of, source = parsed, "file"
            else:
                as_of, source = upload.upload_datetime, "unparsed"
        AccountUpload.objects.filter(pk=upload.pk).update(as_of=as_of, as_of_source=source)

    # One Account per (user, account number), described by its current
    # snapshot: the upload with the latest as_of, upload time breaking ties.
    rows = (AccountPosition.objects
            .order_by("upload__user_id", "account_number",
                      "-upload__as_of", "-upload__upload_datetime", "upload_id")
            .values_list("upload__user_id", "account_number", "upload_id")
            .distinct())
    current = {}
    for user_id, number, upload_id in rows:
        current.setdefault((user_id, number), upload_id)
    uploads = AccountUpload.objects.in_bulk(set(current.values()))
    for (user_id, number), upload_id in current.items():
        upload = uploads[upload_id]
        position = (AccountPosition.objects
                    .filter(upload_id=upload_id, account_number=number).first())
        name = position.account_name if position else ""
        is_529 = upload.upload_type == "nysaves"
        Account.objects.update_or_create(
            user_id=user_id, account_number=number,
            defaults={
                "name": name,
                "institution": upload.upload_type,
                "account_type": upload.account_type,
                "tax_type": "529" if is_529 else "",
                "beneficiary": name if is_529 else "",
                "last_as_of": upload.as_of,
            },
        )


class Migration(migrations.Migration):

    dependencies = [
        ("glidepath_app", "0033_account_and_upload_as_of"),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
