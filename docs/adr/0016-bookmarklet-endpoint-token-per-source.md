# ADR-0016: One bookmarklet import endpoint, with a token per source

## Status

Accepted (2026-12-15)

## Context

[ADR-0010](0010-bookmarklets-over-aggregators-and-extensions.md) keeps
bookmarklets as the automated holdings source and plans Fidelity (#128) and
E-Trade (#129) bookmarklets next to the NYSaves one. Until now the import
endpoint, `/import/nysaves/submit/`, served only NYSaves, and an import token
(#104) had one scope, `nysaves_import`, with one token per user.

A bookmarklet runs inside the institution's page. That page's own scripts
share the JavaScript context and can read anything the bookmarklet holds,
including its token. A token is therefore exposed to every site whose
bookmarklet carries it, and anyone holding it can replace that user's
holdings for whatever the token's scope allows.

## Decision

- **One generic endpoint.** `/import/<source>/submit/`
  (`views.bookmarklet_import_submit`, registry in `import_sources.py`) keeps the
  NYSaves endpoint's protections: token in the JSON body, CORS for any origin
  (no cookies), a 64 KB body cap, `@login_not_required` on this view only,
  inactive users refused, ids-only logs, and the #120 replacement note. Each
  source maps posted positions onto its importer's CSV columns and runs the
  same importer as a CSV upload, so a bookmarklet import is stored, replaced,
  and valued exactly like a file. `/import/nysaves/submit/` is the same route,
  so Send bookmarklets dragged before this change keep working.
- **One shape for every source.** The body is
  `{token, accounts: [{account_number, account_name, positions}]}`; a
  source's positions use its CSV's column names. The NYSaves single-account
  shape stays accepted for NYSaves only. Every account needs a non-blank,
  unique number (#188), and a post holds at most 50 accounts and 1,000
  positions.
- **A token per source.** Each source has its own scope
  (`ImportToken.SCOPE_*`), and a user has at most one token per scope
  (database constraint). A token stolen through one site's page can import
  only that site's holdings. Creating, replacing, and revoking a token happen
  on that source's import page; a password change revokes all of them.
- **A source can't take another institution's accounts.** Each source has an
  upload type. When any submitted account number already belongs to the
  token's user under another institution (an `Account` row that an upload
  still holds, or positions from another upload type), the endpoint refuses
  the whole post and stores nothing. The check and the import run in one
  transaction. Without this, a token for one site could rewrite another
  institution's accounts by sending their numbers, which defeats the
  per-source scope. An account whose current snapshot is already this
  source's is its own, even if older uploads from another institution hold
  it. CSV uploads apply the same rule, but a signed-in user can confirm a
  real move per account and upload again (#198).
- **Versioned sources, committed builds.** Each bookmarklet is readable
  JavaScript in `static/bookmarklets/<name>.js`. `manage.py
  build_bookmarklets` writes its `javascript:` URL to
  `static/bookmarklets/built/<name>.txt`; a test fails when the two differ. The
  page fills in the token and submit URL at render time.
- **Fidelity's fallback is Fidelity's own CSV.** Fidelity already exports
  positions as CSV, which Glidepath imports, so the Fidelity bookmarklet has
  no "Copy as CSV" variant. This narrows ADR-0010's "keep a Copy as CSV
  variant of each bookmarklet" to sources without an export (NYSaves).

## Consequences

- Adding a source is a registry entry, an importer that accepts rows, a
  scope, and a page; the endpoint and its protections don't change.
- Each family member creates and drags one token per site and renews each
  every 90 days. That's more clicks than one shared token, in exchange for a
  smaller blast radius.
- The build is minimal (strip comments and indentation, percent-encode `%`
  and line breaks), so it stays reproducible without Node or npm. Sources
  can't use template literals or line continuations.
- A bookmarklet that reads a site's live page still breaks when the site
  changes. The Fidelity bookmarklet shows what it found before it sends and
  sends nothing when it can't read the page. It first posts a preview, which
  stores nothing, so the confirmation can name accounts in the latest
  Fidelity export that the send leaves out (they keep their earlier
  holdings).
- An account that really moves between institutions with the same number
  moves through a confirmed CSV upload (#198). Once that upload is its
  newest snapshot, the new source's bookmarklet updates it and the old
  source's is refused; the old uploads stay.

Revisit if a source needs a body over 64 KB, or if token management per site
becomes the reason family members stop updating.

## Alternatives considered

- **One scope for every source.** Simplest to manage, but a token leaked
  through any site's page could overwrite every institution's holdings.
- **One token with a list of allowed sources.** Same exposure as above for
  the sources on the list, and harder to explain on the page.
- **A new endpoint per source.** Duplicates the protections each time, which
  is how they drift apart.
- **Minify with a JavaScript toolchain.** Smaller URLs, but adds Node and npm
  to CI and makes the committed output depend on tool versions.
