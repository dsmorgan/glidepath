# ADR-0003: Virtual funds and look-through composition for non-public 529 portfolios

## Status

Accepted (backfilled 2026-12-09)

## Context

Drift analysis maps each holding to an `AssetCategory`. For public funds,
`Fund` maps a ticker to one category. 529 plan portfolios, starting with
NYSaves, don't fit that model:

- They have no public ticker, so market data APIs can't price them.
- Each one is a published blend of underlying index funds, so a single
  category misstates the allocation.
- The plan publishes unit prices through its own channel.

## Decision

Glidepath models these products as **virtual funds** (PR #78, `8927635`
and `c50c90b`).

- **Models** (`models.py`). `FundProvider` is the institution (for example,
  slug `nysaves`). `VirtualFund` is one product with `unit_price`,
  `price_as_of`, and `is_active`. `VirtualFundComposition` holds the
  percentage per `AssetCategory`; the percentages for a fund must sum to 100.
- **Linking.** On import, `ingest_nysaves_rows` matches each row's portfolio
  name to a `VirtualFund` by normalized name and sets
  `AccountPosition.virtual_fund`. Rows that don't match, or can't be valued,
  are reported instead of being imported at $0.
- **Look-through.** `explode_virtual_fund` splits a holding's value and
  quantity across its composition, pro-rata.
  `resolve_position_asset_categories` returns the same shape for real
  tickers (one category at 100%) and virtual funds, so
  `get_portfolio_analysis` and rebalancing treat both alike.
- **Prices.** `scraper_service.refresh_virtual_fund_prices` dispatches to a
  provider-specific function in the `SCRAPERS` registry, keyed by
  `FundProvider.price_scraper`. NYSaves reads the plan's public acs529 JSON
  feed. Refresh is manual (admin page, 529 dashboard, or the
  `refresh_fund_prices` command), with a one-hour cooldown stamped only when
  at least one price updates (`94b6c4a`).
- **Catalog.** Migration 0020 seeds the provider and the 18 static NYSaves
  portfolios. Admins edit compositions in the UI, so a provider change
  doesn't need a deployment. `VirtualFundComposition.preference` ranks funds
  for 529 buy recommendations (`d851b15`).

## Consequences

- 529 holdings participate in drift, rebalancing, and the education
  dashboard like any other holding.
- Adding a provider means adding records, a scraper, and an import parser.
  No schema change is needed.
- Compositions are a manually maintained snapshot. If the provider changes
  an allocation, analysis is wrong until an admin updates it.
  `verify_compositions` checks that each fund sums to 100, not that it
  matches the provider.
- Target Enrollment portfolios aren't supported. Their composition shifts
  over time, and one static composition can't represent them.
- Name matching depends on the provider's naming. A renamed portfolio
  appears as unmatched until the catalog is updated.
- Prices go stale between refreshes. The dashboard shows `price_as_of` so
  you can see how old a price is.

## Alternatives considered

- **Map each 529 portfolio to one category.** Simple, but misstates
  balanced portfolios such as a 60/40 blend.
- **`Fund.is_virtual` with a one-to-one link to `VirtualFund`.** Proposed in
  spec section 4.4. Not built: linking the position directly to the
  `VirtualFund` avoids synthetic tickers in the `Fund` table.
- **Scraping the HTML price page.** Proposed in spec section 5.2. The page
  turned out to be a JavaScript shell that loads the same public JSON feed,
  so `scraper_service.py` calls the feed directly.
