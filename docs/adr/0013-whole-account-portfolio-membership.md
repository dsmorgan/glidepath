# ADR-0013: Portfolios include whole accounts or single holdings

## Status

Proposed (2026-12-15)

On acceptance, ADR-0012 becomes "Partly superseded by ADR-0013": positions
stay keyed on account number and don't link to `Account`. The rest of
ADR-0012 stands.

## Context

A portfolio was a fixed list of (account number, symbol) pairs
(`PortfolioItem`). A fund bought later, or a new account, was left out until
someone edited the portfolio, and nothing said so (#113). The edit page listed
every symbol ever uploaded.

ADR-0012 added an `Account` row per (owner, account number) and said #113
would link positions to it.

## Decision

- **Two kinds of member.** `PortfolioAccount` (migration 0038) includes a
  whole account: every position in its current snapshot counts, including
  holdings bought later. `PortfolioItem` stays as the symbol-level member.
  If one account has both, the whole-account member wins.
- **Existing portfolios keep their items.** The migration converts nothing,
  so no portfolio changes what it counts.
- **Membership resolves against the current snapshot** (ADR-0012).
  `member_holdings()` in `account_services.py` is the one resolver, used by
  analysis, rebalance, modeling, the 529 dashboard, the provider lookups,
  and history attribution.
- **Warning policy.** A holding in a symbol-level member account is flagged
  only when no portfolio of the same owner includes it. A holding moved into
  another portfolio on purpose isn't flagged. The Portfolios page also lists
  accounts with holdings that are in no portfolio.
- **Pending activity.** A whole account includes Fidelity's "Pending
  activity" row. It counts in `total_value`, matching the brokerage total,
  but not in `invested_total`, so it never drives allocation or rebalancing.
- **Positions stay keyed on (owner, account number).** `PortfolioAccount`
  links to `Account`, but `AccountPosition` keeps no foreign key to it.
  Membership doesn't need one, because the resolver matches positions by
  account number within the owner's uploads.
- **Owner scoping.** A whole-account member must belong to the portfolio's
  owner. The edit view accepts only the owner's accounts, and the resolver
  ignores any row that crosses owners.

## Consequences

- A new fund in a whole-account member shows up in drift as soon as an
  export lists it.
- An account that isn't in any portfolio stays visible on the Portfolios
  page instead of dropping out unnoticed.
- Symbol-level portfolios warn until you add the new holding or switch the
  account to whole. Cash you leave out on purpose is still flagged unless
  another portfolio includes it.
- History before #114 attributes values by the current membership, so a
  whole account's symbol-level history follows what the account holds
  today.
- Without the position foreign key, an account renumbered by the brokerage
  looks like a new account. Revisit the foreign key when an account can have
  more than one number, or when the household and beneficiary work (#134)
  needs one.

## Alternatives considered

- **Blank symbol on `PortfolioItem` means "whole account."** This keeps one
  table, but every reader would need a sentinel check, and the row couldn't
  reference `Account`.
- **Convert existing items to whole accounts.** This would silently change
  what existing portfolios count. David asked that existing portfolios stay
  as they are.
- **Warn about every holding this portfolio leaves out.** Split accounts
  would warn forever, so people would learn to ignore the warning.
- **Link `AccountPosition` to `Account` now.** This touches every importer
  and conflicts with the re-upload keying work (#120), and membership gains
  nothing from it.
