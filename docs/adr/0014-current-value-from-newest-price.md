# ADR-0014: Current value uses the newest unit price on file

## Status

Accepted (2026-12-15)

Builds on [ADR-0012](0012-current-holdings-by-file-date.md), which picks the
holdings, and [ADR-0003](0003-virtual-funds-look-through.md), which stores
529 unit prices. It amends what ADR-0003's dashboard "price as of" means:
the date of the price behind each value shown, not the fund's newest price.

## Context

A holding's value was the dollar amount stored at import. The 529 "Refresh
prices" button and the nightly `refresh_fund_prices` job update
`VirtualFund.unit_price` and `price_as_of`, but drift, totals, the 529
dashboard, the projection's starting balance, rebalancing, modeling, and the
live point in a portfolio's history all read the imported value. A refresh
changed nothing on screen while the badge said prices were 0 days old
(#112). The dashboard also showed the fund's newest price date next to the
imported price and value, so the date didn't describe the number beside it.

Glidepath stores no prices for real tickers. The ticker lookup on the Funds
page queries a source live and keeps nothing.

## Decision

**A holding's current value is its units times the newest unit price on
file, when that price is newer than the price behind the imported value and
looks plausible. Otherwise it is the imported value.**

- `account_services.value_position(position)` is the one valuation rule.
  A virtual-fund (529) holding is worth `quantity_decimal` x
  `VirtualFund.unit_price` when `price_as_of` is a later calendar day
  (Eastern time) than the imported value's price date. That date is the
  upload's `as_of`, or `AccountPosition.price_as_of` when a NYSaves row
  without a Unit Price was valued at an older stored fund price.
- A newer price is refused, keeping the imported value with a warning, when:
  - it is dated after today;
  - the holding's units can't be read;
  - it is more than 25% (`PRICE_CHANGE_LIMIT`) above or below the price
    behind the imported value (value / units, else the file's price). A
    feed swap, a name collision, or a typo such as 2345 for 23.45 would
    otherwise rewrite drift, totals, projections and rebalancing for
    everyone holding the fund. The warning says "price looks wrong" and
    gives both prices and dates. When the import is more than 90 days
    older than the price (`PRICE_GAP_REIMPORT_DAYS`), a move that large may
    be real, so the warning asks for a re-import instead.
- An admin can override the 25% bound. The Virtual Funds page lists funds
  whose current price some holding refuses only for the bound. Accepting
  selected prices records the shown price on the fund
  (`accepted_unit_price`, `accepted_price_as_of`), and only if it is still
  the fund's price, so a refresh after the page loaded accepts nothing.
  Holdings imported before that date then use a price within 25% of the
  accepted one. Future-dated and undated prices can't be accepted, and an
  acceptance can't be revoked yet (#199). The list draws on every user's
  holdings, so only admins see it; the admin refresh and the nightly job
  name the waiting funds. A 529 owner's refresh says a change waits for an
  admin only when one of the owner's own holdings refuses a price.
- A feed row without a price date stores no date (it never becomes
  today's), so it can't revalue anything.
- Real tickers keep their imported value. Revaluing them needs a stored
  price per ticker, filled by a job (#192).
- `analyze_portfolio` values every member holding this way, so drift,
  totals, rebalancing, the 529 projection, modeling, and the live point in
  a portfolio's history follow a refresh. Nothing is written back: the
  stored upload stays the record of what the file said.
- Every displayed value carries its price date and source: symbol rows
  (`priced_as_of`, `price_source`), each account's "holdings as of" line,
  the analysis CSV, the 529 dashboard, the modeling balance, and the live
  history point. Where some holdings use a refreshed price and others an
  imported one, the text says "some holdings priced as of …".
- Freshness still follows ADR-0012: the stale flag goes by the holdings
  date. A fresh price doesn't make old units current, because units change
  with contributions, withdrawals, and exchanges.
- Money stays Decimal; units x price is exact, rounded half up to cents
  only where the analysis already rounds and at display.
- Page views make no network calls. Prices come only from the refresh
  button and the scheduled job.

## Consequences

- A price refresh changes the 529 values you see, and every value says
  which price it uses.
- A total can mix dates: units from one day and prices from another. Both
  dates show where they differ.
- A NYSaves import records the import time, not the date of the price the
  plan used. A refreshed price dated the same day as the import is ignored,
  so an import made before that day's prices post can lag one trading day.
- The live history point is revalued, but year-end rows
  (`capture_year_end_values`) are imported values, so the chart's last
  segment can rest on different prices. #196 tracks year-end unit prices.
- Rows imported before `AccountPosition.price_as_of` existed carry no
  price date and count as priced on the import day.
- If units are wrong in an import, a revaluation repeats the error at the
  new price. Within the 25% bound the imported value no longer
  cross-checks it.
- Retirement accounts still show values as of their last export.
- An accepted price is trusted for every holder of the fund, so it no
  longer cross-checks units imported before it.
- Revisit this if Glidepath stores ticker prices or a 529 source reports
  its own price date with holdings.

## Alternatives considered

- **Write revalued amounts back to the positions.** That loses what the
  file said and changes year-end capture after the fact.
- **Revalue whenever any price exists.** A stale price would replace a
  newer imported value.
- **No plausibility bound.** One bad feed row would silently change every
  holder's numbers.
- **Add a ticker price cache now.** It needs a model, a job, rate limits
  for each source, and failure handling. It's worth doing, but separately.
