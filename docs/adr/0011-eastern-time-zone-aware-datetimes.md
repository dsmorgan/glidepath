# ADR-0011: Eastern time zone, with aware datetimes stored in UTC

## Status

Accepted (2026-12-15)

## Context

`glidepath_project/settings.py` leaves `TIME_ZONE` unset, so Django's default,
`America/Chicago`, applies. It also pins `USE_TZ = False` (since #92). At
startup Django sets the process `TZ` environment variable to `TIME_ZONE`, so
every `datetime.now()` and every `auto_now` stamp in the web server and in
management commands is naive Chicago time. The household that uses Glidepath
lives in the Eastern time zone, so the app's year rolls over at 1 AM Eastern.

The year matters. The History page's live row, the glide-path time window,
years to enrollment and retirement, the education projection, provisional
benchmark values, and `capture_year_end_values` (default year and upload
window) all read the calendar year from `datetime.now()`.

Stored data falls into three groups:

- **Datetimes**: 16 `DateTimeField` columns on 12 tables, plus
  `django_session.expire_date`. All hold naive Chicago time.
- **Dates** (`price_as_of`, `as_of`) and integer **years** (`HistoricalValue`,
  `HistoricalCashFlow`, `BenchmarkValue`) need no conversion.

The upload pages print `upload_datetime` with a "UTC" label and pass the naive
`isoformat()` to JavaScript, which parses it as browser-local time. Both are
wrong today: the value is Chicago time.

A scheduler for recurring jobs (#106) is in progress. Its trigger times follow
the host's or container's clock, which Django's `TZ` setting does not change.

## Decision

Glidepath sets `TIME_ZONE = 'America/New_York'` and `USE_TZ = True`.

- **Storage.** The database stores datetimes in UTC. Django converts them to
  Eastern time for display and for `timezone.localtime()` and
  `timezone.localdate()`.
- **Today and the year.** Code that needs today or the current year calls
  `timezone.localdate()`; one small helper returns
  `timezone.localdate().year`. Code that needs an instant calls
  `timezone.now()`. Application code doesn't call `datetime.now()` or
  `date.today()`.
- **The year boundary** is midnight Eastern on January 1. On New Year's Eve
  at 11:30 PM Eastern every page still reports the old year; at 12:00 AM
  every page reports the new one.
- **Year-end capture.** `capture_year_end_values` defaults to the previous
  Eastern year. Its window runs from 12:00 AM Eastern on January 1 to 12:00 AM
  Eastern on February 1, as aware datetimes (the existing `make_aware`
  branch). An upload at 12:30 AM Eastern on January 1 falls inside the window
  either way, so the result doesn't change at the boundary.
- **Templates.** Upload pages render times in Eastern with an "ET" label. The
  `data-utc` attribute carries an offset-aware ISO string, so the browser-local
  conversion becomes correct.
- **Scheduler.** The scheduler's clock uses Eastern time, so its schedules and
  Django agree. Jobs don't fire within an hour of midnight, and the year-end
  capture computes its own year rather than trusting the trigger's clock.
- **Tests** promote Django's "naive datetime while time zone support is active"
  `RuntimeWarning` to an error, and cover 11:30 PM and 12:30 AM Eastern around
  New Year's Day by patching `timezone.now`.

### One-time data migration

A `RunPython` data migration ships in the same release as the settings change.
For every `DateTimeField` in the historical app registry, plus
`django_session.expire_date`, it reads the raw stored value through a
database cursor, interprets it as `America/Chicago`, converts it to UTC, and
writes it back with a cursor `UPDATE`. It never calls `save()`, which would
restamp `auto_now` fields.

To keep the migration safe:

- **Backup first.** Take a SQLite `.backup` of the production database before
  the deploy.
- **One run only.** `django_migrations` records the migration, so it can't run
  twice against one database. The migration also refuses to run unless
  `USE_TZ` is `True` and `TIME_ZONE` is `America/New_York`, so data and code
  move together. The container runs `migrate` before it serves requests; stop
  the scheduler for the deploy.
- **Rehearsal.** Run the migration on a copy of the production database. Check
  that row counts are unchanged and that each converted value moved forward by
  five or six hours.
- **Reverse function.** It converts UTC back to Chicago time, for the
  rehearsal.

**The repeated hour.** On the night daylight saving time ends, 1:00 to 1:59 AM
Chicago time occurs twice, and naive values can't say which. The migration
takes the first occurrence (`fold=0`). At worst, a row written in that hour,
one night a year, lands one hour off. Nothing in Glidepath depends on
sub-hour accuracy in the past, so this is acceptable.

## Consequences

- The year, history, and projections roll over at midnight Eastern.
- Stored instants are unambiguous. A later `TIME_ZONE` change needs no data
  migration, and the repeated hour can't reorder new uploads.
- Glidepath matches Django's default since 5.0.
- About a dozen call sites change from naive to aware calls. A missed one
  raises a `TypeError` when it compares naive and aware datetimes, or reports
  the UTC date late in the evening. The test warning filter catches the
  first kind; the New Year's Eve tests catch the second.
- Raw SQL and the `sqlite3` shell show UTC.
- Production recovery from a bad migration uses the backup, not the reverse
  function.

Revisit this decision if household members routinely use Glidepath from
another time zone; per-user time zones would then be worth building.

## Alternatives considered

- **Stay naive, in Eastern time.** Set `TIME_ZONE` and shift stored values from
  Chicago to Eastern. This needs fewer code changes, but it keeps the ambiguous
  repeated hour for every future row, and it ties every stored value to one
  zone, so any later change needs another migration. The migration costs the
  same either way.
- **Keep Chicago time.** This leaves the year boundary at 1 AM Eastern, which
  the issue rejects.

## Open questions

1. **Aware or naive?** Recommendation: aware, as above.
2. **Container time zone.** Set `TZ=America/New_York` in the image or Compose
   file, or schedule in UTC on the host? Recommendation: set it in the
   container, and use the same zone for a host timer if #106 picks one.
3. **Displayed times.** Show upload times in Eastern from the server, or keep
   the JavaScript conversion to browser-local time? Recommendation: render
   Eastern on the server and keep the JavaScript, which is now correct for
   anyone traveling.
