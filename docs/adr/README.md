# Architecture decision records

An architecture decision record (ADR) captures one significant decision about
how Glidepath is built: what you decided, why, and what it costs. ADRs explain
the reasoning behind the code. They don't describe the design in detail; that
belongs in specs (such as [`docs/529-architecture-spec.md`](../529-architecture-spec.md)),
in `CLAUDE.md`, or in the code itself.

## When to write an ADR

Write an ADR when a change does any of the following:

- Adds or replaces a framework, datastore, or external dependency.
- Changes a data model convention that many modules rely on.
- Changes how authentication, authorization, or data ownership works.
- Reverses or supersedes an earlier ADR.

Skip the ADR for bug fixes, UI changes, and features that follow existing
decisions.

## Format

Each ADR is a Markdown file that follows [`0000-template.md`](0000-template.md),
with these sections:

- **Status**: one of `Proposed`, `Accepted`, `Accepted, under review`,
  `Superseded by ADR-NNNN`, or `Deprecated`.
- **Context**: the problem and the forces that shaped the decision.
- **Decision**: what you decided, in present tense.
- **Consequences**: what gets easier, what gets harder, and known limitations.
- **Alternatives considered**: the options you rejected and why.

Keep each ADR under 1,000 words; aim for 300 to 600. Cite files, migrations,
and commits instead of restating the code.

## Numbering

Number ADRs sequentially with four digits: `0001-short-title.md`. Never reuse
or renumber an ADR. To change a decision, write a new ADR and set the old one's
status to `Superseded by ADR-NNNN`.

## Backfilled ADRs

ADRs 0001 to 0007 record decisions made before this process existed. They
reconstruct the reasoning from the code, the spec, and commit messages. Where
the history doesn't record why an option was rejected, the ADR says so.

## Index

| ADR | Title | Status |
|-----|-------|--------|
| [0001](0001-django-monolith-htmx-sqlite.md) | Django monolith with server-rendered templates, HTMX, and SQLite | Accepted (backfilled 2026-12-09) |
| [0002](0002-shared-rule-engine-milestone-axis.md) | One rule engine for retirement and education on a "years from milestone" axis | Accepted (backfilled 2026-12-09) |
| [0003](0003-virtual-funds-look-through.md) | Virtual funds and look-through composition for non-public 529 portfolios | Accepted (backfilled 2026-12-09) |
| [0004](0004-holdings-as-full-snapshots.md) | Holdings arrive as full snapshots; the latest upload wins | Accepted (backfilled 2026-12-09); partly superseded by 0012 |
| [0005](0005-yearly-history-flow-adjusted-benchmark.md) | Yearly history with a flow-adjusted benchmark | Accepted (backfilled 2026-12-09); amended by 0015 |
| [0006](0006-custom-user-session-auth-oidc.md) | Custom User model and hand-rolled session auth with optional OIDC | Superseded by ADR-0008 |
| [0007](0007-admin-act-as-and-view-not-edit.md) | Admin "act as user" and view-but-not-edit access | Accepted (backfilled 2026-12-09) |
| [0008](0008-django-auth-authlib-oidc.md) | Django's auth framework, with Authlib for OIDC | Accepted (2026-12-15) |
| [0009](0009-encrypt-stored-secrets.md) | Encrypt stored secrets with an environment key | Accepted (2026-12-15) |
| [0010](0010-bookmarklets-over-aggregators-and-extensions.md) | Bookmarklets stay the holdings source; aggregators and an extension wait | Accepted (2026-12-15) |
| [0011](0011-eastern-time-zone-aware-datetimes.md) | Eastern time zone, with aware datetimes stored in UTC | Accepted (2026-12-15) |
| [0012](0012-current-holdings-by-file-date.md) | Current holdings come from the latest file date, not the latest upload | Accepted (2026-12-15); partly superseded by 0013 |
| [0013](0013-whole-account-portfolio-membership.md) | Portfolios include whole accounts or single holdings | Accepted (2026-12-15) |
| [0014](0014-current-value-from-newest-price.md) | Current value uses the newest unit price on file | Accepted (2026-12-15) |
| [0015](0015-history-follows-portfolio-members.md) | Year-end history follows each portfolio's members | Accepted (2026-12-15) |
| [0016](0016-bookmarklet-endpoint-token-per-source.md) | One bookmarklet import endpoint, with a token per source | Accepted (2026-12-15) |
