# ADR-0012: Current holdings come from the latest file date, not the latest upload

## Status

Accepted (2026-12-15)

Partly supersedes [ADR-0004](0004-holdings-as-full-snapshots.md): its
full-snapshot model stays, and only its ordering rule changes.

Partly superseded by [ADR-0013](0013-whole-account-portfolio-membership.md)
(Accepted): positions stay keyed on account number, and #113
doesn't link them to `Account`.

## Context

[ADR-0004](0004-holdings-as-full-snapshots.md) treats each import as a full
snapshot and takes each account's current holdings from the most recent
upload that contains it, ordered by `AccountUpload.upload_datetime`. The
file's own date was kept as unparsed text in `file_datetime`.

Issue #109 lists what that costs:

- Uploading an older export after a newer one makes the older holdings
  current.
- `capture_year_end_values` measures distance from the year end by upload
  time, so a December 31 export uploaded in late January looks three weeks
  away, and a late-January upload of January data can stand in for December
  31.
- An account missing from your newest file keeps resolving to an older
  upload, and nothing on the page says how old it is.

Glidepath also had no record of an account as a thing. Accounts existed only
as `account_number` strings on positions, portfolio items, and history rows,
so there was nowhere to keep an account's institution, tax type,
beneficiary, or data age. Later work needs one: account-level portfolio
membership (#113), the sync status board (#127), household and beneficiary
(#134), and tax types (#135).

## Decision

**Every upload has an as-of time, and the latest as-of wins.**

- `AccountUpload.as_of` is when the holdings were valued. Importers parse it
  from the export's date line (Fidelity "Date downloaded …", E-Trade
  "Generated at …"; Eastern time unless the line names another zone).
  `as_of_source` records where it came from: `file`; `upload`, for sources
  with no file date (NYSaves reads the live account page, so its holdings are
  as of the import); or `unparsed`, when the date line is missing, isn't
  recognized, or is later than the upload. `unparsed` falls back to the upload
  time, and the UI flags it.
- `current_uploads()` in `account_services.py` picks each account's current
  snapshot by `as_of`, with upload time breaking ties (the same export
  uploaded twice). An `unparsed` upload's `as_of` says nothing about the
  data's age, so it beats the newest dated snapshot only if it was uploaded
  after it. Every "latest holdings" path uses it: portfolio analysis,
  and through it rebalancing, modeling, and the History page's live point;
  the 529 dashboard; and the 529 price-refresh provider lookup.
  `capture_year_end_values` selects and measures distance by `as_of`.
- Glidepath doesn't merge across snapshots (ADR-0004 still holds). An account
  missing from a newer export keeps its newest snapshot, and every place that
  shows current values shows that snapshot's as-of date. A snapshot older
  than 30 days gets a stale warning: brokerages close statements monthly, and
  the modeling page already warned at 30 days.
- An account that a newer export from the same institution leaves out, while
  still listing another account from the same old export, is flagged at once
  ("not in the newest Fidelity export of …") but still counted. It may have
  closed or rolled over into another account. `capture_year_end_values`
  skips such accounts unless you pass `--final`.
- Re-importing replaces an earlier upload only when it is the same snapshot
  of the same accounts, never by filename (#120; this replaces ADR-0004's
  filename rule): same user and source, no account missing from the new
  upload, and the same data date. That is an equal file date, or equal text
  for an unrecognized date line. NYSaves imports and files with no date line
  are dated by import time, so they replace only one from the same local
  calendar day; other days stay for year-end capture.
- **`Account`** is a row per (owner, account number), matching how every
  other table already keys accounts. It holds the name, institution (the
  upload type), account type, tax type, beneficiary, and `last_as_of`.
  `sync_accounts()` maintains it after every import and upload deletion.
  Positions still carry `account_number` and don't link to `Account` yet;
  #113 adds that link.
- Datetimes go through `django.utils.timezone` helpers, so the code works
  with naive or aware storage ([ADR-0011](0011-eastern-time-zone-aware-datetimes.md)).
- A data migration parses `file_datetime` on existing uploads with the same
  rules, then creates the `Account` rows.

## Consequences

- Upload order no longer matters. You can backfill old exports in any order
  without disturbing current holdings.
- A year-end export uploaded weeks later still counts as the year-end value.
- You can see how current each figure is, and stale accounts stand out.
- A total that mixes snapshots of different ages is labeled with the oldest
  one, which is the honest freshness of the total.
- A wrong file date now decides what's current. A date line later than the
  upload is rejected, but a plausible wrong date isn't caught. You fix it by
  deleting the upload, as before.
- An account that moves to another institution under the same number keeps
  one `Account` row. Account numbers have been unique per user in practice.
- `Account` duplicates facts derived from uploads (name, institution,
  `last_as_of`). If a code path changes uploads without calling
  `sync_accounts()`, the Accounts table can lag. Selection itself never reads
  `Account`, so drift, totals, and capture stay correct.
- Revisit this decision if a source ever sends partial snapshots or
  transactions instead of full positions.

## Alternatives considered

- **Keep upload-time ordering and warn on out-of-order uploads.** This still
  lets a mistaken upload become current. Every reader would also need to
  learn about the warning.
- **Replace `file_datetime` with a parsed `DateTimeField`.** That loses the
  original text, which helps diagnose a date the parser doesn't recognize.
  Glidepath keeps both.
- **Make `as_of` nullable and fall back to `upload_datetime` in every
  query.** Every query and template would need the fallback. Storing the
  fallback once, with `as_of_source` as the flag, keeps readers simple.
- **Key `Account` on (owner, institution, account number).** Portfolio
  items, history values, and cash flows all key on account number alone, so
  a second key would not match them.
