# ADR-0007: Admin "act as user" and view-but-not-edit access

## Status

Accepted (backfilled 2026-12-09)

## Context

Glidepath has two roles (`User.role`: 0 = Administrator, 1 = User; see
[ADR-0006](0006-custom-user-session-auth-oidc.md)). The administrator
maintains the shared catalogs (glide-path rules, funds, virtual funds,
market assumptions, and benchmarks) and supports other users, including
entering data on their behalf. Regular users own their accounts,
portfolios, history, and models, and benefit from seeing the rules applied
to them.

## Decision

**Admins act as a selected user.** The blue user selector posts to
`select_user`, which stores `selected_user_id` in the session.
`_acting_user()` in `views.py` returns that user only when the session is an
admin's; otherwise it returns the logged-in user. Owner-scoped views
(accounts, portfolios, modeling, history, the 529 dashboard, and the
bookmarklet import page) work on the acting user. `_can_access()` allows
the owner or any admin. The identity menu binds to `logged_in_user` from
`context_processors.py`, so it always shows who you are, not who you are
acting as (`a468d33`).

**Everyone can view; only admins can edit.** The navigation in `base.html`
shows the catalog pages (Rules, Funds, Virtual Funds, Assumptions) to all
users for read-only review. Views gate mutations with `@admin_required`
(`decorators.py`), explicit `is_admin` checks, and `@require_POST`; a
non-admin POST to an admin route returns 403. The home dashboard shows a
non-admin only the areas they act in: Accounts, Portfolios, History, and
Modeling.

**One shared-write exception.** A 529 portfolio's owner can refresh virtual
fund prices from the education dashboard (`refresh_education_prices`,
`a2fc818`). The feed is public, read-only, and cooldown-gated; editing the
funds stays admin-only.

## Consequences

- An admin can set up and maintain another user's data without knowing
  that user's password, and users can audit the rules and catalogs that
  drive their targets.
- Authorization lives in each view, not in a framework layer. Every new
  mutating or by-ID view must add its own check. Unscoped lookups already
  shipped once and were fixed in `e4b379b` and `5c2f817`;
  `AccessControlTests` guards the known routes.
- Acting as a user leaves no trace. Records an admin creates belong to the
  acted-on user, and there is no audit log of who made a change.
- `selected_user_id` persists for the whole session, so an admin can forget
  they're acting as someone else. Separate identity and selector menus
  reduce, but don't remove, that risk.
- Shared catalogs mean one admin edit changes targets for every user.

## Alternatives considered

- **Hide admin pages from non-admins.** Tried in `a2fc818` and reversed in
  `41928ed`: hiding the pages removed the users' ability to review the
  material that drives their targets, and gating edits in views already
  protects the data.
- **Django groups and permissions.** Unavailable without
  `django.contrib.auth` (see ADR-0006).
- **Admins log in as the user.** Requires sharing passwords or building
  token impersonation, and makes it harder to tell admin actions from user
  actions.
