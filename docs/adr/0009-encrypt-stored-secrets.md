# ADR-0009: Encrypt stored secrets with an environment key

## Status

Accepted (2026-12-15)

## Context

Glidepath stores third-party credentials in SQLite: each OIDC
`IdentityProvider.client_secret` and the four market-data API keys in
`APISettings`. They were plaintext, and the identity provider form rendered the
client secret back into the page. Anyone with a copy of the database file, such
as a backup, had working credentials (issue #104). The app runs as one SQLite
file on one host, with settings from the environment (`.env`, see
`glidepath_project/settings.py`).

## Decision

Glidepath encrypts these values at rest with `cryptography`'s Fernet under keys
from `GLIDEPATH_ENCRYPTION_KEY`.

- **Storage.** `EncryptedTextField` (`glidepath_app/fields.py`) stores
  `enc:<Fernet token>`, or an empty string for "not set". Code reads plaintext;
  `glidepath_app/encryption.py` holds the key handling. A value read from the
  database is written back as the same ciphertext, and `dumpdata` and
  `loaddata` carry ciphertext, never plaintext.
- **Keys.** The variable holds a comma-separated list. `MultiFernet` encrypts
  with the first key and decrypts with any, so rotation is: put the new key
  first, run `manage.py reencrypt_secrets`, drop the old key. The key is
  separate from `SECRET_KEY`, which signs sessions and can rotate for unrelated
  reasons without making stored secrets unreadable.
- **No key.** With `GLIDEPATH_DEBUG=false`, settings refuse to load without a
  valid key, so the app, `migrate`, and every management command stop. In
  development the app falls back to a public, fixed key, so `runserver` and
  the tests need no setup. Those values get their own `enc-dev:` prefix so they
  never pass for real ciphertext; the app logs a warning and the Settings page
  shows a banner. Once a real key is set they read as unreadable until
  `manage.py reencrypt_secrets --from-development-key` moves them.
- **Wrong or lost key.** A value no key decrypts loads as "unreadable" (empty,
  flagged in the settings pages) and saves back unchanged. A key typo never
  destroys stored ciphertext; a lost key means re-entering the secrets.
- **Forms.** Secrets are write-only: the pages show set, not set, or
  unreadable, and an empty submission keeps the stored value.
- **Migration.** `0032_encrypt_existing_secrets` encrypts existing plaintext in
  place. It skips values that are already encrypted, so re-running it is safe,
  and its reverse decrypts back to plaintext.

## Consequences

- With a real key, a copy of the database alone yields no usable credentials.
  Backups must not include the key. The same holds for `dumpdata` output, which
  carries the stored ciphertext; a dump loads only where the same key is set.
- Decrypted values have a redacted `repr`, which keeps them out of `repr()`
  output and `%r` logging, including model and dict reprs. It does not stop
  code that formats a value with `str()` or an f-string, and it does not cover
  every frame variable on Django's debug page (production runs with debug off).
- Operators must set and keep one more variable. Upgrading a production
  instance without it fails at startup, by design.
- Encrypted columns can't be searched or filtered; nothing needs to.
- The key sits in the same environment as the app, so this protects copies of
  the database, not a compromised running host.
- Bookmarklet import tokens aren't encrypted: since #104 the database keeps
  only their SHA-256 (`ImportToken`), with expiry and revocation.

Revisit this if Glidepath moves to a secrets manager or a KMS that can hold the
key outside the host.

## Alternatives considered

- **AES-256-GCM through `cryptography`'s AEAD API.** It offers a larger key,
  but Fernet (AES-128-CBC with HMAC-SHA256) is a vetted, misuse-resistant
  recipe with built-in key rotation. AES-128 is not the weak point for a
  single-host app whose key lives in `.env`.
- **Derive the key from `SECRET_KEY`.** It couples two unrelated rotations:
  changing the session key would make every stored secret unreadable.
- **Require the key only when secrets exist.** Settings load before the
  database is reachable, and a deployment that adds its first API key later
  would fail at save time instead of at startup.
- **Third-party "encrypted field" packages.** Most are unmaintained; the field
  here is a few dozen lines on top of `cryptography`.
