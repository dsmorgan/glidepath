# ADR-0004: Holdings arrive as full snapshots; the latest upload wins

## Status

Accepted (backfilled 2026-12-09)

Partly superseded by [ADR-0012](0012-current-holdings-by-file-date.md):
the latest file date wins, not the latest upload.

## Context

Glidepath needs your current holdings per account. The sources it can read
are point-in-time position lists, not transaction feeds:

- Fidelity and E-Trade export positions as CSV files (`ca75c6f`, `f0bd396`).
- NYSaves has no export. A bookmarklet reads the holdings embedded in the
  logged-in NYSaves account page, in your browser, and posts them to
  Glidepath (`1585fea`, PR #83). Your NYSaves credentials never reach the
  server.

## Decision

Each import is a **complete snapshot** of the accounts it contains.

- An import creates one `AccountUpload` and its `AccountPosition` rows
  (`account_services.py`: `import_fidelity_csv`, `import_etrade_csv`,
  `ingest_nysaves_rows`). Glidepath never merges positions across uploads.
- Re-importing a file with the same user, upload type, and filename replaces
  the earlier upload. The bookmarklet names each upload
  `NYSaves bookmarklet — acct <number>`, so each send replaces that
  account's previous one.
- For each account, current holdings are the positions in the most recent
  upload that contains that account, ordered by
  `AccountUpload.upload_datetime` (`get_portfolio_analysis` and
  `education_dashboard`). Older uploads stay stored and visible on the
  Accounts page.
- The bookmarklet endpoint (`nysaves_import_submit` in `views.py`)
  authenticates with a per-user import token (`ImportToken`, stored hashed
  since #104) instead of the session.
  It is CSRF-exempt, sends CORS headers, caps the body at 64 KB, and rejects
  disabled users (`c9bd5b2`). Imports land on the acting user, the same as a
  CSV upload (`9d0aec4`; see [ADR-0007](0007-admin-act-as-and-view-not-edit.md)).

## Consequences

- Importing is idempotent and easy to reason about: what the brokerage shows
  is what Glidepath uses. A position you sold disappears with the next
  upload.
- Each account resolves independently, so one upload doesn't need to cover
  every account you hold.
- **Ordering is by upload time, not by the date of the data.**
  `upload_datetime` is set when you upload (`auto_now_add`).
  `file_datetime` holds the as-of text from the file (or the literal
  `Bookmarklet import`) and is never parsed or used for ordering. If you
  upload an older export after a newer one, the older holdings become
  current.
- An account that is missing from your newest file keeps resolving to the
  last upload that contained it. A closed or omitted account can show stale
  holdings with no warning.
- The 529 dashboard and analysis depend on whichever upload is newest, so a
  mistaken upload is fixed by deleting it or uploading again, not by editing
  positions.

To order by the data's own date, parse `file_datetime` into a real
timestamp on import. That change needs its own ADR.

## Alternatives considered

- **Transaction ledger.** Rebuild holdings from buys, sells, and dividends.
  The available sources don't export transactions consistently, and NYSaves
  exposes only current holdings.
- **Merge positions across uploads.** Ambiguous: a symbol missing from a new
  upload could mean you sold it or that the file was partial.
- **Store credentials and scrape NYSaves on the server.** The bookmarklet
  design avoids this on purpose: `1585fea` reads the page client-side so
  that "no NYSaves credentials ever reach the server."
