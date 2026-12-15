# ADR-0001: Django monolith with server-rendered templates, HTMX, and SQLite

## Status

Accepted (backfilled 2026-12-09)

## Context

Glidepath is a small multi-user tool: a handful of users import CSV files,
compare holdings to glide-path targets, and view charts. Writes are
infrequent and rarely concurrent. The project started on
2025-08-26 as a Dockerized Django app (`14546d2`), gained its domain models
and CSV import two days later (`d5384c6`), and added HTMX, Tailwind, and
Chart.js the same day (`8fd566b`).

## Decision

Glidepath is one Django project (`glidepath_project/`) with one app
(`glidepath_app/`).

- **Rendering.** Django templates render every page on the server.
  `base.html` loads compiled Tailwind CSS, HTMX and Chart.js, all served
  from `static/`. Most interactions are ordinary form POSTs that
  redirect. HTMX is used sparingly: the Rules page swaps in a partial when
  `upload_rules` in `views.py` sees the `HX-Request` header.
- **Logic.** Business logic lives in plain-Python service modules, not in
  views: `services.py` (rule import and export), `account_services.py`
  (holdings import and portfolio analysis), `history_service.py`,
  `education_projection.py`, `monte_carlo.py`, and `scraper_service.py`.
- **Storage.** SQLite, configured in `glidepath_project/settings.py` as
  `db.sqlite3` in the project directory. The container applies migrations
  on every start (`Dockerfile` CMD, `ced6abf`), and seed data ships as data
  migrations (for example, 0020 and 0029).

## Consequences

- You run one process and back up one file. There is no JavaScript build
  step and no separate API to version.
- Service modules are testable without HTTP; `tests.py` exercises them
  directly.
- `views.py` has grown to about 2,800 lines. Splitting it is a refactor,
  not a new decision.
- SQLite serializes writes. That is fine at the current scale; `CLAUDE.md`
  already lists it as a limitation for heavier use.
- The container runs `manage.py runserver`, Django's development server.
  A production-grade deployment needs a WSGI server such as Gunicorn.
- The UI needs no public CDNs: Tailwind is compiled at build time and HTMX
  is vendored (see the 2026-12-14 note below).

Revisit this ADR if concurrent writers, a second deployment, or an external
API consumer appears.

## Alternatives considered

The history doesn't record a formal comparison. The code reflects these
trade-offs:

- **Single-page app with a JSON API.** Doubles the surface (API plus client)
  for a tool whose pages are mostly tables, forms, and charts.
- **PostgreSQL.** Adds a second service to run and back up with no current
  need. Because Django abstracts the database, switching later is a settings
  change plus a data migration.

2026-12-14: Tailwind is now compiled and HTMX vendored; see #107.
