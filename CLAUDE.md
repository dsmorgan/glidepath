# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

Glidepath is a Django web application for managing investment allocation rules (glidepatches) and tracking portfolio drift against them. Originally retirement-only, it now supports **multiple account types** (retirement and education/529) on a shared rule engine, taxonomy, and projection infrastructure — distinguished by an `account_type` flag rather than separate systems.

**Core Functionality:**
- Import glidepath rules from CSV files; visualize them (stacked area, pie) and export back to CSV
- Type portfolios/rule sets/uploads as `retirement` or `education` (529)
- Import brokerage holdings (Fidelity/E-Trade) and NYSaves 529 holdings; analyze current-vs-target drift
- **Virtual funds**: model non-publicly-traded products (529 portfolios) and "explode" them into asset categories via look-through composition
- Education (529) dashboard with a deterministic balance/funding-gap projection
- Admin CRUD for fund providers / virtual funds, with manual price refresh

> See `docs/529-architecture-spec.md` for the multi-account-type design, and the
> **Multi-Account-Type Architecture** section below for the implemented surface.

## Project Structure

### Directory Layout
```
glidepath/
├── glidepath_project/        # Django project configuration
│   ├── settings.py          # Settings (SQLite DB, minimal middleware)
│   ├── urls.py              # URL routing
│   └── wsgi.py              # WSGI application
├── glidepath_app/           # Main application
│   ├── models.py            # Database models
│   ├── views.py             # View logic (upload, export, charting)
│   ├── services.py          # Business logic (import/export)
│   ├── forms.py             # Form definitions
│   ├── health.py            # Public /healthz (database check, no data)
│   ├── auth.py              # Sign-in helpers: axes callables, site_url (GLIDEPATH_BASE_URL)
│   ├── throttle.py          # django-axes handler: per-username limit on top of username + IP
│   ├── oidc.py              # OIDC through Authlib: token checks, sign-in and link rules
│   ├── import_tokens.py     # Bookmarklet import tokens: issue, revoke, authenticate (hashed)
│   ├── import_sources.py    # Bookmarklet import sources: payload checks, rows for each importer
│   ├── bookmarklets.py      # Build/render bookmarklets from static/bookmarklets/*.js
│   ├── year_end_capture.py  # Year-end capture rules, shared by the command and History (#132)
│   ├── tests.py             # Unit tests (plus test_config.py, test_health.py)
│   ├── migrations/          # Database migrations
│   ├── templates/           # HTML templates
│   ├── static/              # Static assets
│   └── management/          # Django management commands
│       └── commands/        # Custom management commands
│           └── manage_user.py  # User administration command
├── scripts/                 # Administration scripts
│   ├── manage_user.sh       # User management wrapper script
│   └── README.md            # Scripts documentation
├── Dockerfile               # Stages: build (deps), dev (docker-compose.yml), prod (default)
├── docker-compose.yml       # Development: source bind-mounted, migrates on start
├── compose.prod.yml         # Production: prod image, gunicorn, DB on a named volume
├── gunicorn.conf.py         # gunicorn settings for the prod image
└── manage.py                # Django management script
```

### Database Models (glidepath_app/models.py)

#### Entity Diagram

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                          ALLOCATION MANAGEMENT                               │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                               │
│  RuleSet                    GlidepathRule              AssetClass            │
│  ────────                   ──────────────             ──────────            │
│  id (PK)                    id (PK)                    id (PK)               │
│  name (UNIQUE)              ruleset_id (FK) ──────→ name (UNIQUE)           │
│                             gt_retire_age                                    │
│                             lt_retire_age                                    │
│                                                                               │
│                    ▲                                                          │
│                    │                                                          │
│                    └────────────┬──────────────────────────────────┐          │
│                                 │                                  │          │
│                                 │                                  │          │
│                         ClassAllocation                  AssetCategory        │
│                         ────────────────                 ──────────────       │
│                         id (PK)                         id (PK)              │
│                         rule_id (FK) ──┐               name                 │
│                         asset_class_id  │               asset_class_id (FK)  │
│                         (FK) ───────────┼──────→        unique: (name,      │
│                         percentage      │               asset_class)         │
│                                         │                                    │
│                                         │                                    │
│                                  ▼      │                                    │
│                         CategoryAllocation               Fund                │
│                         ───────────────────             ─────                │
│                         id (PK)                         id (PK)              │
│                         rule_id (FK)                    ticker (UNIQUE)      │
│                         asset_category_id (FK)──→       name                 │
│                         percentage                      category_id (FK)──→  │
│                                                         created_at            │
└─────────────────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────────────────┐
│                        PORTFOLIO & HOLDINGS MANAGEMENT                        │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                               │
│  User                      Portfolio                   PortfolioItem         │
│  ────                      ─────────                   ─────────────         │
│  id (UUID, PK)             id (UUID, PK)              id (UUID, PK)         │
│  username (UNIQUE)         user_id (FK) ────────┐     portfolio_id (FK)──┐  │
│  email (UNIQUE)            name                 │     account_number     │  │
│  name                      ruleset_id (FK)      │     symbol             │  │
│  identity_provider_id      (FK, nullable)       │     unique: (portfolio,│  │
│  (FK, nullable)            year_born            │     account_number,    │  │
│  role                      retirement_age       │     symbol)            │  │
│  disabled                  created_at           │                        │  │
│  password (internal only)  updated_at           │                        │  │
│  last_login                                     │                        │  │
│  created_at                                     │                        │  │
│  updated_at                                     │                        │  │
│         │                                       │                        │  │
│         │                                       └────────────────────────┘  │
│         │                                                                    │
│         │                          AccountUpload      AccountPosition        │
│         │                          ──────────────     ────────────────       │
│         │                          id (UUID, PK)      id (UUID, PK)          │
│         │                          user_id (FK) ───┐  upload_id (FK) ──┐    │
│         │                          upload_datetime  │  account_number   │    │
│         │                          file_datetime    │  account_name     │    │
│         │                          upload_type      │  symbol           │    │
│         │                          filename         │  description      │    │
│         │                          entry_count      │  quantity         │    │
│         │                                           │  last_price       │    │
│         │                                           │  ... (price data) │    │
│         │                                           │  type             │    │
│         │                                           │  [and more fields]│    │
│         └──────────────────────────────────────────┴──────────────────┘    │
│                                                                               │
└─────────────────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────────────────┐
│                    AUTHENTICATION & CONFIGURATION                             │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                               │
│  IdentityProvider                          APISettings                       │
│  ─────────────────                         ───────────                       │
│  id (UUID, PK)                             id (PK)                           │
│  name (UNIQUE)                             alpha_vantage_api_key            │
│  type (choice: OAuth2/OIDC)                finnhub_api_key                  │
│  issuer                                    polygon_api_key                  │
│  auto_provision_users                      eodhd_api_key                    │
│  client_id                                 updated_at                        │
│  client_secret                                                               │
│  email_path                                                                  │
│  name_path                                                                   │
│  scopes                                                                      │
│  created_at                                                                  │
│  updated_at                                                                  │
│         │                                                                    │
│         └──→ User (identity_provider_id FK)                                 │
│                                                                               │
└─────────────────────────────────────────────────────────────────────────────┘
```

#### Model Descriptions

**RuleSet** - Container for a set of glidepath rules (one row = one CSV import)
- `name`: Unique name for the ruleset
- Related to: GlidepathRule (1:many), Portfolio (1:many)

**GlidepathRule** - An allocation rule for a retirement age band
- `ruleset`: Foreign key to RuleSet
- `gt_retire_age`: Greater than retirement age (lower bound of band)
- `lt_retire_age`: Less than retirement age (upper bound of band)
- Validation: Ages are clamped to [-100, 100], ensures no overlaps/gaps
- Related to: ClassAllocation (1:many), CategoryAllocation (1:many)

**AssetClass** - Top-level asset categories (Stocks, Bonds, Crypto, Other)
- `name`: Asset class name (unique)
- Related to: AssetCategory (1:many), ClassAllocation (1:many), Fund (optional)

**ClassAllocation** - Percentage allocation to an asset class within a rule
- `rule`: Foreign key to GlidepathRule
- `asset_class`: Foreign key to AssetClass
- `percentage`: Decimal percentage (must sum to 100% per rule)
- Unique together on (rule, asset_class)

**AssetCategory** - Subcategories within an asset class (e.g., "Large Cap" under Stocks)
- `name`: Category name
- `asset_class`: Foreign key to AssetClass
- Unique together on (name, asset_class)
- Related to: CategoryAllocation (1:many), Fund (1:many)

**CategoryAllocation** - Percentage allocation to a category within a rule
- `rule`: Foreign key to GlidepathRule
- `asset_category`: Foreign key to AssetCategory
- `percentage`: Decimal percentage
- Unique together on (rule, asset_category)

**APISettings** - Stores API keys and settings for financial data sources
- Singleton table (only one row with id=1)
- `alpha_vantage_api_key`: Alpha Vantage API key
- `finnhub_api_key`: Finnhub API key
- `polygon_api_key`: Polygon.io API key
- `eodhd_api_key`: EODHD API key
- `updated_at`: Timestamp of last update

**Fund** - Stores investment fund information
- `ticker`: Fund ticker symbol (unique)
- `name`: Fund name
- `category`: Foreign key to AssetCategory (nullable, optional)
- `created_at`: Creation timestamp
- Related to: AssetCategory (many:1 optional)

**IdentityProvider** - An OpenID Connect provider (ADR-0008)
- `id`: UUID primary key
- `name`: Provider name (unique)
- `type`: Provider type (currently only OAuth2/OIDC)
- `issuer`: OIDC issuer URL; Authlib reads endpoints and signing keys from its discovery document. Blank only on providers saved before migration 0039, which can't sign in until an admin fills it in
- `auto_provision_users`: Create a regular user on first sign-in (verified email, no account using it)
- `disabled`: Hides the provider and refuses its sign-ins
- `client_id`: OAuth client ID
- `client_secret`: OAuth client secret (encrypted)
- `email_path`: Dot path to the email in the ID token claims (or userinfo)
- `name_path`: Dot path to the name in the ID token claims (or userinfo)
- `scopes`: Space-separated OAuth scopes; must include `openid`
- The redirect URI is `GLIDEPATH_BASE_URL` + `/auth/idp/<id>/oidc/callback` (no trailing slash), not stored
- Related to: User (1:many)

**User** - Stores user account information; Django's `AUTH_USER_MODEL` (`AbstractBaseUser`, no `PermissionsMixin`, ADR-0008)
- `id`: UUID primary key
- `username`: Username (unique)
- `email`: Email address (unique)
- `name`: Full name
- `identity_provider`: Foreign key to IdentityProvider (nullable)
- `external_provider_id`: The provider's `sub` claim for this user - composite key with identity_provider
- `role`: User role (0=Administrator, 1=User; `User.ROLE_ADMIN` / `User.ROLE_USER`)
- `disabled`: Boolean flag for account status; `is_active` is `not disabled`
- `password`: Django password hash; unusable (`!…`) for users without a local password
- `last_login`: Set by Django's `login()`
- `created_at`: Account creation timestamp
- `updated_at`: Last updated timestamp
- **Constraints**: Unique together on (identity_provider, external_provider_id) when both are set
- Related to: IdentityProvider (many:1 optional), AccountUpload (1:many), Portfolio (1:many)

**ImportToken** - A bearer token for one source's bookmarklet import (#104, #128, `import_tokens.py`, ADR-0016)
- `user` (cascade), `created_by` (the user, or the admin acting as them; set null)
- `token_hash`: SHA-256 hex of the token, unique; the plaintext (`gpi_` + `secrets.token_urlsafe(32)`) is never stored and appears only in the response that creates it
- `hint`: the first 6 characters after `gpi_`, shown on the page
- `scope`: one import source, `nysaves_import` or `fidelity_import` (`ImportSource.scope` in `import_sources.py`); `authenticate()` checks it, so a token works only on its source's endpoint
- `created_at`, `expires_at` (`created_at` + `settings.IMPORT_TOKEN_DAYS`, env `GLIDEPATH_IMPORT_TOKEN_DAYS`, default 90, 1–365), `last_used_at`, `revoked_at`
- A token whose `created_by` isn't its `user` (an admin acting as them) works only while that creator exists, is active, and is an admin: `authenticate()` checks it, and `User.save()` revokes such tokens when the creator is demoted or disabled
- Any saved password change revokes the user's own token and the tokens the user created for others: `User.save()` calls `import_tokens.revoke_for_password_change` when `set_password()` ran before it (`_password` is set), which covers Settings, the admin user form, `manage_user`, and `manage.py changepassword`. A hash upgrade at sign-in clears `_password` before saving, so it doesn't revoke
- Rejections of unknown or malformed tokens log at DEBUG (anyone can send them); the rest log at WARNING with ids
- At most one row per user and scope (constraint `one_import_token_per_scope`, migration 0042): `issue()` deletes the user's other token for that scope; `issue()`, `revoke()` and `current()` require the scope (no default); password changes and admin demotion revoke every scope. Migration 0040 dropped the old plaintext `User.import_token` without carrying tokens over (old backups hold them), so users create a new token and drag the Send bookmarklet again

**SignInDeviceFailure** - A failed local sign-in that carried a valid device cookie (`throttle.py`, ADR-0008)
- `user`, `nonce` (the cookie's random nonce), `attempt_time`; rows older than the username window are pruned

**StepUpFailure** - Current-password attempts in one signed-in session (`auth.password_matches`, ADR-0008)
- `user`, `session` (one-to-one with `django_session`, cascade), `attempts`, `last_attempt`; deleted on success or with its session (logout, key cycle, `clearsessions`), never by age

**AccountUpload** - Stores metadata about uploaded account position CSV files
- `id`: UUID primary key
- `user`: Foreign key to User
- `upload_datetime`: Timestamp when file was uploaded
- `file_datetime`: Raw date/time string from CSV file
- `as_of`: When the holdings were valued, parsed from `file_datetime` at import (`file_dates.py`); the upload time when the source has no file date (NYSaves) or the date wasn't recognized
- `as_of_source`: `file`, `upload` (source has no file date), or `unparsed` (flagged in the UI)
- `upload_type`: Type of upload (`fidelity`, `etrade`, `nysaves`)
- `filename`: Original filename
- `entry_count`: Number of positions in the upload
- Related to: User (many:1), AccountPosition (1:many)

**AccountPosition** - Stores individual position records from account CSV uploads
- `id`: UUID primary key
- `upload`: Foreign key to AccountUpload
- `account_number`: Account identifier
- `account_name`: Account name
- `symbol`: Normalized ticker symbol
- `description`: Position description
- `quantity`: Quantity held (string)
- `last_price`: Last trade price (string)
- `last_price_change`: Price change amount (string)
- `current_value`: Current market value (string)
- `todays_gain_loss_dollar`: Daily P&L in dollars (string)
- `todays_gain_loss_percent`: Daily P&L percentage (string)
- `total_gain_loss_dollar`: Total P&L in dollars (string)
- `total_gain_loss_percent`: Total P&L percentage (string)
- `percent_of_account`: Percentage of account (string)
- `cost_basis_total`: Total cost basis (string)
- `average_cost_basis`: Average cost per share (string)
- `type`: Position type (string)
- `quantity_decimal`, `last_price_decimal`, `current_value_decimal`: Decimal (20 digits, 6 places) parsed from the three text columns by `money.parse_amount` in `save()` (migration 0035 filled existing rows). On SQLite they are stored as REAL and keep only 15 significant digits, so `parse_amount` accepts only amounts below 10^12 (`money.AMOUNT_LIMIT`); anything larger, like NaN or infinity, is treated as unreadable. NULL means blank or unreadable text (`--`, `n/a`), never 0. Analysis reads only these; the text columns stay as the brokerage's display/audit copy. `bulk_create()`/`update()` skip `save()`, so set both there.
- Related to: AccountUpload (many:1)

**Account** - One account a user holds, keyed (user, account_number) like every other account reference (#109, ADR-0012)
- `name`, `institution` (the upload type), `account_type`, `last_as_of`: follow the current snapshot
- `tax_type` (blank until #135; `529` for NYSaves), `beneficiary` (NYSaves account name): set when first seen, then left alone; the owner edits the beneficiary on the Accounts page (`edit_account_beneficiary`, POST, owner-scoped)
- Maintained by `account_services.sync_accounts(user)` after every import and upload deletion; positions still key on `account_number` and don't link to it
- Related to: PortfolioAccount (1:many)

**Upload replacement (#120, ADR-0012)** - `account_services.replace_superseded_uploads()` runs inside each importer's transaction (`import_fidelity_csv`, `import_etrade_csv`, `ingest_nysaves_rows` are `@transaction.atomic`), just before the new upload is created; it never keys on `filename`. It deletes an earlier upload only if it has the same user, `upload_type` and `as_of_source`, holds no account missing from the new upload, and has the same data date: equal `as_of` for `file`; equal `file_datetime` text for `unparsed` with a date line; for `upload` (NYSaves) and `unparsed` with no date line (`has_no_date_line`: empty or `DATE_NOT_FOUND`), an `as_of` on the same local (`TIME_ZONE`) calendar day. A no-date-line file never matches one with a date line. The count deleted shows in the result: `upload.replaced_uploads` (Fidelity/E-Trade), `result['replaced']` (NYSaves), the bookmarklet's `replaced`/`replaced_note`, via `replaced_note()` ("Replaced 1 earlier upload of the same data.").

**Multi-file upload (#130)** - `upload_batch.py`: the Accounts page takes up to `MAX_FILES` (10) files in one POST (`files`; no type dropdown). `detect_upload_source(content)` reads headers only (E-Trade: a `Symbol` + `Value $` row near the top; Fidelity: first row has Account Number, Symbol, Quantity and Current Value, and no Run Date or Action; NYSaves: Account Number + Portfolio Name + Units), never the filename; no match or two matches = the file is reported and nothing is stored. `import_files` runs each file through its importer in its own transaction (one bad file never stops the rest) and returns per-file dicts (source, message with `replaced_note`, warnings, error) plus `portfolio_ids` (the acting user's portfolios whose `portfolio_membership(...).accounts` meet an account from a successfully imported file). The view stores that in `session['accounts_upload_results']` (no file contents) and redirects (PRG); the next GET pops and shows it once with "Review drift for N affected portfolios" links to `portfolios/?portfolio=<id>`. Limits: `MAX_FILES` 10 per upload, `MAX_FILE_BYTES` 1 MB per file (checked by `file.size` before reading; an oversized file is reported and skipped), `MAX_BATCH_BYTES` 5 MB per batch (the view refuses the whole batch), because each import holds the SQLite write lock. Too many files, none or an oversized batch: `session['accounts_error']`. Fidelity needs Account Number, Symbol, Quantity and Current Value and is rejected with a "transaction history" error when the header has Run Date or Action; the header is the first physical line (as the importers read it), E-Trade is looked for in the first 40 lines. Unexpected importer errors log `user`, `source` and exception class only. The stored results carry `user_id` and `created_at` and show only to the same acting user within 5 minutes. `django.contrib.messages` is not installed, so the session is used directly. **Accounts another institution holds (#198)**: in one `transaction.atomic()`, `import_one` reads `import_sources.current_institutions(user)` before the importer (whose `sync_accounts` would already show the new institution), runs the importer, then `import_sources.institution_holders()` (the rule behind the bookmarklet's `institution_conflicts()`) on the stored numbers with those pre-import institutions; if any number belongs to the acting user under another institution and the POST has no `confirm_move` value for it (`move_key`: `<source>:` + a `salted_hmac` of user id, source and full number, so each account has its own and the page never holds the number), it rolls back (including any #120 replacement), logs user id, source and count, and reports the file with `moves` (masked ending, old and new institution; the account name only when two moves share an ending); the report's `moves` render a confirmation form (one unticked checkbox per account, file input, "Upload again"). Confirmations live only in that POST, never in the session. A confirmed file imports; its message says which accounts now come from the new source (later uploads and that source's bookmarklet update them without asking, while the old source is refused or asks) and which keep a newer snapshot from the old one (ADR-0012), so the new source still asks next time.

**Current holdings (ADR-0012)** - `account_services.current_uploads(user, account_numbers)` picks each account's snapshot by latest `as_of`, upload time breaking ties; an `unparsed` upload wins only if uploaded after the newest dated one (`newest_snapshot`). Every "latest holdings" path uses it (analysis, rebalance, modeling, History live point, 529 dashboard, year-end capture by `as_of`). `get_portfolio_analysis` returns `holdings_as_of` (per account: date, source, age, stale), `as_of` (the oldest snapshot) and `as_of_stale`; snapshots older than `file_dates.STALE_AFTER_DAYS` (30) are flagged wherever current values show. `missing_from_newer_exports` flags (but still counts) an account a newer same-institution export left out while listing one of its old export-mates (`holdings_as_of[].missing_from`, `as_of_missing`).

**Portfolio** - Stores portfolio configurations for grouping account positions
- `id`: UUID primary key
- `user`: Foreign key to User
- `name`: Portfolio name
- `ruleset`: Foreign key to RuleSet (nullable, optional)
- `year_born`: Birth year for target allocation calculation
- `retirement_age`: Target retirement age for allocation
- `created_at`: Creation timestamp
- `updated_at`: Last updated timestamp
- Unique together on (user, name)
- Related to: User (many:1), RuleSet (many:1 optional), PortfolioItem (1:many), PortfolioAccount (1:many)

**PortfolioItem** - A symbol-level member: one holding (account + symbol) the portfolio includes. Holdings the account gains later are not included (they are warned about instead); existing portfolios kept these rows unchanged when whole-account membership arrived (#113)
- `id`: UUID primary key
- `portfolio`: Foreign key to Portfolio (`related_name="items"`)
- `account_number`: Account identifier
- `symbol`: Ticker symbol
- Unique together on (portfolio, account_number, symbol)
- Related to: Portfolio (many:1)

**PortfolioAccount** - A whole-account member (#113, migration 0038): every position in the account's current snapshot counts, including funds bought later
- `portfolio`: Foreign key to Portfolio (`related_name="account_members"`); `account`: Foreign key to Account (`related_name="portfolio_memberships"`)
- Unique on (portfolio, account); the account must belong to the portfolio's owner (views only offer the owner's accounts; `portfolio_membership` ignores a row that crosses owners)
- A whole-account row supersedes any PortfolioItem rows for the same account (the edit view removes them on save)

**Portfolio membership (#113, ADR-0013)** - `account_services.portfolio_membership(portfolio)` returns a `Membership` (`whole` account numbers, `symbols` {account: symbols}); `member_holdings(portfolio, upload_type=None)` resolves it against each account's current snapshot into `included` and `excluded` positions (excluded = holdings of a symbol-level member account the portfolio leaves out, pending activity aside); `member_pairs` gives the (account, symbol) pairs (items plus whole accounts' current holdings). Consumers: `analyze_portfolio` (drift, totals, `holdings_as_of`; returns `excluded_holdings` and an "in no portfolio" warning for excluded holdings no other portfolio of the owner covers, shown on the portfolio, 529 dashboard and modeling pages), rebalance and modeling through it, the 529 dashboard holdings and both provider lookups (`member_holdings(..., upload_type='nysaves')`), and `history_service` (values and cash flows by member, #114, ADR-0015; see History & Benchmarks). The Portfolios page also lists accounts with holdings that are in no portfolio.

### Multi-Account-Type Architecture (Retirement, Education / 529)

Portfolios, rule sets, and account uploads carry an `account_type` — `retirement`, `education`, or `general` (module-level `ACCOUNT_TYPE_CHOICES` in `models.py`). The rule engine, asset taxonomy, and projection infrastructure are shared; the flag selects terminology and the time-window anchor.

**Unified glide-path time axis (important).** A rule band's `gt_retire_age`/`lt_retire_age` are *years relative to the milestone*: **negative = before the milestone (accumulating, aggressive), `0` = the milestone, positive = after (drawing down, conservative)**. The milestone is retirement for retirement portfolios and **college enrollment** for education ones. Both account types resolve the active band with one formula in `get_portfolio_analysis`:

```
time_window = current_year - year_born - age      # age = retirement_age OR enrollment_age
```

(The field names `gt_retire_age`/`lt_retire_age` are historical; for education read them as "years from enrollment.")

#### New models
- **FundProvider** — an institution offering non-public funds (e.g. a 529 plan). `slug` unique (e.g. `nysaves`), `price_scraper` (dispatched by `scraper_service`), `last_price_refresh` (price-refresh cooldown stamp).
- **VirtualFund** — a non-publicly-traded product (e.g. a NY 529 portfolio). `provider` FK, `slug` unique per provider, `unit_price`/`price_as_of`, `is_active`. `composition_total()` sums its composition. A refreshed `unit_price` revalues holdings (ADR-0014, below). `accepted_unit_price`/`accepted_price_as_of`/`price_accepted_at` (migration 0043): a price an admin accepted past the 25% bound (an admin can revoke it, #199); `price_accepted` is True while it is the current price.
- **VirtualFundComposition** — the asset-category breakdown for a virtual fund; percentages must sum to 100. `(virtual_fund, asset_category)` unique.

#### Additions to existing models
- **RuleSet / AccountUpload / Portfolio** — `account_type`.
- **Portfolio** — education fields: `enrollment_age` (the glide path's year 0), `college_duration_years`, `annual_withdrawal`, `annual_contribution`, `return_assumption`. `years_to_enrollment` is a **derived property** (`year_born + enrollment_age - current_year`), not a stored column.
- **AccountUpload** — `fund_provider` FK (set for virtual-fund uploads); `nysaves` upload type.
- **AccountPosition** — `virtual_fund` FK (set when a holding maps to a virtual fund); `price_as_of` (migration 0043): the date of the stored fund price a NYSaves row without a Unit Price was valued at, NULL meaning the holdings date (ADR-0014).
- **Fund** — `preference` (display/recommendation priority; 1–10 = recommended), with `is_recommended` / `get_sort_preference` helpers.

#### Services
- **account_services.py** — `parse_nysaves_csv()` parses a NYSaves holdings export and matches portfolio names to seeded VirtualFunds by normalized name (surfacing unmatched/unvaluable rows rather than importing them as $0). `explode_virtual_fund()` / `resolve_position_asset_categories()` do the look-through: a virtual fund's value is distributed across `AssetCategory` per its composition. `analyze_portfolio()` handles both real tickers and virtual-fund explosion plus the unified time-window above, all money in Decimal; `get_portfolio_analysis()` is the same dict converted by `float_payload()` for the Chart.js payloads and Monte Carlo (the only float boundary). Holdings whose `current_value_decimal` is NULL are left out of every total, listed in `unvalued`, and shown as a warning on the portfolio, 529 dashboard, and modeling pages and as a rebalance note.
- **Current value (#112, ADR-0014)** — `value_position(position)` returns a `Valuation` (`value`, `quantity`, `price`, `priced_as_of`, `source` `refreshed`/`imported`, `note`). A virtual-fund holding is worth `quantity_decimal` × `VirtualFund.unit_price` when `price_as_of` is a later local day than the imported value's price date (`AccountPosition.price_as_of`, else the upload's `as_of`); otherwise, and for real tickers (no ticker prices are stored), the imported value stands. A newer price is refused with a warning note (only when the holding has an imported value) when it is dated after today, the units are unreadable, or it is more than `PRICE_CHANGE_LIMIT` (25%) from the imported price (value / units, else `last_price_decimal`): "price looks wrong", or "re-import to use it" when the import is more than `PRICE_GAP_REIMPORT_DAYS` (90) older than the price. `Valuation.refused` gives the reason as a code (`future`/`units`/`limit`; for `limit` also `reference`, `reference_day`, signed `change`). Admin override: `pending_price_changes(funds)` lists funds whose current price some current holding (any user, `current_uploads`) refuses only for the limit; `accept_fund_price(fund_id, price, day)` records it in the fund's accepted fields only if it is still the stored, dated, not-future price. `revoke_fund_price(fund_id, price, day)` clears them only if they still hold that accepted price and date (#199). A price within the limit of an accepted price dated after the holding's imported price (and not after the price) is used. The notes are in the analysis `warnings` and `price_notes` (`get_balance_info` passes them to the modeling page). `analyze_portfolio` (so drift, totals, rebalance, modeling, the 529 projection and the live history point), `uncovered_holdings`, `resolve_position_asset_categories` and the 529 dashboard holdings all use it; nothing is written back, and year-end capture keeps imported values. Symbol rows carry `priced_as_of`/`price_source`; `holdings_as_of` rows and the analysis carry `priced_as_of` (oldest refreshed price date, None when all imported) and `priced_partly` ("some holdings priced as of …"). Stale flags still go by the holdings date. The portfolio create/edit membership picker deliberately shows imported values (it lists what the snapshot holds).
- **scraper_service.py** — `refresh_virtual_fund_prices(provider_slug)` updates VirtualFund unit prices via a provider-specific scraper in the `SCRAPERS` registry (NYSaves uses the acs529 JSON API). A feed row without a price date stores `price_as_of = None` (listed in the result's `undated`; it revalues nothing) but still counts as updated. The result's `over_limit` names the provider's pending funds (`pending_price_changes`; logged by fund id). `last_price_refresh` is stamped **only when ≥1 fund updates**, which drives a 1-hour UI refresh cooldown. `_normalize_name()` bridges feed-vs-catalog naming.
- **education_projection.py** — `calculate_education_projection(portfolio)` produces a deterministic year-by-year accumulation→withdrawal balance trajectory, funding gap, and `calculate_required_contribution()` back-solver. The deterministic analogue of `monte_carlo.py` for retirement.

#### Views & UI
- **Bookmarklet imports** (#104, #128, ADR-0016) — `bookmarklet_import` (`/import/<source>/`, `nysaves_import` for NYSaves) is the token page for one source: create (step-up) / replace / revoke that source's token, and the Send bookmarklet rendered with `bookmarklets.render()` (token and submit URL filled in with `escapejs`). `bookmarklet_import_submit` (`/import/<source>/submit/`, `nysaves_import_submit` keeps the old URL) takes `{token, accounts: [{account_number, account_name, positions}]}` or, for NYSaves only (`ImportSource.single_account_shape`), the single-account shape: 64 KB cap (declared `CONTENT_LENGTH` checked before the body is read), token for that source's scope, `import_sources.submitted_accounts()` (numbers cleaned with `clean_account_number`; blank, duplicate or over-50-character numbers, over 50 accounts or over 1,000 positions are a 400 before anything is written), `institution_conflicts()` (a number the user already holds under another institution, by `Account.institution` on a row with `last_as_of` set or positions of another upload type than `ImportSource.upload_type`, refuses the whole post, unless the account's current snapshot is already this source's (`Account.institution` equals the upload type, `last_as_of` set: an account that moved, #198): ADR-0016; CSV uploads apply the same rule with a per-account confirmation, #198; the check, preview and ingest share one `transaction.atomic()`, IMMEDIATE on SQLite, so nothing claims a number in between), `omitted_from_latest_export()` (masked endings of accounts in the latest dated export of that type that the post leaves out, as `omitted`/`omitted_note`), then, unless the body has `preview: true` (which returns the counts, stores nothing and logs ids and counts at INFO), the source's `ingest` (`ingest_nysaves_rows`, or `ingest_fidelity_rows`, which maps positions onto the Fidelity CSV columns and stores them like `import_fidelity_csv` with `as_of_source='upload'`). Responses carry CORS headers; logs carry the source, user id and upload id. The token-section partial is `_import_token.html` (confirm prompts through `data-confirm`), the bookmarklet wiring `_bookmarklet_script.html`. The Fidelity bookmarklet is unverified against Fidelity's real page.
- **education_dashboard** (`/portfolios/<id>/education/`, name `education_dashboard`) — holdings sourced from each account's current `nysaves` snapshot (latest `as_of`, shown per holding), valued by `value_position` with the price used and its date and source (refreshed or imported), read-only current-vs-target drift, and the projection table/chart. Owner-scoped (admins may act as a selected user).
- **Virtual Funds admin** (`/virtual-funds/…`: `virtual_funds_view`, `fund_provider_detail`, `virtual_fund_detail`, `refresh_provider_prices`, `accept_fund_prices`, `revoke_fund_prices`, deletes) — admin-only CRUD for providers/funds/compositions plus the manual "Refresh Prices" trigger (cooldown-gated; composition formset validates sum-to-100). Each provider shows "Price changes to accept" (`pending_price_changes`): admins tick funds and POST `accept_fund_prices` (`accept` = `<fund id>|<price>|<date>` as shown; a changed price is refused, ids-only log). The list is built from every user's holdings, so it is computed and rendered for admins only. `_refresh_provider_with_cooldown(provider, is_admin, portfolio)` names pending funds to admins and points them to the page; a 529 owner gets only a generic "waiting for an admin" notice, and only when one of the portfolio's own holdings refuses a price for the limit (`_holdings_refuse_for_limit`, read after the refresh). `accept_fund_price` also refuses a price at or below zero. "Accepted prices" (admins only, `accepted` in the context) lists each fund's acceptance (price, its date, when) with a Revoke button: POST `revoke_fund_prices` (`revoke` = `<fund id>|<accepted price>|<accepted date>`, confirmed through `data-confirm`) calls `revoke_fund_price`, which clears the three accepted fields only if they still match (else `stale`; `none` when there is no acceptance), so the 25% check against imported prices applies again; ids-only log. The "(accepted by an admin)" marker shows to admins only.
- **Rules page** relabels the time-window fields and the chart's milestone marker by account type (retirement → "Retirement"; education → "Enrollment"), driven by `window.glidepathConfig`.
- **Portfolio create/edit** — an account-type selector toggles retirement (Year Born + Retirement Age) vs education (Year Born + Enrollment Age + funding fields); initial visibility is rendered server-side from `account_type`. Members are picked per account in `_membership_picker.html` (`views._membership_groups`): a `mode-<account id>` radio (not included / whole account / chosen holdings) and `selected_items` checkboxes listing the account's current holdings plus any chosen symbol it no longer holds. `_posted_membership` accepts only the owner's accounts; `_save_membership` replaces the members in one transaction.

#### Management commands
- `refresh_fund_prices` — refresh virtual-fund prices for active providers; exits non-zero when a provider fails or has active funds but updated none. `run_scheduler` runs it nightly.
- `verify_compositions` — audit that every VirtualFund's composition sums to 100%.
- `capture_year_end_values` — snapshot each account's year-end value into `HistoricalValue` for a year (default: last year; never overwrites). Uploads are position exports valued at their `as_of` (file date), so per account it uses the usable upload whose `as_of` is closest to midnight Jan 1 (newest on/before Dec 31, or earliest January one if closer; blank/≤0/unparseable totals fall through to the next-closest). `run_scheduler` runs it Jan 8–21: until Jan 20 it skips accounts whose best upload is >7 days away (waiting); Jan 21, `--final` or `--year` record the best available. Skips accounts a newer same-institution export in the window left out (closed or rolled over) unless `--final`. Exits non-zero when it recorded a gap over 7 days. Next to each account entry it records, in one transaction, one holding entry (account + symbol) per symbol totaling above zero from the same upload (no blank symbols or pending activity; prints the difference when they don't add up to the account value); an account that already has its account entry gets its missing holding entries only, from an upload within 7 days that no newer export left out and, once it has some, whose total matches the account entry (otherwise it prints why; existing holding values that differ from the upload are kept and counted) (#114); `--holdings-only` does only that (backfill for years captured before #114). An upload totaling zero or less for an account prints a line (masked account, upload id) and is counted in the summary. The rules live in `year_end_capture.py` (#132), which the History page's capture action shares: `plan_account` decides per account without writing (statuses `record`, `top_up`, `existing`, `no_upload`, `unusable`, `left_out`, `waiting`; `take_far` = `--final`/`--year`/Jan 21+, `take_left_out` = `--final`) and `write` records a plan; the command only prints and counts (output unchanged by #132). An entry that appears between the command's plan and its write (the History page, a manual entry) rolls back that account only, prints a line and counts as already existing.
- `backup_db` / `restore_db` — verified SQLite online backups with retention (snapshot + integrity check in a `.staging` file next to the DB, then a hash-verified byte copy to the backup dir, so SQLite never opens files on the share), and restore (keeps the current DB as `.pre-restore-<time>Z`, raw bytes if it is corrupt). See README "Backing up the database".
- `build_bookmarklets` — writes each `static/bookmarklets/<name>.js` to `static/bookmarklets/built/<name>.txt` as a `javascript:` URL (`bookmarklets.build`: drops blank and `//` lines and indentation, percent-encodes `%` and line breaks); `--check` exits non-zero when a built file is stale. Run it after editing a bookmarklet and commit both files.
- `run_scheduler` — the sidecar job loop (backup, clearsessions, year-end capture, price refresh); each job runs as a `manage.py` child process with a time limit. See README "Scheduled jobs".

### History & Benchmarks (year-end series)

Everything is **yearly, valued as of Dec 31** — one value per year per series.

- **HistoricalValue** — a year-end value for a (user, year): an **account entry** (account_number only), a **holding entry** (account_number + symbol, recorded by capture) or a **fund entry** (symbol only, a user-wide total for backfills); the check constraint (migration 0041, whose reverse refuses while holding entries exist) requires at least one. Values may be 0 (emptied or closed account), never negative. Holding entries are parts of the account entry and never stand in for it; they are a *complete* list only when the account entry exists and they add up to it apart from capture's leftovers (`_complete`). Portfolio-year totals follow members (ADR-0015, `history_service._portfolio_series`): a whole-account member counts its account entry only; a symbol-level member account counts its account entry in years the portfolio held every holding, judged per year from that year's complete holdings, else the upload closest to that year end within `YEAR_END_EVIDENCE_DAYS` (31) of it (`_coverage`; cash-like, pending and $0 positions ignored), and with no evidence counts it as *approximate*. Otherwise member symbols use holding entries, "not held" when the evidence shows it (never $0), else fund entries (once per symbol, skipped when any account has a holding entry for that symbol and year), else missing; an unused account value is reported (`hidden`). A zero total shows no value.
- **HistoricalCashFlow** — contribution/withdrawal line items per year, entered at any granularity (per account, per semester, per gift) with optional `account_number` and `label`; the UI shows per-year totals. A portfolio counts an account's rows only in years it held the whole account (same per-year rule); others are left out and named (`left_out_flows` {account: years}), and the benchmark is hidden (`benchmark_status = 'hidden_flows'`) when they fall after its start. Unattributed rows appear only in user-level totals on the History page.
- **Incomplete years** — a member (whole account, or one symbol of a symbol-level account) exists from its first to last year of evidence (a value, an upload where it has a positive value, or an account value, holding entries or cash flow showing the account existed); a completed year in that span without a value is flagged "partial" with the missing members (`rows[].incomplete`/`missing`, `incomplete_years`), gap years included, never the current year. `flow_adjusted_benchmark(..., incomplete_years)` starts at the first unflagged year above zero (`benchmark_start`; `benchmark_status` explains a late or missing start).
- **Benchmark / BenchmarkValue** — shared reference indexes (S&P 500 seeded 1995–2025 by migration 0029); admin-edited on the History page, visible to all.
- **history_service.py** — `portfolio_year_end_values`, `portfolio_cash_flows`, `household_year_end_totals` (History page: each account once through its account entry, plus fund entries without a same-year holding entry for the symbol, `fund_overlaps` warned; same flags), `flow_adjusted_benchmark` (simulates "same dollars in the index": starts at the first complete tracked value, applies the portfolio's actual net flows at each year-end while growing at index returns), `portfolio_history` (chart-ready rows; appends the live current value as a "today" point).
- **History page** (`/history/`, name `history`, in nav + home) — owner-scoped entry of values (account, holding or fund) and flows (single `history_view` with POST `action`s; holding values listed in a folded table per year, delete confirmed via `data-confirm-delete`), plus the benchmark series (admin mutations 403 for others). Batch CSV import for both: `history_csv_upload` (Year/Type/Account/Symbol/Label/Amount; all-or-nothing, values update-or-create, exact-duplicate flows skipped) and admin-only `benchmark_csv_upload` (Benchmark/Year/Value; creates benchmarks, clears provisional flags); downloadable templates at `history_csv_template` / `benchmark_csv_template`.
- **Year-end capture on the History page** (#132) — `history_capture` (GET `/history/capture/?year=`, read-only) previews `year_end_capture.plan_user` for the acting user: per account (masked `…1234`, name) the result, the upload used and its days from Dec 31, the value, the holding values to add, passed-over uploads and why an account is skipped. Years: last year plus earlier years with an upload in their window (`capture_years`), never the current one. Same rules as the scheduled run: `waiting_rule_applies` (last year, before Jan 21) makes far accounts wait; left-out accounts always wait; before Jan 8 (`before_capture_window`, last year) every write becomes `early` (an early-January upload may still be closer, and nothing is overwritten); all three get a "Record anyway" checkbox (`record_anyway` = `account_key`, a `salted_hmac` of user id and number). `history_capture_confirm` (`@require_POST`) plans again inside one `atomic()` and refuses with a fresh preview (409) unless `fingerprint` (SHA-256 over every plan field shown) still matches and every ticked key is an opt-in account; then, in the same transaction, it checks `still_unwritten` for each plan and writes (never overwrites), logs ids and counts, and redirects to History with a message. History shows a January banner (`sync_board.year_end_prompt`, id `history-year-end-prompt`) linking to the preview; the Home prompt links there too.
- **Live benchmark fetch** — `Benchmark.lookup_ticker` (S&P 500 seeded `^GSPC`) + an admin "Fetch current value" action pulls today's index price via yfinance (the only configured source with free index data) into the CURRENT year's `BenchmarkValue` flagged `is_provisional` (+`as_of`); a manual set or CSV row replaces it and clears the flag. Provisional years render "(est.)" on the portfolio history table.
- **Portfolios page** — a History section (chart + table) renders when the selected portfolio's accounts have history; `?benchmark=<id>` picks the overlay index.
- **529 recommendations** — education portfolios' buy suggestions list active VirtualFunds containing the category, ranked by `VirtualFundComposition.preference` (1–10, optional) then composition %; the Virtual Funds page shows a per-provider funds × categories coverage matrix.

### Key Business Logic (glidepath_app/services.py)

**import_glidepath_rules(file_obj)** - CSV import engine
- Parses CSV with required columns: `gt-retire-age`, `lt-retire-age`
- Supports asset class columns (Stocks, Bonds, Crypto, Other)
- Supports category columns in format `ClassName:CategoryName`
- Validates:
  - Categories must match their asset class allocations
  - No gaps or overlaps in age bands (must cover -100 to 100)
  - Class + category allocations sum to 100%
- Returns created RuleSet object
- Uses atomic transaction for data consistency

**export_glidepath_rules(ruleset)** - CSV export engine
- Generates CSV with all rules and allocations
- Omits asset classes/categories with 0% allocation
- Maintains column order: ages, then classes, then categories

**Percentage Parsing (_parse_percent)**
- Handles percent signs, decimals, empty values
- Rounds to 2 decimal places using ROUND_HALF_UP

### View Layer (glidepath_app/views.py)

**upload_rules(request)** - Main view for rule management
- GET: Shows upload form and current rules
- POST with file: Imports new ruleset
- POST with delete: Removes a ruleset
- Generates three chart datasets from rule data:
  - `class_chart`: Stacked area chart by asset class
  - `category_chart`: Stacked area chart by category
  - `class_pie_chart`: Pie chart for age -7 (example age)
- Returns full HTML template on GET, partial template for HTMX requests

**export_rules(request)** - CSV download endpoint
- Returns CSV file with filename matching ruleset name

**Chart Building (_build_chart_data)** - Data transformation for visualization
- Converts database rules into Chart.js compatible JSON
- Labels include "earlier" (-100) and "later" boundaries
- Uses color generation with cycling defaults and HSL fallback
- Lightens colors for category-level breakdown

## Common Development Commands

`docker-compose.yml` is the development setup: it builds the Dockerfile's `dev`
stage, mounts the checkout at `/app`, and migrates on every start. The
production setup is `compose.prod.yml` (the `prod` stage: gunicorn as UID
10001, static files collected at build time, database on the
`glidepath-prod_glidepath-data` volume, migrations only as an explicit release
step). It runs as its own compose project (`name: glidepath-prod`), so it never
touches the dev container; see "Running in production" in README.md.

```bash
# Start development server (with auto-reload and migrations). --force-recreate
# matters under podman-compose, which otherwise keeps the old container (and
# image) when only the image changed.
docker-compose up --build --force-recreate

# Access the app at http://localhost:8000/

# Run tests
docker-compose run --rm web python manage.py test

# Run a specific test
docker-compose run --rm web python manage.py test glidepath_app.tests.ImportRulesTests.test_import_sample_csv

# Apply migrations
docker-compose run --rm web python manage.py migrate

# Create superuser (if needed for admin access)
docker-compose run --rm web python manage.py createsuperuser

# Django shell (interactive Python with Django context)
docker-compose run --rm web python manage.py shell

# View SQL for a migration
docker-compose run --rm web python manage.py sqlmigrate glidepath_app [migration_number]

# Build and smoke-test the production image locally
GLIDEPATH_BUILD_COMMIT=$(git rev-parse --short HEAD) docker compose -f compose.prod.yml build
docker compose -f compose.prod.yml run --rm web python manage.py migrate
docker compose -f compose.prod.yml up -d --force-recreate
curl -H 'Host: localhost' http://127.0.0.1:8000/healthz   # needs localhost in GLIDEPATH_ALLOWED_HOSTS
```

## User Administration

### Managing Users with the Admin Script

The `scripts/manage_user.sh` script provides a secure way to create and manage internal user accounts. This is essential for initial system setup when authentication is enabled.

**Create an admin user:**
```bash
./scripts/manage_user.sh \
  --username admin \
  --email admin@example.com \
  --role admin \
  --name "System Administrator"
```

**Create a regular user:**
```bash
./scripts/manage_user.sh \
  --username john \
  --email john@example.com \
  --role user \
  --name "John Doe"
```

**Update existing user (change password/role):**
```bash
./scripts/manage_user.sh \
  --username john \
  --email john@example.com \
  --role admin
```

The script will:
- Prompt for password securely (hidden input)
- Require password confirmation
- Hash passwords using Django's secure password hashing (PBKDF2)
- Create internal users only (not linked to OAuth providers)
- Enable users by default
- Report whether user was created or updated

**Container Runtime Support:**
The script automatically detects and uses available container runtimes in priority order:
1. docker-compose
2. podman-compose (works on systems using Podman)
3. docker (direct commands, builds image if needed)
4. podman (direct commands, builds image if needed)
5. python3 (fallback with warning)

No local Python installation required when using containers.

See `scripts/README.md` for complete documentation.

**Django management command:**
```bash
# Via Docker Compose
docker-compose run --rm web python manage.py manage_user \
  --username admin \
  --email admin@example.com \
  --role admin \
  --name "Admin User"

# Via Podman Compose
podman-compose run --rm web python manage.py manage_user \
  --username admin \
  --email admin@example.com \
  --role admin \
  --name "Admin User"

# Via direct Podman
podman run --rm -it -v $(pwd):/app:z -w /app glidepath-web \
  python manage.py manage_user \
  --username admin \
  --email admin@example.com \
  --role admin

# Locally (if Django environment is set up)
python manage.py manage_user \
  --username admin \
  --email admin@example.com \
  --role admin \
  --name "Admin User"
```

## Architecture Notes

### Age Band Model
- Ages are stored as integers representing "years to/from retirement"
- Negative values represent "before retirement" (-100 = very young)
- Positive values represent "after retirement" (100 = very old)
- Bands are defined by `gt_retire_age` to `lt_retire_age`
- The full spectrum must be covered with no gaps or overlaps

### Two-Level Allocation
The system supports both broad (asset class) and detailed (category) allocations:
1. **Class level**: Direct percentages for Stocks, Bonds, Crypto, Other
2. **Category level**: Subcategories within each class (e.g., Stocks:Large Cap, Stocks:Small Cap)

When both are present, category allocations must sum to match their parent class allocation.

### CSV Format
```
gt-retire-age,lt-retire-age,Stocks,Bonds,Stocks:Large Cap,Stocks:Small Cap
-100,0,70,30,50,20
0,100,30,70,15,15
```
- Headers are normalized (spaces around colons removed)
- Percentages can include or omit the `%` symbol
- Zero percentages are omitted from exports
- Missing allocations default to 0%

### Frontend (HTMX)
- The `upload_rules` view detects HTMX requests and returns partial HTML (`rules.html`) instead of full page
- This enables dynamic rule list updates without full page reloads

## Version

`__version__` lives in `glidepath_project/__init__.py` (bumped by the release recipe, tagged `vX.Y.Z`). The build commit comes from `GLIDEPATH_BUILD_COMMIT`, else `.git` at the project root (read without git); `glidepath_app/version_info.py` caches it, and the `glidepath_version` context processor shows it only to signed-in users (nav brand title, Settings footer).

## Testing Strategy

Tests in `glidepath_app/tests.py`:
- **test_import_sample_csv**: Validates import of sample CSV file and data creation
- **test_import_normalizes_and_export_skips_zero**: Verifies CSV normalization and export filtering
- **test_unique_ruleset_names**: Confirms duplicate ruleset naming with numeric suffixes
- **test_missing_years_raise_error**: Validates age band coverage validation
- **test_overlapping_years_raise_error**: Validates no overlapping age bands

Multi-account-type / 529 coverage (same file):
- **NYSavesParserTests** — NYSaves holdings parsing, name matching, price fallback, unmatched/unvaluable handling
- **PortfolioAnalysisTests** — virtual-fund composition explosion; education vs retirement target resolution via the unified time window
- **EducationProjectionTests** — accumulation/withdrawal projection, funding gap, required-contribution back-solver, dashboard render + owner scoping
- **EducationConventionTests** — the unified sign convention both directions, derived `years_to_enrollment` property, seeded-example bands, sample-CSV import, and rules-page chart config per account type
- **EducationRulesetTests** — account-type on import + example seed
- **VirtualFundAdminTests** — admin CRUD for providers/funds/compositions and price-refresh cooldown
- **AccessControlTests** — owner-only scoping (IDOR hardening) on portfolio/upload routes
- **MonteCarloRetirementTimingTests** — simulation for users at/past retirement age (drawdown starts now, both withdrawal modes) and contribution totals matching the simulated deposits
- **BalanceInfoUnmappedTests** — `get_balance_info` reports positions without a category ("Unknown" and "Other") as unmapped, never cash-like symbols
- **ModelingViewTests** — unmapped positions warn without blocking the simulation; retiree labels render with the `json_script` chart payload; a lifespan before retirement age is a form error
- **RuleImportAtomicityTests** — failed rule imports leave no RuleSet; bad percent (including NaN/Infinity) or age cells give a friendly error, not a 500
- **RebalanceRoundingTests** — rebalance totals are summed in whole cents so a netted plan reports balanced
- **Decimal money** (`test_decimal_money.py`) — `parse_amount` formats (`$`, commas, parentheses, `--`, `n/a`, NaN, the 10^12 limit, `1e1000000` overflow), boundary values surviving a save and reload, `AccountPosition.save()` fills the Decimal columns, all three importers, unvalued holdings excluded and warned on the portfolio/529/modeling pages, in rebalance notes and in the analysis CSV, and the 0035 data migration (MigrationExecutor, synthetic rows across batches)
- **CSV formula guard** (`test_csv_safe.py`) — `csv_safe()` (`csv_safe.py`) prefixes `'` to text starting with `=`, `+`, `-`, `@`, tab or CR and leaves numbers alone; the portfolio-analysis CSV export applies it to every user-derived text cell (category, asset class, account, symbol, upload text) but not to the amounts it formats
- **CSV guard and NYSaves warnings** (`test_csv_guard.py`) — the funds export guards ticker, name and category and the rules export guards class and category header names with `csv_safe()` (the history/NYSaves/benchmark downloads are static templates); a NYSaves row whose non-blank Current Value can't be read warns with the fund symbol and the units × price fallback; a computed value of 10^12 or more is an import error, not a NULL-valued save
- **HistoryTests** — year-end value constraint (account, symbol or both) and account-beats-symbol precedence, cash-flow attribution, flow-adjusted benchmark math, History page CRUD + admin-only benchmark gating, `capture_year_end_values` window/idempotency, chart-payload XSS hardening
- **ChartPayloadXssTests** — every chart payload (portfolios, rules, assumptions, modeling, 529 dashboard) renders via `|json_script`; a `</script>` account number cannot break out
- **InlineHandlerXssTests** — user data reaches inline `on*=` handlers only through `data-*` attributes (portfolio create/edit account numbers, fund tickers, benchmark names), and the funds sort/order query params are whitelisted
- **Negative totals** (`test_negative_totals.py`) — the 529 projection refuses a negative account total (dashboard says it needs a positive starting balance, shows `-$1,500.00`) but still runs from zero or positive; the year-end history tables on the portfolios and History pages format negatives as `-$1,500.00`; the `dollars` filter
- **HealthzTests** (`test_health.py`) — `/healthz` is public, returns only `ok`, works with DEBUG off, still enforces ALLOWED_HOSTS, and returns 503 without detail when the database is unreadable or unmigrated
- **test_auth.py** (ADR-0008) — `OIDCSignInTests`/`OIDCLinkTests` run Authlib against a fake provider at the HTTP adapter (forged signature, wrong `iss`/`aud`/`nonce`, expired, missing ID token, state mismatch, no email linking for users or admins, verified-email provisioning, linking and unlinking from Settings with step-up, expired link flows); `SessionHardeningTests` (session-key cycling, disabled/deleted users signed out, demoted admins get 403, one user query, act-as and `select_user`); `LoginFailureTests` (one message, axes lockouts per username + IP, proxy count); `PasswordChangeTests` (current password, other sessions end)
- **test_import_tokens.py** (#104) — only the hash in any table or session, expiry from `IMPORT_TOKEN_DAYS` (and its 1–365 range), issue replaces the old token, expired/revoked/wrong-scope/inactive/unknown/malformed tokens get one 401, an admin's token for another user ends when the admin is demoted, disabled, or deleted (also through queryset updates) while own tokens are unaffected, `last_used_at`, ids-only logs (unknown/malformed only at DEBUG), password change, admin reset, `manage_user` and `changepassword` revoke own and delegated tokens (failed changes, unrelated edits, and a hash upgrade at sign-in don't); the page: create needs step-up (password, or a recent sign-in without one; five wrong sign the session out), the token appears once (no-store, never on a later GET), replace and revoke, expiry flags, an admin acting as a user creates that user's token, the submit URL from `GLIDEPATH_BASE_URL`, and the end-to-end import of the sample page with a token taken from the Send bookmarklet; 0039 drops old plaintext tokens and reverses
- **test_oidc_secret.py** (#104) — an unreadable or empty client secret is never sent (not even discovery runs), http issuer/authorization/token/JWKS/userinfo endpoints are refused (also when discovery changes before the callback) unless `DEBUG`, a missing userinfo endpoint is fine; redirects to http from discovery, JWKS, the token endpoint (307/308 with `client_secret_post`), or userinfo are refused before the http request, https and relative redirects are followed, and `DEBUG` follows http
- **test_concurrency.py** — a child process migrates a temporary WAL file database and fires 20 bad logins and 16 wrong step-ups from parallel threads (one connection each): every failure is recorded, exactly 5 step-ups reach the password check, and no request errors (fails with deferred transactions)
- **test_auth_hardening.py** — password fields masked in axes' stored POST data, IPv6 /64 folding, the per-username limit (lock, attempts during it don't extend it, window expiry, reset, ids-only log), device cookie (attributes; a known browser signs in through a spray, still per-pair locked; another user's, tampered, or stale cookies (password change, admin reset, unlink) don't exempt; the per-cookie failure cap; signed-in step-up and password change aren't blocked), five wrong current passwords sign a session out, parallel attempts can't exceed either cap (interleaved requests with separate session copies), an old count for a live session still blocks and ends with its session, password change counted by axes, replayed link callbacks, link data for another state, `?error=` codes in logs, admins can't set a link in the user form, and 0039 reversing with a provider row
- **Multi-upload tests** (`test_multi_upload.py`) — each source detected from content under misleading filenames, mixed batch with an unreadable/ambiguous file stores only the good ones, file-count limit, PRG (POST redirects, results show once), affected portfolios (whole-account and symbol-level members, failed file adds none, owner scoping), no inline handlers
- **Institution moves** (`test_institution_moves.py`, #198) — a CSV with an account number the user holds under another institution stores nothing without confirmation (both directions, E-Trade too), the warning names the file, the masked ending and both institutions, confirmations for another account or source don't count and every conflicting account needs one, accounts sharing an ending get one checkbox each (HMAC keys, names shown), a refused file keeps the upload it would have replaced, an `Account` row alone counts, an unconfirmed newer file is refused (pre-import institutions), confirmed newer and older files (newest snapshot wins), confirmation doesn't persist, after a move the new source's CSV and bookmarklet update the moved and other accounts without asking while the old source's are refused, mixed batches import the clean file, same-institution re-uploads and other users' accounts are unaffected, an admin acting as a user is checked against that user's accounts, ids-only logs, escaped filename and number, no inline handlers
- **Re-upload tests** (`test_reupload.py`) — replacement keys on user, source, data date and account subset, never the filename: two E-Trade/Fidelity/NYSaves accounts under one filename both stay, identical re-uploads replace under any filename, a new date or a re-export with fewer accounts keeps the old upload, unparsed dates match on date-line text, other users and sources are untouched; NYSaves and no-date-line files replace only within one Eastern calendar day (11:30 pm and 12:30 am both stay; a Dec 30 NYSaves import survives a Jan 5 one and year-end capture records it); a failure mid-import keeps the earlier upload and leaves no partial one (all three importers); the accounts page and bookmarklet report the replaced count
- **Revaluation** (`test_revalue_prices.py`, #112) — units × a newer refreshed 529 price (exact Decimal), the Eastern-day boundary, older/same-day/undated prices keep the imported value, future-dated and "looks wrong" (±25% boundary) prices are refused with a note, unreadable units warn (but not when the value is also missing), a stored-price row's own price date, tickers unchanged, a mixed portfolio and two rows for one symbol (`priced_partly`, imported + older date), stale holdings stay stale, the excluded-holdings warning, projection start, totals and rebalance trades follow the refresh, an undated feed price through `refresh_virtual_fund_prices` (no date stored, cooldown still starts, "no date" on Virtual Funds), and the dashboard/portfolio page/CSV show the price date and source after a refresh through the dashboard button; the admin override (`PriceOverrideTests`): a refusal is pending, a later in-limit refresh clears it and an out-of-limit one replaces it, future-dated and undated prices never pending, an admin accepts selected funds (holdings and totals revalue, later prices within 25% of the accepted one follow, later imports and older prices don't use it), a stale (other price or other date), malformed, non-finite or non-positive posted value is refused, a stored price of 0 isn't accepted, the accepted marker is admin-only, non-admin POST 403, GET changes nothing; revoking (#199): clears all three fields so holdings refuse and the fund is pending again (also prices that followed the acceptance), re-accepting works, a stale (replaced acceptance or other date) or malformed value revokes nothing and never 500s, no acceptance is a harmless message, non-admin 403, GET 405, CSRF, the acceptance list and Revoke button are admin-only, ids-only log; owner/admin refresh messages (no notice for funds only other users hold, nor when the owner's own holding is within the limit while another user's refuses), non-admins see no pending details on Virtual Funds, command output, ids-only logs
- **Bookmarklets** (`test_bookmarklets.py`, #128) — committed `built/*.txt` match their sources (and `build_bookmarklets --check`), the build's encoding and refused sources, `render()` escaping; the generic endpoint: a multi-account Fidelity import stored exactly as `import_fidelity_csv` stores the same CSV, tokens work only for their source, the old NYSaves URL and shape, unknown source 404, OPTIONS/GET, every refused payload stores nothing, the size cap, rows without a symbol, unvalued warnings, same-day replacement, expired token and disabled user, ids-only logs, the 50-account and 1,000-position caps, the declared-length 413, preview stores nothing, cleaned numbers, the legacy shape refused for Fidelity; cross-institution refusals in both directions (by `Account` row and by positions alone, preview too; a row whose uploads were deleted doesn't block); a second user with the same number leaves the first user's data alone and `replaced` counts only the poster's uploads; accounts the latest dated export has but the post leaves out; Fidelity and E-Trade CSV number cleaning; one token per source (constraint, revoke per source, password change revokes all, scope required); the Fidelity page (token once, submit URL, revoke leaves the NYSaves token, no inline handlers, Accounts links); and the Fidelity bookmarklet run in Node (`bookmarklet_testing.py`) on stand-in pages: a table with account rows (a preview post, then the real one), a split ARIA grid, cancel after the preview, the omitted-accounts note in the confirmation, a refused preview, zero-width and control characters, loud failure with a scrubbed page outline (body `th` cells shaped like data), and end to end from the page to stored positions. Stand-in pages say nothing about Fidelity's real page
- **Blank account numbers** (`test_blank_account.py`, #188) — the submit endpoint answers 400 (`views.NO_ACCOUNT_NUMBER`, CORS headers) for a blank, whitespace-only, zero-width-only, missing or non-string `account_number` after the token check and stores nothing; `account_services.clean_account_number` drops Unicode format and control characters (categories Cf and Cc) before stripping, on the endpoint, in `ingest_nysaves_rows`, and on the Fidelity and E-Trade CSV paths, so stored numbers are clean too; a NYSaves CSV row with a blank Account Number refuses the whole import (blank footer rows are still skipped; header names are stripped); the Send and Copy as CSV bookmarklets, run in Node against a stand-in page (skipped without `node`), alert instead of posting or copying
- **Account as-of tests** (`test_account_as_of.py`) — file-date parsing (Fidelity, E-Trade, numeric, zones, unrecognized and future dates), storage under USE_TZ on/off, importers stamp `as_of`, ordering by file date (older export uploaded later, same-date ties, account missing from a newer export), stale flags, Account sync and the 0037 backfill, as-of display on Accounts/upload detail/portfolio/CSV/529 dashboard, year-end capture by file date
- **History attribution** (`test_history_attribution.py`, #114) — a partial portfolio uses holding values and today's point matches (no fake drop), split and shared accounts, household counts each account once and never adds holding values, legacy portfolios keep approximate account values when today's export adds a fund or $0 cash, the year-end upload decides coverage (cash ignored; an extra fund hides the account value with a note), sold funds, not-held symbols never $0 and never start the benchmark, partial hand-entered holdings flag the unknown members, zero years, fund entries never fill whole accounts or double-count holdings (M2 warning), per-year flow attribution and the benchmark hidden by left-out flows; partial years flagged (gap years, last year without a capture, never the current year, members not yet held or closed unflagged, symbol labels, Eastern-time upload years), benchmark status notes; History page flags, $0 values and holding table without inline handlers; capture reports zero-or-less uploads, skips blank/pending/nonpositive holdings and prints the difference, fills missing holdings, `--holdings-only` (and skipping left-out accounts), masks output, a time-travel run of two January captures; CSV holding and $0 rows; 0041 refuses to reverse with holding values
- **Portfolio membership** (`test_portfolio_membership.py`) — a holding bought later in a whole-account member shows in drift without editing; symbol-level portfolios unchanged, with the "in no portfolio" warning (not for holdings another of the owner's portfolios covers, pending activity, or other users' portfolios); cross-owner rows ignored; rebalance, modeling, history attribution, 529 dashboard and provider lookups; the create/edit picker (current holdings only, modes, legacy posts, owner scoping in `_posted_membership` and `_save_membership` with a shared account number, saves that roll back on failure, a GET that never writes, admin acting as a user, no inline handlers); beneficiary edit scoping; the 0038 migration keeps existing items symbol-level
- **History capture** (`test_history_capture.py`, #132) — preview masks numbers (last 4), shows upload date, gap, value, holdings and skip reasons (left out, waiting, no upload, unusable with passed-over uploads) and writes nothing; years offered; confirm records the previewed account and holding values; Record anyway per account (waiting, left out); refusals (409, nothing written) for a new upload, a value entered after the preview, entries appearing at write time, a tampered fingerprint or key, another user's fingerprint, and the day passing Jan 20; never overwrites, tops up missing holdings, keeps a differing value; Jan 21+ records far values with a warning; an earlier year takes the best; unknown year 400; POST-only and CSRF; ids-only log; owner scoping (a non-admin's `selected_user_id` ignored) and admin act-as; the command and the page record the same entries; January banners on History and Home (holding entries alone don't hide them); Eastern-time boundaries with a UTC clock (before Jan 8 every write needs a tick, 11:30 PM Jan 7 included; far values wait through 11:59 PM Jan 20); a replayed confirm changes nothing; the command survives an entry recorded mid-run; no inline handlers, escaped names
- **VersionInfoTests** — `GLIDEPATH_BUILD_COMMIT` wins, `.git` HEAD parsing (loose ref, packed-refs, detached, gitdir pointer) without running git, nav title + Settings line for signed-in users only, none on the login page

Run tests with: `docker-compose run --rm web python manage.py test`

## Database

- Uses SQLite for development (configured in `settings.py`)
- Database file: `db.sqlite3` (created automatically)
- `OPTIONS`: WAL (`init_command`), `timeout` 20 seconds, and
  `transaction_mode: 'IMMEDIATE'`: every `transaction.atomic()` block starts
  with `BEGIN IMMEDIATE` and waits up to the timeout for the write lock. With
  SQLite's default deferred `BEGIN`, a transaction that reads and then writes
  fails at once with "database is locked" when another writer holds the lock
  (the busy timeout doesn't apply to a lock upgrade), which dropped login
  failures and step-up counts under parallel requests
  (`test_concurrency.py`). It applies only to Django's connections; the raw
  `sqlite3` connections in `backup.py` (backup, restore, the busy check) keep
  their own explicit transactions. Keep `atomic()` blocks short: each one
  holds the write lock for its whole duration.
- Migrations apply automatically on container startup in development (`docker-compose.yml`) only. The production image never migrates on start: back up, then run `podman compose -f compose.prod.yml run --rm web python manage.py migrate`
- Production keeps the database at `/data/db.sqlite3` on the named volume `glidepath-prod_glidepath-data` (`GLIDEPATH_DB_PATH`, set by the image and `compose.prod.yml`)
- For resetting: Remove `db.sqlite3` and restart container

## Stored Secrets (encryption at rest)

`IdentityProvider.client_secret` and the four `APISettings` API keys are
`EncryptedTextField`s (`glidepath_app/fields.py`). The column holds
`enc:<Fernet token>` (or `''` when empty); Python sees the plaintext as
`encryption.Secret`, a `str` whose `repr` is redacted (`str()` and f-strings
still give the value).

- Keys: `settings.ENCRYPTION_KEYS` from `GLIDEPATH_ENCRYPTION_KEY`
  (comma-separated; first encrypts, all decrypt). Required when
  `GLIDEPATH_DEBUG=false`. Without a key (development), values are written as
  `enc-dev:` under a public key, with a log warning and a Settings banner; once
  a key is set they are unreadable until
  `manage.py reencrypt_secrets --from-development-key`.
- A value no key decrypts loads as `UnreadableSecret` (equals `''`). Values
  read from the database (`Secret.stored`) are written back as the same
  ciphertext; only newly assigned values are encrypted. `dumpdata` emits
  ciphertext, and `loaddata` keeps `enc:`/`enc-dev:` values as-is.
- Forms: use `SecretField` + `SecretFieldsMixin` (`forms.py`) and the
  `_secret_input.html` partial. Never render a stored secret into HTML: empty
  input keeps the stored value, `clear_<name>` empties it.
- Don't filter on encrypted fields (fresh IV per write, lookups never match).
- Migration 0032 (self-contained; doesn't import `encryption.py`) encrypts
  existing plaintext; `manage.py reencrypt_secrets` re-encrypts after a key
  rotation, all or nothing. Tests: `glidepath_app/test_secrets.py`.
- Bookmarklet import tokens aren't encrypted: only their SHA-256 is stored
  (`ImportToken`, #104), so the database never holds a usable token.
- `oidc._client` refuses to send a client secret that is `UnreadableSecret`
  or empty, and refuses an http issuer or http authorization, token, JWKS, or
  userinfo endpoint unless `DEBUG` is on. Its Authlib sessions
  (`_HttpsOnlySession`) carry a response hook that raises `SignInError`
  before requests follows a redirect to a non-https URL, so neither
  discovery and JWKS nor a 307/308-resent `client_secret_post` body reach
  http.

## Database Schema Changes (Recent Updates)

### User Model Enhancement (Migration 0018)
Added OAuth2/OIDC support with improved identity linking:
- **New field**: `external_provider_id` (CharField, 500 chars, blank=True)
  - Stores external user ID from identity provider (e.g., sub claim, username)
  - Enables proper multi-provider user identification
- **New constraint**: Unique together on (identity_provider, external_provider_id)
  - Ensures each user is uniquely identified per provider
  - Only enforced when both fields are set (supports local-only users)

This follows OAuth/OIDC best practices used by Auth0, Google, Azure AD, etc.

### Multi-Account-Type & Virtual Funds (Migrations 0019–0023)
- **0019** — schema for `FundProvider`/`VirtualFund`/`VirtualFundComposition`, `account_type` on RuleSet/AccountUpload/Portfolio, education fields on Portfolio, `virtual_fund` FK on AccountPosition, `nysaves` upload type.
- **0020** — seed the NYSaves catalog: provider, canonical `AssetCategory` set, and the 18 static NY 529 portfolios with their compositions. (Target Enrollment portfolios are intentionally not seeded.)
- **0021** — seed the "Example 529 Education Glide Path" rule set.
- **0022** — drop the stored `Portfolio.years_to_enrollment` column; add `enrollment_age` (`years_to_enrollment` is now a derived property).
- **0023** — re-seed the example education rule set under the unified sign convention (delete + recreate; `Portfolio.ruleset` is `SET_NULL`, so referencing portfolios are un-linked, not deleted).

Note: migrations 0021/0023 encode the **unified glide-path convention** (negative = before the milestone/enrollment; `0` = the milestone; positive = after). Education rule bands read as "years from enrollment."

## Authentication (ADR-0008)

Glidepath uses `django.contrib.auth` with `glidepath_app.User` as
`AUTH_USER_MODEL`: Django's `login()`/`logout()`, `AuthenticationMiddleware`
(`request.user`, reloaded every request), and `LoginRequiredMiddleware`.

### Local sign-in
- `login_view` calls `authenticate()`; backends are `AxesStandaloneBackend`
  then `ModelBackend` (which refuses inactive, i.e. disabled, users).
- Every failure shows `auth.LOGIN_FAILED_MESSAGE`: unknown user, wrong
  password, disabled account, no local password, or a lockout.
- django-axes locks a username + client IP pair for 15 minutes after five
  failures (`AXES_*` in settings). `auth.client_ip` reads `X-Forwarded-For`
  per `GLIDEPATH_TRUSTED_PROXY_COUNT` and folds IPv6 to its /64;
  `auth.lockout_response` renders the login page (HTTP 429, same message).
- `throttle.ThrottleHandler` (`AXES_HANDLER`) adds a per-username limit from
  any address: `AXES_USERNAME_FAILURE_LIMIT` (50) in `AXES_USERNAME_WINDOW`
  (1 hour), counted from axes' `AccessFailureLog` rows with
  `locked_out=False`, so attempts during a lock don't extend it. It prunes
  rows older than the window and logs only the user id when it trips.
  `throttle.is_exempt` skips it (not the per-pair lock) for a session signed
  in as that user and for a valid device cookie for that user.
- Device cookie (`auth.DEVICE_COOKIE`, set on every successful local or OIDC
  sign-in): `django.core.signing`, salted, holding the user id, a random
  nonce, and an HMAC over the nonce, `get_session_auth_hash()`, and the
  provider link, so a password change, admin reset, or link change revokes
  every cookie; the views reissue one to the browser that made the change.
  HttpOnly, SameSite=Lax, Secure in production, 90 days. Logout keeps it
  (it grants nothing without the password). `SignInDeviceFailure` rows count
  attempts per nonce: `throttle.device_attempt` writes the row before the
  password check (a success deletes it), so parallel requests see each
  other; above `throttle.DEVICE_FAILURE_LIMIT` (10) in the window the cookie
  stops exempting. Reset (both limits and the cookie counts):
  `manage.py axes_reset_username`.
- `auth.password_matches` reserves each current-password attempt in
  `StepUpFailure` (one-to-one with the session row, so it ends with the
  session and is never purged by age) with an atomic `F()` increment before
  calling `authenticate()`; after
  `SESSION_PASSWORD_FAILURE_LIMIT` (5) attempts without a success it signs
  the session out (ids-only log), and later attempts never reach
  `authenticate()`. The views redirect to the login page.
- Every counter that must hold across gunicorn workers is in the database;
  no cache is configured (the default would be per-process LocMemCache).
- Axes stores failed requests' POST data; `AXES_SENSITIVE_PARAMETERS` masks
  every password field and the CSRF token. Any new password input must be
  added there.
- Every current-password check goes through `auth.password_matches`
  (`authenticate()`), so axes counts it: step-up and
  `forms.ThrottledPasswordChangeForm`.
- "Remember me" sets the `SessionSettings` timeout; otherwise the session ends
  with the browser. A safe `?next=` is honored.

### OIDC sign-in (`oidc.py`)
- `oauth_login` → `oidc.start`: a fresh Authlib `DjangoOAuth2App` per request
  from the provider row, discovery from `issuer` (must match the document's
  `issuer`), PKCE (S256), nonce, state in the session. `redirect_uri` comes
  from `auth.site_url` (`GLIDEPATH_BASE_URL`; the request host only with DEBUG
  on), never the Host header.
- `oauth_callback` → `oidc.verified_claims`: Authlib checks the ID token's
  signature (JWKS), `iss`, `aud` (explicit `claims_options`), `nonce`, `exp`.
  A token response without an ID token fails. If the email claim is missing,
  the userinfo endpoint fills gaps only when its `sub` matches.
- `oidc.sign_in_user`: match only on provider + `sub`. No match: an account
  with the email (case-insensitive) → fail; nothing links by email, admins
  included. Otherwise auto-provision a regular user only if the provider
  allows it and `email_verified` is true. Matched users get the name synced,
  and the email only when verified and unused.
- Linking: Settings → **Link** (`oidc_link`, POST, signed in) needs step-up
  (`auth.step_up_ok`): the current password through `authenticate()` (axes
  counts failures), or for users without one a sign-in to this session within
  `auth.STEP_UP_SECONDS` (10 minutes, `session['signed_in_at']`, set by
  `_start_session`). Then it runs the same flow with `session['oidc_link']`
  (user id + start time); the callback links the verified `sub` to the
  signed-in user if it isn't linked to another account. A link flow older
  than `oidc.LINK_FLOW_SECONDS` links nothing and never falls through to
  sign-in; that branch and the user-changed branch drop Authlib's state
  (`oidc.discard_flow`), so a replayed callback can't take the sign-in path.
  **Unlink** (`oidc_unlink`) needs the same step-up and is refused
  for users without a usable password. Settings shows the linked provider and
  a message after each change. Admins can remove a link in the user form;
  they can't set one.
- Failures render the login page with `auth.OIDC_FAILED_MESSAGE` and log a
  fixed reason with user and provider ids (`oidc.SignInError`). The
  callback's `?error=` is attacker-controlled: only codes in
  `oidc.KNOWN_OAUTH_ERRORS` reach the log, anything else logs as `other`.

### Passwords and sessions
- Settings uses `ThrottledPasswordChangeForm` (current password required and
  counted by axes,
  `AUTH_PASSWORD_VALIDATORS`); `update_session_auth_hash` keeps the current
  session while the new hash ends every other one. Users without a usable
  password see no form. An admin setting a password in the user form ends
  that user's sessions (their own session is kept).
- Logout is POST-only.
- Migration 0039 deleted all pre-ADR-0008 sessions.

## Known Issues and Limitations

### Current Limitations
1. **SQLite Database**: Development only, not suitable for production workloads
   - Consider PostgreSQL/MySQL for production
   - Limited concurrent write support

2. **Password Reset**: No self-service password reset for internal users
   - Administrators must use manage_user.sh to reset passwords
   - Consider adding email-based reset flow

3. **OAuth Provider Changes**: Users are matched on provider + `sub`
   - Replacing a provider row (new id) breaks existing links; users link again from Settings

4. **Email Uniqueness**: Email must be unique across all users
   - Cannot have same email in multiple IdPs
   - May conflict with some OAuth provider setups

5. **Account Linking**: One IdP per user
   - Linking another provider from Settings replaces the link (step-up required)

### Operational Considerations
1. **Session Storage**: Uses database-backed sessions (required for multi-container setups)
   - See `SessionSettings.get_settings()` for timeout configuration
   - Clear old sessions periodically to maintain database performance

2. **Logging**: Default INFO level for all loggers
   - No debug print statements (all removed)
   - Debug logging available if log level set to DEBUG
   - **Logging rule**: logs, job output, and push messages carry internal IDs (user id, upload id), never usernames, email addresses, names, account numbers, or filenames. Mask an account number to its last 4 characters only where you must show one. Push messages (Uptime Kuma) carry a fixed category such as `failed` or `timeout` plus at most an exception class name, never exception text or job output.
   - Sign-in logs (`views.py`, `oidc.py`, django-axes via `auth.client_str`) carry user and provider ids and fixed reasons; `test_log_identifiers.SignInLogTests` checks them with recognizable fixture values.
   - **Known exception**: the scheduler copies each job's raw stdout and stderr, including tracebacks, into the container log at INFO. Tracebacks stay because you need them to debug, so never put a model instance or its `__str__` in an exception message or log call: `User`, `AccountUpload`, `AccountPosition` and other models embed usernames, filenames, and account numbers in `__str__`. Use `obj.pk`.
   - `manage_user` is exempt: it is an interactive admin command whose output goes to the operator's terminal, not the container log.

3. **CSRF Protection**: Authlib's OAuth state (in the session, per provider) and the ID token nonce protect the OIDC callback; `CsrfViewMiddleware` protects every form

4. **User Provisioning**: Auto-provisioning must be explicitly enabled per provider
   - Default is disabled (secure)
   - Reduces risk of unintended user creation

## UI Components

### User Dropdown (Purple Button)
- Replaces the basic logout button
- Collapsed state: Shows username in purple button
- Expanded state: Shows:
  - Username
  - Email
  - Full Name
  - Logout action (red text)
- Provides clear indication of currently logged-in user
- Color differentiation: Purple for current user vs. other UI elements

### Admin User Selector (Blue Dropdown)
- Allows administrators to switch between users (for testing/support)
- Separate from current user indicator
- Shows username, email, role, and disabled status
- Checkmark indicates currently selected user

## Middleware

- `django.contrib.auth.middleware.AuthenticationMiddleware` loads `request.user`
  on every request (one user query); a disabled or deleted user becomes
  anonymous, and role changes apply at once.
- `LoginRequiredMiddleware` sends anonymous requests to `/login/?next=…`.
  Views marked `@login_not_required`: `login_view`, `oauth_login`,
  `oauth_callback`, `bookmarklet_import_submit` (authenticates with
  `import_tokens.authenticate`), and `healthz`.
- `axes.middleware.AxesMiddleware` (last) turns a lockout into
  `auth.lockout_response`.

## Access Control Model (admin vs. user)

Two roles (`User.role`: 0 = Administrator, 1 = User), read from
`request.user.is_admin()` and exposed as the `is_admin` template variable by the
`users_context` context processor (so `{% if is_admin %}` works in any template).
The session holds no role; only the admin's `selected_user_id` (act-as).

**Guiding principle: view-but-not-edit.** Non-admins can navigate to and *read*
the configuration/catalog pages (Rules, Funds, Virtual Funds, Assumptions) to
review the material; they just can't change anything there. Mutations are gated in
the views, not by hiding the page.

- **Nav (`base.html`)** keeps the restricted pages visible to everyone for
  read-only review.
- **Home = sync status board (`home.html`, `sync_board.py`, #127)**, scoped to
  the acting user (`_acting_user`). One row per `Account`, using
  `current_uploads` + `missing_from_newer_exports` once per user: owner, masked
  number, source, as-of, age, and a text-plus-aria-hidden-icon state (Current,
  Stale, No uploads, Not in newest export, Date unrecognized) with a fixed
  public sign-in link from `INSTITUTION_LOGIN_URLS`. Only Stale accounts are
  "due"; accounts that will never update are not. One row per portfolio (one
  `analyze_portfolio` call each): value, data age, worst category drift, status.
  Needs data (with a reason shown) for no/unvalued holdings, stale or missing
  snapshot, account missing from a newer export, unmapped funds (`analysis["unmapped"]`: holdings in the no-category fallback buckets, not the real Other asset class), no rule set or
  band, or missing birth year/age; else Rebalance when worst drift exceeds
  `REBALANCE_DRIFT_POINTS` (5; the Rebalance page has its own tolerance), else
  On plan. 529 funding % and retirement success % are not shown (#141). In
  January (Eastern) a prompt links to the History capture preview (#132) when
  an account with an upload dated before Jan 1 lacks last year's account entry
  (holding entries don't count).
- **Edit-gating** lives in the views: the `@admin_required` decorator (see
  `decorators.py`), explicit `is_admin` checks, and `@require_POST` on mutating
  routes. A non-admin POST to an admin route returns 403. Examples:
  fund/provider/virtual-fund CRUD, glidepath rule import/delete, assumption upload.
- **Non-admin actions are scoped to their own data**: their Accounts, Portfolios,
  Modeling, and the education (529) dashboard. IDOR is prevented with
  `_acting_user()` / `_can_access()`; admins may act as a selected user via the
  blue user-selector.
- **One deliberate shared-write exception**: the 529 dashboard's "Refresh prices"
  (`refresh_education_prices`) is available to the portfolio owner, not just
  admins. The price feed is shared, read-only-sourced, and cooldown-gated, so a
  529 holder can freshen their own valuation; editing the funds themselves stays
  admin-only on the Virtual Funds page.

## Architecture Decisions

### Why External Provider ID?
The `external_provider_id` field ensures:
- **Stability**: User identity independent of Glidepath usernames
- **Provider Flexibility**: Same user can exist across multiple IdPs
- **Portability**: Users maintain identity even if provider URL changes
- **Standards Compliance**: Follows OpenID Connect sub claim pattern

### Why no email linking?
An email claim proves nothing about who controls a Glidepath account, so OIDC
never links by email (ADR-0008). Linking happens from Settings while signed in,
which proves control of both; step-up (current password or a sign-in within 10
minutes) keeps an unattended or stolen session from attaching another login.

### Session Storage
Database-backed sessions enable:
- Multi-container deployments (shared state)
- Session timeout management
- Audit trail of user sessions
