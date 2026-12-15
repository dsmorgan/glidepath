# ADR-0014: Year-end history follows each portfolio's members

## Status

Proposed (2026-12-15)

Amends ADR-0005: `HistoricalValue` may now carry an account number and a
symbol together, and a portfolio counts values and cash flows by member
rather than by account number.

## Context

ADR-0005 keys a year-end value on an account number or a symbol, never both,
and attaches account values and cash flows in full to every portfolio that
contains the account. ADR-0013 then let a portfolio take a whole account or
single holdings. Issue #114 lists what goes wrong:

- A portfolio holding one fund of a larger account counts the whole account
  in past years, then drops to the fund's value at today's live point.
- Two portfolios that split an account both claim all of it, values and
  cash flows.
- A year where one member has no value is summed as if complete, and the
  flow-adjusted benchmark can start from that understated total.
- `capture_year_end_values` skipped an upload whose total was zero or less
  without saying so.

A symbol-only value can't fix the first two: it is one user-wide total per
symbol and doesn't say which account the fund was in.

## Decision

- **Holding entries.** `HistoricalValue` allows an account number and a symbol
  together: that holding's Dec 31 value in that account. The check
  constraint (migration 0041) now only requires one of the two. The
  existing unique key (user, year, account number, symbol) keeps one value
  per holding.
- **Capture records holdings.** `capture_year_end_values` records the account
  entry and, from the same upload, one holding entry per symbol whose total
  is above zero. An account that already has its account entry gets only
  its holding entries, and only from an upload within 7 days of the year
  end that no newer export left out. Nothing is overwritten.
- **Portfolio values follow members** (`history_service._portfolio_series`):
  - A whole-account member counts its account entry, else the sum of its
    holding entries. Symbol-only entries never stand in for it.
  - A symbol-level member account counts its member symbols' holding entries
    when the account has holding entries that year; a member symbol missing
    from them wasn't held and counts as zero. Without holding entries, it
    counts the account entry only if the portfolio lists every holding in the
    account's current snapshot (or the account has no snapshot), so
    portfolios built before ADR-0013 keep their history. Otherwise
    symbol-only entries fill in, as before.
  - Today's live point is the member holdings' current value, the same basis.
- **Cash flows.** Flows are recorded per account, so a portfolio counts them
  only for accounts it holds whole by the rules above. Flows of an account
  it holds only part of are left out of its totals and benchmark, and the
  History section names the account. Glidepath doesn't prorate them.
- **Incomplete years.** A member (a whole account, or one symbol of a
  symbol-level account) exists from the first to the last year with
  evidence of it: a value, an upload that holds it, or, for a whole account,
  a cash flow. A completed year inside that span without a value is flagged
  "partial" and lists the missing members. Before its first evidence a member
  is treated as not yet held. The flow-adjusted benchmark starts at the
  first year that isn't flagged, and the page says when it skipped one.
- **Household totals** on the History page count each account once (its
  account entry, else its holding entries) plus symbol-only entries as they
  are, and flag years the same way. Two portfolios that both include an
  account whole each show it, which is right for each portfolio; only the
  household total sums across accounts, and it never sums portfolios.

## Consequences

- A partial portfolio's past matches what it holds, and two portfolios that
  split an account add up to the account.
- Partial portfolios show no value for years captured before this change
  until holding entries exist. Running
  `capture_year_end_values --year <year>` adds them from uploads still near
  that year end; older years need holding values entered by hand or by CSV.
  Those years are flagged when uploads show the holding existed then.
- The benchmark for a partial portfolio misses contributions that went into
  the member funds, so it can read low. The page says so.
- "Holds every holding" is judged on the current snapshot, so a portfolio
  that later leaves out a new fund stops using account entries for its past
  years. That is the ADR-0013 rule applied to history.
- Symbol-only entries keep their ambiguity: the household total adds them to
  account entries, and the page warns against entering both for one fund.
- The History page lists holding entries apart from account entries, folded
  by default, so captures don't bury the account rows.

## Alternatives considered

- **Prorate the account entry by the holding's share.** Needs the holding's
  share at the year end, which is what a holding entry stores directly.
- **Record holding entries only for symbol-level members.** Membership
  changes later; a portfolio that switches to single holdings would have no
  past values. Recording every holding costs a few rows per account per year.
- **Prorate cash flows by holding share.** Contributions often go to one fund,
  so a share-based split would be wrong in a way nobody sees. Leaving them
  out with a note is honest.
- **Drop the benchmark when any year is partial.** Loses the comparison for
  every complete year after a gap.
