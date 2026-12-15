# ADR-0014: Current value uses the newest unit price on file

## Status

Proposed (2026-12-15)

Builds on [ADR-0012](0012-current-holdings-by-file-date.md), which picks the
holdings, and [ADR-0003](0003-virtual-funds-look-through.md), which stores
529 unit prices.

## Context

A holding's value was the dollar amount stored at import. The 529 "Refresh
prices" button and the nightly `refresh_fund_prices` job update
`VirtualFund.unit_price` and `price_as_of`, but drift, totals, the 529
dashboard, the projection's starting balance, rebalancing, modeling, and the
live point in a portfolio's history all read the imported value. A refresh changed
nothing on screen while the badge said prices were 0 days old (#112). The
dashboard also showed the fund's newest price date next to the imported
price and value, so the date didn't describe the number beside it.

Glidepath stores no prices for real tickers. The ticker lookup on the Funds
page queries a source live and keeps nothing.

## Decision

**A holding's current value is its units times the newest unit price on
file, when that price is newer than the holdings. Otherwise it is the
imported value.**

- `account_services.value_position(position)` is the one valuation rule.
  A virtual-fund (529) holding is worth `quantity_decimal` x
  `VirtualFund.unit_price` when `price_as_of` is a later calendar day
  (Eastern time) than the upload's `as_of`. On the same day or earlier, the
  import is at least as current, so its value stands.
- Real tickers keep their imported value. Revaluing them needs a stored
  price per ticker, filled by a job; that is a separate issue, so this
  change stays small.
- A holding whose units can't be read keeps its imported value, and the
  analysis warns that a newer price wasn't used. A holding with no
  imported value but readable units is valued at a newer price.
- `analyze_portfolio` values every member holding this way, so drift,
  totals, rebalancing, the 529 projection, modeling, and the live point in
  a portfolio's history follow a refresh. Nothing is written back: the stored
  upload stays the record of what the file said, and year-end capture
  still records the imported value at the upload's date.
- Every displayed value carries its price date and source. Symbol rows
  have `priced_as_of` (the refreshed price's date, or the holdings date)
  and `price_source` (`refreshed` or `imported`). Each account's
  "holdings as of" line, the analysis CSV, the 529 dashboard, the
  modeling balance, and the live history point add "priced as of" when a
  refreshed price was used. Where holdings mix sources, the line says
  "some holdings".
- Freshness still follows ADR-0012: the stale flag goes by the holdings
  date. A fresh price doesn't make old units current, because units change
  with contributions, withdrawals, and exchanges.
- Money stays Decimal; units x price is exact, and rounding half up to
  cents happens where the analysis already rounds and at display.
- Page views make no network calls. Prices come only from the refresh
  button and the scheduled job.

## Consequences

- A price refresh changes the 529 values you see, and every value says
  which price it uses.
- A total can mix dates: units from one day and prices from another. Both
  dates show where they differ.
- A NYSaves import records the import time, not the date of the price the
  plan used. A refreshed price dated the same day as the import is ignored,
  so an import made before that day's prices post can lag one trading day
  until the next day's price.
- If units are wrong in an import, a revaluation repeats the error at the
  new price. The imported value no longer cross-checks it.
- Retirement accounts still show values as of their last export.
- Revisit this if Glidepath starts storing ticker prices, or a 529 source
  starts reporting its own price date with holdings.

## Alternatives considered

- **Write revalued amounts back to the positions.** That loses what the
  file said and changes year-end capture after the fact.
- **Revalue whenever any price exists.** A stale price would replace a
  newer imported value.
- **Add a ticker price cache now.** It needs a model, a job, rate limits
  for each source, and failure handling. It's worth doing, but separately.
