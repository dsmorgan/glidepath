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
from django.db import connection as default_connection, migrations
from django.db.migrations.recorder import MigrationRecorder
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
    zone = ZoneInfo(_ZONES[zone_match[1]] if zone_match else "America/New_York")
    try:
        parsed = datetime(int(match["year"]), month, int(match["day"]),
                          hour, minute, second, tzinfo=zone)
    except ValueError:
        return None
    if settings.USE_TZ:
        return parsed
    return timezone.make_naive(parsed, timezone.get_default_timezone())


# The time-zone migration (#115, ADR-0011) that converts stored naive
# datetimes to UTC. Under USE_TZ this backfill writes aware (UTC) values, so it
# must run after that conversion, or the conversion would shift the parsed
# as_of values a second time (5-6 hours late). The dependency chain already
# puts 0033 first; this check guards against a hand-edited migration history.
TZ_MIGRATION_SUFFIX = "_convert_naive_datetimes_to_utc"


def _require_utc_conversion(schema_editor):
    if not settings.USE_TZ:
        return
    connection = schema_editor.connection if schema_editor else default_connection
    applied = MigrationRecorder(connection).applied_migrations()
    if not any(app == "glidepath_app" and name.endswith(TZ_MIGRATION_SUFFIX)
               for app, name in applied):
        raise RuntimeError(
            "USE_TZ is on but the glidepath_app time-zone conversion migration "
            f"(*{TZ_MIGRATION_SUFFIX}) hasn't run. Run it first, or this "
            "backfill's dates would be converted twice.")


def _ranks_above(a, b):
    """Same rule as account_services.ranks_above (ADR-0012)."""
    if "unparsed" in (a.as_of_source, b.as_of_source):
        return (a.upload_datetime, str(a.pk)) > (b.upload_datetime, str(b.pk))
    return (a.as_of, a.upload_datetime, str(a.pk)) > (b.as_of, b.upload_datetime, str(b.pk))


def _newest(uploads):
    """Same rule as account_services.newest_snapshot."""
    best = best_unparsed = None
    for upload in uploads:
        if upload.as_of_source == "unparsed":
            if best_unparsed is None or _ranks_above(upload, best_unparsed):
                best_unparsed = upload
        elif best is None or _ranks_above(upload, best):
            best = upload
    if best is None or (best_unparsed is not None and _ranks_above(best_unparsed, best)):
        return best_unparsed
    return best


def backfill(apps, schema_editor):
    _require_utc_conversion(schema_editor)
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
    # snapshot (the newest by file date, ADR-0012).
    uploads = AccountUpload.objects.in_bulk()
    candidates = {}
    for user_id, number, upload_id in (AccountPosition.objects
                                       .values_list("upload__user_id", "account_number",
                                                    "upload_id")
                                       .order_by().distinct()):
        candidates.setdefault((user_id, number), []).append(uploads[upload_id])
    for (user_id, number), found in candidates.items():
        upload = _newest(found)
        position = (AccountPosition.objects
                    .filter(upload_id=upload.pk, account_number=number).first())
        name = position.account_name if position else ""
        is_529 = upload.upload_type == "nysaves"
        account, _created = Account.objects.get_or_create(
            user_id=user_id, account_number=number,
            # Set only when the account is first created, like sync_accounts,
            # so a rerun keeps later edits.
            defaults={
                "tax_type": "529" if is_529 else "",
                "beneficiary": name if is_529 else "",
            },
        )
        account.name = name
        account.institution = upload.upload_type
        account.account_type = upload.account_type
        account.last_as_of = upload.as_of
        account.save()


class Migration(migrations.Migration):

    dependencies = [
        ("glidepath_app", "0036_account_and_upload_as_of"),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
