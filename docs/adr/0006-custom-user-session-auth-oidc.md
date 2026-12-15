# ADR-0006: Custom User model and hand-rolled session auth with optional OIDC

## Status

Accepted, under review (backfilled 2026-12-09)

This ADR records what the code does today. The approach is a candidate for
replacement; see Consequences.

## Context

Glidepath began as a single-user tool. Multi-user support (PR #29,
`3e9a389`) needed per-user data, two roles, and sign-in through a home
identity provider such as Authentik as well as local passwords. Login,
sessions, and role checks followed in `03ea6e3`, and OAuth2/OIDC in
`3b37a3b` and `3f056aa`.

## Decision

Glidepath implements authentication itself instead of using
`django.contrib.auth`.

- **User model.** `glidepath_app.models.User` is a plain `models.Model`
  with a UUID key, `role` (0 = Administrator, 1 = User), `disabled`, an
  optional password hash, and an optional `IdentityProvider` link.
  `django.contrib.auth` isn't in `INSTALLED_APPS`; only its password hashers
  (`make_password`, `check_password`) are used.
- **Sessions.** `login_view` and `oauth_callback` in `views.py` write
  `user_id`, `is_admin`, and display fields into Django's database-backed
  session. `SessionSettings` sets the "remember me" timeout.
- **Enforcement.** `AuthenticationMiddleware` (`middleware.py`) redirects any
  request whose session lacks `user_id`, except the login page, the OIDC
  login and callback paths, and the token-authenticated bookmarklet
  endpoint. `@admin_required` (`decorators.py`) reads `session['is_admin']`.
- **OIDC.** `oauth_login` and `oauth_callback` implement the
  authorization-code flow by hand, with a `state` check, claim extraction by
  configurable JSON path, and a three-step user lookup: provider plus
  external ID, then email, then auto-provisioning if the provider allows it.
  Admins configure providers in Settings.
- **Users** are created with `scripts/manage_user.sh` or the Settings page.

## Consequences

The approach has no dependencies beyond Django and keeps identity-provider
setup in the UI. Against that, the code shows these gaps:

- **Role and disable changes are late.** `is_admin` is cached in the session
  at login. Demoting or disabling a user takes effect only when that session
  ends.
- **No session key rotation at login.** Neither login path calls
  `cycle_key()`, which `django.contrib.auth.login` does to prevent session
  fixation.
- **Email linking trusts the provider.** If no user matches the provider's
  external ID, the callback links any existing user with the same email,
  including a local administrator, without checking `email_verified`.
- **Thin token validation.** The ID token is decoded without signature, `iss`,
  `aud`, or `nonce` checks (a code comment says so). The userinfo fallback
  derives its URL by string replacement on the authorization URL. Receiving
  the token directly from the token endpoint over TLS limits the exposure,
  but this is less than a maintained OIDC client does.
- **No login throttling, MFA, or password reset** for local accounts.
- **No ecosystem.** Django admin, the permissions framework, and packages
  such as mozilla-django-oidc or django-allauth all expect
  `django.contrib.auth`.
- **Hand-rolled means hand-checked.** CSRF validation was off for months
  because `CsrfViewMiddleware` was never added (fixed in `a85720d`, PR #88).

The likely replacement is a custom user on `AbstractBaseUser` registered as
`AUTH_USER_MODEL`, Django's login and logout, and a maintained OIDC library.
Changing the user model on an existing database needs a careful migration,
so that work gets its own ADR, which will supersede this one.

## Alternatives considered

The history doesn't record why `django.contrib.auth` wasn't used. The
options available at the time were:

- **`django.contrib.auth` with a custom `AUTH_USER_MODEL`.** Provides
  sessions, login rotation, permissions, and the admin. It's cheapest to
  adopt before the first migration; the project didn't.
- **A maintained OIDC library** (mozilla-django-oidc, django-allauth, or
  Authlib). Handles token validation, discovery, and nonce. Each assumes
  `django.contrib.auth`.
- **A reverse-proxy auth layer** (for example, an Authentik outpost passing
  a trusted header). Removes login code from the app, but ties deployment to
  that proxy, and the bookmarklet endpoint would need a proxy exemption.
