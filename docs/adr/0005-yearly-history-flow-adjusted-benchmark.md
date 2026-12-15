# ADR-0005: Yearly history with a flow-adjusted benchmark

## Status

Accepted (backfilled 2026-12-09)

Amended by [ADR-0015](0015-history-follows-portfolio-members.md): values
may carry an account and a symbol together, and portfolios count values and
cash flows by member.

## Context

Holdings uploads (see [ADR-0004](0004-holdings-as-full-snapshots.md)) start
when you start using Glidepath. You also want to see how a portfolio did in
the years before that, and how it compares to an index. Two constraints
shape the answer:

- The data most people have for past years is a year-end statement balance
  plus a rough total of what went in and out.
- Comparing raw balances to an index rewards saving, not investing. A
  portfolio that grew because you contributed looks like it beat the market.

## Decision

History is **one value per year, as of December 31**, added in PR #89
(`d2c4c26`).

- **Values.** `HistoricalValue` stores a year-end value per user, year, and
  either an account number or a symbol, never both (database check
  constraint). When `history_service.portfolio_year_end_values` sums a
  portfolio-year, an account-level entry covers that whole account; symbol
  entries fill in only for accounts without one.
- **Cash flows.** `HistoricalCashFlow` stores contributions and withdrawals
  as line items at any granularity, with an optional account number and
  label. Totals roll up per year and attach to portfolios by account number.
- **Benchmarks.** `Benchmark` and `BenchmarkValue` hold one closing value per
  year, shared by all users and edited by admins. Migration 0029 seeds the
  S&P 500 from 1995 to 2025.
- **Comparison.** `flow_adjusted_benchmark` simulates "the same dollars in
  the index": it starts at the portfolio's first tracked value, grows by the
  index's yearly return, and adds that year's net flows at year-end. Flows
  in years without benchmark data carry forward (`28c8ff6`).
- **The current year.** The portfolio line ends with today's live value.
  An admin can fetch today's index price through yfinance into the current
  year as a provisional value, which a published close replaces (`3ae49f8`,
  PR #90).
- **Capture.** `capture_year_end_values` copies each account's latest upload
  into `HistoricalValue` for a past year and never overwrites a manual
  entry.

## Consequences

- You can backfill years of history from statements in minutes, by hand or
  with the CSV import (PR #91).
- The comparison answers "did my investments beat the index?" instead of
  "did my balance grow?"
- There is no intra-year resolution. Flows are applied at year-end, so in a
  year with a large early contribution, the benchmark misses a year of
  growth on that money and the comparison favors the portfolio slightly.
- The seeded S&P 500 values are price-index closes, which exclude
  dividends. The benchmark understates the index's total return by roughly
  its dividend yield each year.
- Glidepath doesn't compute a time-weighted or money-weighted return; the
  comparison is a dollar path, not a percentage.
- History is keyed by account number and symbol strings. If an account
  number changes, its history stops attaching to the portfolio until you
  re-key it.

## Alternatives considered

- **Monthly or daily series.** More accurate flow timing, but backfilling
  that history by hand is impractical; year-end statements are what most
  people keep.
- **Derive history only from uploads.** Covers only the period since you
  started uploading and leaves out the earlier years this feature exists to
  fill. `capture_year_end_values` still uses uploads for years they cover.
- **Report time-weighted return.** The history doesn't record a decision
  on this. It needs sub-period valuations around each flow, which yearly
  data can't supply.
