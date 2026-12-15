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
│  redirect_url                              polygon_api_key                  │
│  auto_provision_users                      eodhd_api_key                    │
│  client_id                                 updated_at                        │
│  client_secret                                                               │
│  authorization_url                                                           │
│  token_url                                                                   │
│  identity_path                                                               │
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

**IdentityProvider** - Stores OAuth2/OIDC identity provider configurations
- `id`: UUID primary key
- `name`: Provider name (unique)
- `type`: Provider type (currently only OAuth2/OIDC)
- `redirect_url`: OAuth redirect URL
- `auto_provision_users`: Boolean flag to auto-create users on first login
- `client_id`: OAuth client ID
- `client_secret`: OAuth client secret
- `authorization_url`: OAuth authorization endpoint
- `token_url`: OAuth token endpoint
- `identity_path`: JSON path to user identity in provider response
- `email_path`: JSON path to email in provider response
- `name_path`: JSON path to name in provider response
- `scopes`: Space-separated OAuth scopes
- Related to: User (1:many)

**User** - Stores user account information
- `id`: UUID primary key
- `username`: Username (unique)
- `email`: Email address (unique)
- `name`: Full name
- `identity_provider`: Foreign key to IdentityProvider (nullable)
- `external_provider_id`: External user ID from OAuth provider (e.g., sub claim, username) - composite key with identity_provider
- `role`: User role (0=Administrator, 1=User)
- `disabled`: Boolean flag for account status
- `password`: Password hash (only for internal users)
- `created_at`: Account creation timestamp
- `updated_at`: Last updated timestamp
- **Constraints**: Unique together on (identity_provider, external_provider_id) when both are set
- Related to: IdentityProvider (many:1 optional), AccountUpload (1:many), Portfolio (1:many)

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

**Portfolio membership (#113, ADR-0013)** - `account_services.portfolio_membership(portfolio)` returns a `Membership` (`whole` account numbers, `symbols` {account: symbols}); `member_holdings(portfolio, upload_type=None)` resolves it against each account's current snapshot into `included` and `excluded` positions (excluded = holdings of a symbol-level member account the portfolio leaves out, pending activity aside); `member_pairs` gives the (account, symbol) pairs (items plus whole accounts' current holdings). Consumers: `analyze_portfolio` (drift, totals, `holdings_as_of`; returns `excluded_holdings` and an "in no portfolio" warning for excluded holdings no other portfolio of the owner covers, shown on the portfolio, 529 dashboard and modeling pages), rebalance and modeling through it, the 529 dashboard holdings and both provider lookups (`member_holdings(..., upload_type='nysaves')`), and `history_service` (member accounts for account-level values and cash flows, `member_pairs` for symbol-level values; history over time is #114). The Portfolios page also lists accounts with holdings that are in no portfolio.

### Multi-Account-Type Architecture (Retirement, Education / 529)

Portfolios, rule sets, and account uploads carry an `account_type` — `retirement`, `education`, or `general` (module-level `ACCOUNT_TYPE_CHOICES` in `models.py`). The rule engine, asset taxonomy, and projection infrastructure are shared; the flag selects terminology and the time-window anchor.

**Unified glide-path time axis (important).** A rule band's `gt_retire_age`/`lt_retire_age` are *years relative to the milestone*: **negative = before the milestone (accumulating, aggressive), `0` = the milestone, positive = after (drawing down, conservative)**. The milestone is retirement for retirement portfolios and **college enrollment** for education ones. Both account types resolve the active band with one formula in `get_portfolio_analysis`:

```
time_window = current_year - year_born - age      # age = retirement_age OR enrollment_age
```

(The field names `gt_retire_age`/`lt_retire_age` are historical; for education read them as "years from enrollment.")

#### New models
- **FundProvider** — an institution offering non-public funds (e.g. a 529 plan). `slug` unique (e.g. `nysaves`), `price_scraper` (dispatched by `scraper_service`), `last_price_refresh` (price-refresh cooldown stamp).
- **VirtualFund** — a non-publicly-traded product (e.g. a NY 529 portfolio). `provider` FK, `slug` unique per provider, `unit_price`/`price_as_of`, `is_active`. `composition_total()` sums its composition.
- **VirtualFundComposition** — the asset-category breakdown for a virtual fund; percentages must sum to 100. `(virtual_fund, asset_category)` unique.

#### Additions to existing models
- **RuleSet / AccountUpload / Portfolio** — `account_type`.
- **Portfolio** — education fields: `enrollment_age` (the glide path's year 0), `college_duration_years`, `annual_withdrawal`, `annual_contribution`, `return_assumption`. `years_to_enrollment` is a **derived property** (`year_born + enrollment_age - current_year`), not a stored column.
- **AccountUpload** — `fund_provider` FK (set for virtual-fund uploads); `nysaves` upload type.
- **AccountPosition** — `virtual_fund` FK (set when a holding maps to a virtual fund).
- **Fund** — `preference` (display/recommendation priority; 1–10 = recommended), with `is_recommended` / `get_sort_preference` helpers.

#### Services
- **account_services.py** — `parse_nysaves_csv()` parses a NYSaves holdings export and matches portfolio names to seeded VirtualFunds by normalized name (surfacing unmatched/unvaluable rows rather than importing them as $0). `explode_virtual_fund()` / `resolve_position_asset_categories()` do the look-through: a virtual fund's value is distributed across `AssetCategory` per its composition. `analyze_portfolio()` handles both real tickers and virtual-fund explosion plus the unified time-window above, all money in Decimal; `get_portfolio_analysis()` is the same dict converted by `float_payload()` for the Chart.js payloads and Monte Carlo (the only float boundary). Holdings whose `current_value_decimal` is NULL are left out of every total, listed in `unvalued`, and shown as a warning on the portfolio, 529 dashboard, and modeling pages and as a rebalance note.
- **scraper_service.py** — `refresh_virtual_fund_prices(provider_slug)` updates VirtualFund unit prices via a provider-specific scraper in the `SCRAPERS` registry (NYSaves uses the acs529 JSON API). `last_price_refresh` is stamped **only when ≥1 fund updates**, which drives a 1-hour UI refresh cooldown. `_normalize_name()` bridges feed-vs-catalog naming.
- **education_projection.py** — `calculate_education_projection(portfolio)` produces a deterministic year-by-year accumulation→withdrawal balance trajectory, funding gap, and `calculate_required_contribution()` back-solver. The deterministic analogue of `monte_carlo.py` for retirement.

#### Views & UI
- **education_dashboard** (`/portfolios/<id>/education/`, name `education_dashboard`) — holdings sourced from each account's current `nysaves` snapshot (latest `as_of`, shown per holding), read-only current-vs-target drift, and the projection table/chart. Owner-scoped (admins may act as a selected user).
- **Virtual Funds admin** (`/virtual-funds/…`: `virtual_funds_view`, `fund_provider_detail`, `virtual_fund_detail`, `refresh_provider_prices`, deletes) — admin-only CRUD for providers/funds/compositions plus the manual "Refresh Prices" trigger (cooldown-gated; composition formset validates sum-to-100).
- **Rules page** relabels the time-window fields and the chart's milestone marker by account type (retirement → "Retirement"; education → "Enrollment"), driven by `window.glidepathConfig`.
- **Portfolio create/edit** — an account-type selector toggles retirement (Year Born + Retirement Age) vs education (Year Born + Enrollment Age + funding fields); initial visibility is rendered server-side from `account_type`. Members are picked per account in `_membership_picker.html` (`views._membership_groups`): a `mode-<account id>` radio (not included / whole account / chosen holdings) and `selected_items` checkboxes listing the account's current holdings plus any chosen symbol it no longer holds. `_posted_membership` accepts only the owner's accounts; `_save_membership` replaces the members in one transaction.

#### Management commands
- `refresh_fund_prices` — refresh virtual-fund prices for active providers; exits non-zero when a provider fails or has active funds but updated none. `run_scheduler` runs it nightly.
- `verify_compositions` — audit that every VirtualFund's composition sums to 100%.
- `capture_year_end_values` — snapshot each account's year-end value into `HistoricalValue` for a year (default: last year; never overwrites). Uploads are position exports valued at their `as_of` (file date), so per account it uses the usable upload whose `as_of` is closest to midnight Jan 1 (newest on/before Dec 31, or earliest January one if closer; blank/≤0/unparseable totals fall through to the next-closest). `run_scheduler` runs it Jan 8–21: until Jan 20 it skips accounts whose best upload is >7 days away (waiting); Jan 21, `--final` or `--year` record the best available. Skips accounts a newer same-institution export in the window left out (closed or rolled over) unless `--final`. Exits non-zero when it recorded a gap over 7 days.
- `backup_db` / `restore_db` — verified SQLite online backups with retention (snapshot + integrity check in a `.staging` file next to the DB, then a hash-verified byte copy to the backup dir, so SQLite never opens files on the share), and restore (keeps the current DB as `.pre-restore-<time>Z`, raw bytes if it is corrupt). See README "Backing up the database".
- `run_scheduler` — the sidecar job loop (backup, clearsessions, year-end capture, price refresh); each job runs as a `manage.py` child process with a time limit. See README "Scheduled jobs".

### History & Benchmarks (year-end series)

Everything is **yearly, valued as of Dec 31** — one value per year per series.

- **HistoricalValue** — a year-end value for a (user, year) keyed by **account_number XOR symbol** (DB check constraint). Backfills pre-tracking history. Portfolio-year totals (in `history_service.py`) use **account-level precedence**: an account entry covers the whole account; symbol entries only fill in for accounts without one.
- **HistoricalCashFlow** — contribution/withdrawal line items per year, entered at any granularity (per account, per semester, per gift) with optional `account_number` and `label`; the UI shows per-year totals. Rows with an account are attributed to portfolios containing it; unattributed rows appear only in user-level totals on the History page.
- **Benchmark / BenchmarkValue** — shared reference indexes (S&P 500 seeded 1995–2025 by migration 0029); admin-edited on the History page, visible to all.
- **history_service.py** — `portfolio_year_end_values`, `portfolio_cash_flows`, `flow_adjusted_benchmark` (simulates "same dollars in the index": starts at the first tracked value, applies the portfolio's actual net flows at each year-end while growing at index returns), `portfolio_history` (chart-ready rows; appends the live current value as a "today" point).
- **History page** (`/history/`, name `history`, in nav + home) — owner-scoped entry of values and flows (single `history_view` with POST `action`s), plus the benchmark series (admin mutations 403 for others). Batch CSV import for both: `history_csv_upload` (Year/Type/Account/Symbol/Label/Amount; all-or-nothing, values update-or-create, exact-duplicate flows skipped) and admin-only `benchmark_csv_upload` (Benchmark/Year/Value; creates benchmarks, clears provisional flags); downloadable templates at `history_csv_template` / `benchmark_csv_template`.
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
- **HistoryTests** — year-end value XOR constraint and account-beats-symbol precedence, cash-flow attribution, flow-adjusted benchmark math, History page CRUD + admin-only benchmark gating, `capture_year_end_values` window/idempotency, chart-payload XSS hardening
- **ChartPayloadXssTests** — every chart payload (portfolios, rules, assumptions, modeling, 529 dashboard) renders via `|json_script`; a `</script>` account number cannot break out
- **InlineHandlerXssTests** — user data reaches inline `on*=` handlers only through `data-*` attributes (portfolio create/edit account numbers, fund tickers, benchmark names), and the funds sort/order query params are whitelisted
- **Negative totals** (`test_negative_totals.py`) — the 529 projection refuses a negative account total (dashboard says it needs a positive starting balance, shows `-$1,500.00`) but still runs from zero or positive; the year-end history tables on the portfolios and History pages format negatives as `-$1,500.00`; the `dollars` filter
- **HealthzTests** (`test_health.py`) — `/healthz` is public, returns only `ok`, works with DEBUG off, still enforces ALLOWED_HOSTS, and returns 503 without detail when the database is unreadable or unmigrated
- **SessionHardeningTests** — session-key cycling on password and OIDC login, disabled/deleted users logged out, demoted admins get 403, the middleware/context-processor path adds only one user query (views that call `_acting_user` still load the user again), admin-only `select_user` with same-site Referer redirects
- **Re-upload tests** (`test_reupload.py`) — replacement keys on user, source, data date and account subset, never the filename: two E-Trade/Fidelity/NYSaves accounts under one filename both stay, identical re-uploads replace under any filename, a new date or a re-export with fewer accounts keeps the old upload, unparsed dates match on date-line text, other users and sources are untouched; NYSaves and no-date-line files replace only within one Eastern calendar day (11:30 pm and 12:30 am both stay; a Dec 30 NYSaves import survives a Jan 5 one and year-end capture records it); a failure mid-import keeps the earlier upload and leaves no partial one (all three importers); the accounts page and bookmarklet report the replaced count
- **Account as-of tests** (`test_account_as_of.py`) — file-date parsing (Fidelity, E-Trade, numeric, zones, unrecognized and future dates), storage under USE_TZ on/off, importers stamp `as_of`, ordering by file date (older export uploaded later, same-date ties, account missing from a newer export), stale flags, Account sync and the 0037 backfill, as-of display on Accounts/upload detail/portfolio/CSV/529 dashboard, year-end capture by file date
- **Portfolio membership** (`test_portfolio_membership.py`) — a holding bought later in a whole-account member shows in drift without editing; symbol-level portfolios unchanged, with the "in no portfolio" warning (not for holdings another of the owner's portfolios covers, pending activity, or other users' portfolios); cross-owner rows ignored; rebalance, modeling, history attribution, 529 dashboard and provider lookups; the create/edit picker (current holdings only, modes, legacy posts, owner scoping in `_posted_membership` and `_save_membership` with a shared account number, saves that roll back on failure, a GET that never writes, admin acting as a user, no inline handlers); beneficiary edit scoping; the 0038 migration keeps existing items symbol-level
- **VersionInfoTests** — `GLIDEPATH_BUILD_COMMIT` wins, `.git` HEAD parsing (loose ref, packed-refs, detached, gitdir pointer) without running git, nav title + Settings line for signed-in users only, none on the login page

Run tests with: `docker-compose run --rm web python manage.py test`

## Database

- Uses SQLite for development (configured in `settings.py`)
- Database file: `db.sqlite3` (created automatically)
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
- `User.import_token` is not encrypted yet (issue #104, waits on the auth ADR).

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

## OAuth2/OIDC Authentication Implementation

### Three-Step User Lookup Strategy
When a user logs in via OAuth:
1. **Primary lookup**: Find user by `IdentityProvider + external_provider_id`
   - Fast lookup for returning users
   - Guarantees user identity across provider changes
2. **Secondary lookup**: Find by email address
   - Allows existing local users to link to their IdP
   - Supports user migration scenarios
3. **Create new**: Auto-provision if enabled
   - Generate unique username from email
   - Store external ID for future lookups

### User Information Sync
On every OAuth login:
- Email and name are synced from the provider
- Keeps user profile up-to-date with IdP data
- External ID remains immutable per provider

### Redirect URI Handling
- Automatically detects HTTPS vs HTTP based on:
  1. `X-Forwarded-Proto` header (for reverse proxy setups)
  2. `request.is_secure()` (for direct HTTPS connections)
  3. Defaults to HTTPS for OAuth (safe assumption)
- Applies same redirect_uri to both authorization request and token exchange
- Critical: redirect_uri must match exactly in both requests per OAuth spec

### Session Management
After successful authentication:
- Cycle the session key (`request.session.cycle_key()`) to prevent session fixation
- Store in session: user_id, username, user_email, user_name, is_admin
  (`is_admin` is a cache; the middleware re-derives it from `User.role` each request)
- These values available in templates for display (e.g., user dropdown)
- Session timeout configurable via SessionSettings

## Known Issues and Limitations

### Current Limitations
1. **SQLite Database**: Development only, not suitable for production workloads
   - Consider PostgreSQL/MySQL for production
   - Limited concurrent write support

2. **Password Reset**: No self-service password reset for internal users
   - Administrators must use manage_user.sh to reset passwords
   - Consider adding email-based reset flow

3. **OAuth Provider Changes**: Changing provider configuration after users login
   - Existing users may lose access if provider URL changes
   - No automatic migration of external provider IDs

4. **Email Uniqueness**: Email must be unique across all users
   - Cannot have same email in multiple IdPs
   - May conflict with some OAuth provider setups

5. **Account Linking**: No UI for linking multiple IdPs to single account
   - Currently one IdP per user maximum
   - Could be extended to support multiple linked accounts

### Operational Considerations
1. **Session Storage**: Uses database-backed sessions (required for multi-container setups)
   - See `SessionSettings.get_settings()` for timeout configuration
   - Clear old sessions periodically to maintain database performance

2. **Logging**: Default INFO level for all loggers
   - No debug print statements (all removed)
   - Debug logging available if log level set to DEBUG
   - **Logging rule**: logs, job output, and push messages carry internal IDs (user id, upload id), never usernames, email addresses, names, account numbers, or filenames. Mask an account number to its last 4 characters only where you must show one. Push messages (Uptime Kuma) carry a fixed category such as `failed` or `timeout` plus at most an exception class name, never exception text or job output.
   - **Known exceptions**: (1) OIDC sign-in logging in `views.py` still logs usernames, email, and name; it is handled under #103. (2) The scheduler copies each job's raw stdout and stderr, including tracebacks, into the container log at INFO. Tracebacks stay because you need them to debug, so never put a model instance or its `__str__` in an exception message or log call: `User`, `AccountUpload`, `AccountPosition` and other models embed usernames, filenames, and account numbers in `__str__`. Use `obj.pk`.
   - `manage_user` is exempt: it is an interactive admin command whose output goes to the operator's terminal, not the container log.

3. **CSRF Protection**: OAuth state parameter prevents CSRF attacks
   - Stored in session per request
   - Validated on callback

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

### AuthenticationMiddleware
- Enforces login requirement for all endpoints except:
  - `/login/` - Login page
  - `/auth/idp/*/oidc/login/` - OAuth login initiation
  - `/auth/idp/*/oidc/callback/` - OAuth callback handler
  - `/import/nysaves/submit/` - token-authenticated bookmarklet import (auths via `User.import_token`, not the session)
  - `/healthz` - health check for uptime monitors; returns `ok` or 503 and nothing else (no version, no data)
- Checks for `user_id` in session, then loads that `User` on every request (one query in
  the middleware; views that call `_acting_user` or `User.objects.get` still load it again):
  a missing or disabled user has the session flushed and is redirected to login, and
  `session['is_admin']` is refreshed from `User.role`, so role changes apply immediately
- Exposes the loaded user as `request.logged_in_user`; `@admin_required` and the
  `users_context` processor reuse it instead of trusting cached session flags
- Works with both internal and OAuth users

## Access Control Model (admin vs. user)

Two roles (`User.role`: 0 = Administrator, 1 = User), surfaced as `is_admin` in the
session and as a template variable via the `users_context` context processor (so
`{% if is_admin %}` works in any template — note `request.session.is_admin` does
**not** resolve in templates).

**Guiding principle: view-but-not-edit.** Non-admins can navigate to and *read*
the configuration/catalog pages (Rules, Funds, Virtual Funds, Assumptions) to
review the material; they just can't change anything there. Mutations are gated in
the views, not by hiding the page.

- **Nav (`base.html`)** keeps the restricted pages visible to everyone for
  read-only review.
- **Home dashboard (`home.html`)** is curated: a non-admin sees only the areas
  they act in — **Accounts, Portfolios, History, Modeling**. The admin-oriented tiles
  (Rules, Funds, Virtual Funds, Assumptions, Settings) are gated with `{% if is_admin %}`.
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

### Why Three-Step Lookup?
1. **Performance**: Primary lookup is fastest for returning users
2. **User Migration**: Secondary lookup enables smooth OAuth adoption
3. **Flexibility**: Supports multiple user creation strategies

### Session Storage
Database-backed sessions enable:
- Multi-container deployments (shared state)
- Session timeout management
- Audit trail of user sessions
