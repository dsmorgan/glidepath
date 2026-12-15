# ADR-0015: Year-end history follows each portfolio's members

## Status

Proposed (2026-12-15)

Amends ADR-0005: values may carry an account and a symbol together, and
portfolios count values and cash flows by member.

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

A fund-only value names no account, so it can't fix the first two.

## Decision

- **Holding entries.** `HistoricalValue` allows an account number and a symbol
  together: that holding's Dec 31 value in that account. The check
  constraint (migration 0041) now only requires one of the two; reversing
  0041 refuses while holding entries exist. Year-end values may be $0 (an
  emptied or closed account); negatives are refused.
- **Capture records holdings.** `capture_year_end_values` records the account
  entry and, from the same upload and in the same transaction, one holding
  entry per symbol above zero. Blank symbols and pending activity get none,
  and the output gives the difference when the holdings don't add up to the
  account value. An account that already has its account entry gets only
  its missing holding entries, from an upload within 7 days of the year end
  that no newer export left out and, once it has some, whose total matches
  the account entry. Nothing is overwritten.
- **Holding entries are parts, never a stand-in.** A year's holding entries
  are the account's *complete* list only when the account entry exists and
  they add up to it, apart from what capture leaves out. Holding entries
  never replace a missing account entry, for a portfolio or the household.
- **Portfolio values follow members** (`history_service._portfolio_series`):
  - A whole-account member counts its account entry. Fund-only entries never
    stand in for it.
  - A symbol-level member account counts its account entry in a year the
    portfolio held every holding of the account. That is judged from the
    year's own evidence: the complete holding list, else the account's
    upload closest to that year end, within 31 days of it. Cash-like, pending and $0 positions
    don't count as holdings. With no evidence for the year, the account
    entry counts and the year is marked *approximate*, so portfolios built
    before ADR-0013 keep their history.
  - Otherwise each member symbol counts its holding entry. A symbol the
    evidence shows wasn't held (absent from a complete list or from the
    year-end upload) counts as not held, not as $0. Else its fund-only entry
    fills in, unless some account has a holding entry for that symbol that
    year. Else it is missing. An account value the rule doesn't use is
    reported on the page.
  - A zero total shows no value. Today's point is the member holdings'
    current value.
- **Cash flows.** Flows are recorded per account, so a portfolio counts an
  account's flows only in years it held the whole account by the same
  per-year rule. Other years' flows are left out and named. When left-out
  flows fall after the benchmark's start, the benchmark is hidden: the
  portfolio's growth would include money the benchmark never got.
  Glidepath doesn't prorate flows.
- **Incomplete years.** A member (a whole account, or one symbol of a
  symbol-level account) exists from the first to the last year with
  evidence of it: a value, an upload where it has a positive value, or an
  account value, holding entries or cash flow showing the account existed.
  A completed year in that span without a value is flagged "partial" with
  the missing members; the current year never is. Outside the span a member
  is not yet held, or closed. The benchmark starts at the first unflagged
  year with a value, and the page says why when it starts late or not at
  all.
- **Household totals** on the History page count each account once, through
  its account entry, plus fund-only entries except where some account has
  a holding entry for that symbol and year (the page warns). Years are
  flagged the same way. Two portfolios that both include an account whole
  each show it, which is right for each; the household total sums
  accounts, never portfolios.

## Consequences

- A partial portfolio's past matches what it holds, and two portfolios that
  split an account add up to the account.
- Years captured before this change have no holding entries. A partial
  portfolio uses the account value only for years with no evidence, marked
  approximate; for years with a year-end upload showing other holdings it
  shows no value and flags the year until holding entries exist.
  `capture_year_end_values --year <year> --holdings-only` adds them from
  uploads still near that year end; older years need holding values
  entered by hand or by CSV.
- An approximate year can overstate a partial portfolio; it is badged.
- A partial portfolio's benchmark is hidden when it would miss
  contributions.
- The household total still adds a fund-only entry to account entries when
  no holding entry covers it.

## Alternatives considered

- **Prorate account values or cash flows by holding share.** The share is
  what a holding entry stores directly, and contributions often go to one
  fund, so a prorated flow would be wrong unseen.
- **Record holding entries only for symbol-level members.** Membership
  changes later; every holding costs a few rows a year.
- **Judge "every holding" by today's snapshot.** One new fund or $0 cash
  row would wipe a legacy portfolio's history.
- **Drop the benchmark when any year is partial.** Loses every complete
  year after a gap.
