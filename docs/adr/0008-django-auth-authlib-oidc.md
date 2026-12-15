# ADR-0008: Django's auth framework, with Authlib for OIDC

## Status

Accepted (2026-12-15)

Supersedes [ADR-0006](0006-custom-user-session-auth-oidc.md).

## Context

[ADR-0006](0006-custom-user-session-auth-oidc.md) records Glidepath's
hand-rolled authentication. Issue #103 lists the gaps that remain: the OIDC
callback links any existing user, admins included, by email alone; the ID
token is decoded without signature, `iss`, `aud`, or `nonce` checks; login
has no throttling and its errors reveal which accounts exist or are disabled;
and a password change neither asks for the current password nor ends other
sessions. The OIDC `redirect_uri` and the bookmarklet submit URL are also
built from the request's Host header.

Some ADR-0006 gaps are already closed: both login paths call `cycle_key()`,
and `AuthenticationMiddleware` reloads the user on every request, so role and
disable changes apply at once (`SessionHardeningTests`).

Passwords are hashed with Django's own `make_password` and the default
hasher, so every stored hash is already in Django's format. OIDC users have
an empty `password`. `User` has a UUID key, and `Portfolio`,
`AccountUpload`, `HistoricalValue`, `HistoricalCashFlow`, and
`AssumptionUpload` point to it.

## Decision

**Glidepath uses `django.contrib.auth` with the existing table.**
`glidepath_app.User` keeps its name, table, UUID key, and foreign keys, and
changes its base class to `AbstractBaseUser`; `AUTH_USER_MODEL` is
`glidepath_app.User`. Keeping the table avoids copying rows and repointing
five foreign keys. `role` and `disabled` stay: `is_active` maps to
`not disabled`, and the two roles from ADR-0007 stay as `role`. Glidepath
doesn't add `PermissionsMixin` or the Django admin.

Django's `login()`, `logout()`, `AuthenticationMiddleware`, and
`LoginRequiredMiddleware` (Django 5.1+) replace the custom middleware and
session keys. The login page, the OIDC paths, and the bookmarklet endpoint
are marked `@login_not_required`.

**Authlib's Django client handles OIDC.** Each `IdentityProvider` gains an
issuer URL; Authlib reads its discovery document and checks the ID token's
signature, `iss`, `aud`, `nonce`, and expiry. Glidepath matches users only
on provider plus `sub`. When no user matches:

- If an account already uses the email, sign-in fails with a generic error.
  A user links an IdP login only from Settings while signed in, which proves
  control of both. Nothing links automatically, admins included.
- Otherwise, if the provider auto-provisions and `email_verified` is true,
  Glidepath creates a regular user.

**django-axes throttles local login,** by username and client IP (an IPv6
/64 counts as one address), plus a higher per-username limit across all
addresses (50 an hour), with attempts stored in the database. Every local login failure shows the same
message; OIDC failures show a generic message and log the detail.

**Password change uses Django's `PasswordChangeForm`,** which requires the
current password. Django ties each session to the password hash, so other
sessions end; `update_session_auth_hash` keeps the current one.

**One configured base URL** (`GLIDEPATH_BASE_URL`) builds the OIDC
`redirect_uri` and the bookmarklet submit URL.

### Migration

1. One release adds `django.contrib.auth` and sets `AUTH_USER_MODEL`. A
   migration adds `last_login`, turns empty passwords into unusable ones,
   and changes the foreign keys to `settings.AUTH_USER_MODEL`.
2. Password hashes carry over unchanged; local users keep their passwords.
3. OIDC users keep `identity_provider` and `external_provider_id`. Where a
   provider's `identity_path` already reads `sub`, they sign in as before;
   otherwise they link once from Settings.
4. Existing sessions lack Django's auth keys, so everyone signs in once.

**Main risk:** Django doesn't support switching `AUTH_USER_MODEL` on a live
database. Reusing the model lowers the risk, but the migration state must
match the schema, and on SQLite altering a foreign key rebuilds the table.
Rehearse `migrate` on a copy of the production database and compare schema
and row counts before release.

### What stays

- **Act-as and view-not-edit (ADR-0007).** `selected_user_id` stays in the
  session; `_acting_user()`, `@admin_required`, and the context processor
  read `request.user`.
- **`SessionSettings` timeout** still sets the session expiry at login.
- **The bookmarklet endpoint** stays public, `@csrf_exempt`, and
  authenticated by `import_token`; it rejects users who aren't active. #104
  owns the token's storage, expiry, revocation, and scope, and encrypting
  `client_secret`.

## Consequences

- Token validation, session binding, and throttling come from maintained
  code. The issue's four gaps close with tests that use `force_login`
  instead of writing `user_id` into the session.
- Authlib validates tokens but leaves user mapping to Glidepath. The linking
  policy is about 100 lines that need careful tests.
- Two dependencies join: Authlib and django-axes. Axes needs the real
  client IP from the proxy; a wrong setting locks out everyone behind it.
- Remaining risk: sustained guessing keeps a username's password sign-in
  locked. Each lock ends an hour after its guesses; OIDC sign-in and
  `axes_reset_username` still work.
- Every user signs in once after the upgrade.
- ADR-0006 becomes `Superseded by ADR-0008` when this ADR is accepted.

Checked on 2026-12-14 (PyPI and source): Authlib 1.9.11 (2026-12-02), Django
client tested against current Django; django-allauth 65.23.1 (2026-12-04),
Django 4.2 to 6.1; mozilla-django-oidc 5.0.2 (2025-12-19), last commit
2026-01, Django up to 5.2; django-axes 9.1.0 (2026-11-22), Django 5.2+;
django-ratelimit 4.1.0 (2023).

## Alternatives considered

- **mozilla-django-oidc** (the issue's suggestion). Supports Django 5.2,
  but configures one provider in settings, skips `aud` and `iss` checks
  (`verify_aud: False`), and matches users by email by default. You'd
  override the parts #103 is about.
- **django-allauth.** Most complete and very active: rate limits, verified
  email, sessions, MFA. It replaces the login and account views, templates,
  and provider setup with its own models, which is more than a household app
  needs.
- **Copy rows into a new user table.** Repoints every foreign key for no
  gain over reusing the model.
- **django-ratelimit or a cache limiter.** django-ratelimit hasn't released
  since 2023; a local-memory cache resets on restart and isn't shared
  between workers.

## Open questions

1. **Is one OIDC provider enough?** Recommendation: keep several; the model
   and Authlib's registry support it at no extra cost.
2. **May an existing local admin link an IdP login?** Recommendation: yes,
   only through the signed-in Settings flow, and keep at least one local
   admin password as a fallback for an IdP outage.
3. **Is one forced sign-in acceptable?** Recommendation: yes; a session
   shim adds code to remove later.
4. **Should identity always be `sub`?** Recommendation: yes; drop
   `identity_path` and keep the email and name paths.
