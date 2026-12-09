# ADR-0002: One rule engine for retirement and education on a "years from milestone" axis

## Status

Accepted (backfilled 2026-12-09)

## Context

A glide path maps time to a target allocation. The retirement rule engine
stores bands as `GlidepathRule.gt_retire_age` and `lt_retire_age`: integers
from -100 to 100 that must cover the range without gaps or overlaps
(`services.py`, `3e50c39`). Each band carries class and category
allocations.

Adding 529 education accounts (see
[`docs/529-architecture-spec.md`](../529-architecture-spec.md)) needed the
same idea with a different milestone: college enrollment. The spec first
proposed a stored `Portfolio.years_to_enrollment` where positive meant
before enrollment, the opposite sign of retirement. Phase 3 (`c50c90b`)
implemented that, and the charts and lookup then needed an inverted-sign
special case.

## Decision

Retirement and education share one rule engine and one time axis.

- `RuleSet`, `Portfolio`, and `AccountUpload` carry an `account_type` from
  the module-level `ACCOUNT_TYPE_CHOICES` in `models.py`: `retirement`,
  `education`, or `general`. The flag selects terminology and the milestone,
  not a separate code path.
- Band bounds are **years relative to the milestone**: negative before it,
  `0` at it, positive after it. The milestone is the retirement age for
  retirement portfolios and the enrollment age for education portfolios.
- Both account types compute the window the same way in
  `get_portfolio_analysis` (`account_services.py`):
  `time_window = current_year - year_born - age`, and select the band where
  `gt_retire_age <= time_window < lt_retire_age`.
- Education portfolios store `year_born` and `enrollment_age`.
  `years_to_enrollment` is a derived property, not a column (migration
  0022).
- The column names `gt_retire_age` and `lt_retire_age` stay as they are.
  The UI relabels them by account type through `window.glidepathConfig` in
  `rules.html`.

Commit `b6f70bc` (PR #81) made this change and reseeded the example
education rule set (migrations 0021 and 0023).

## Consequences

- One lookup, one CSV format, and one chart code path serve both account
  types. `EducationConventionTests` locks the convention in both
  directions.
- Adding another milestone-based account type means adding a choice and
  its labels, not a new engine.
- The column names mislead for education. Read them as "years from
  milestone."
- The reseed in migration 0023 deleted and recreated the example rule set.
  Because `Portfolio.ruleset` is `SET_NULL`, portfolios that referenced it
  lost the link and had to be reassigned.
- A `general` portfolio has no milestone of its own; it resolves the window
  through the retirement branch, so you are responsible for pairing it with
  a sensible rule set.

## Alternatives considered

- **Separate education rule models.** The spec chose an `account_type` flag
  "rather than separate systems": separate models would duplicate
  validation, import, export, and charting for the same shape of data.
- **Stored `years_to_enrollment` with positive meaning before enrollment.**
  Built in Phase 3, then reversed in `b6f70bc` because the inverted sign
  forced special cases in charts and lookup. A stored count of years also
  goes stale every January; a derived one doesn't.
- **Renaming the columns.** Spec section 4.8 keeps the database column names
  "for migration simplicity" and renames them only in the UI, which is what
  the code does.
