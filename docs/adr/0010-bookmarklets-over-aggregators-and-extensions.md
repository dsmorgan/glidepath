# ADR-0010: Bookmarklets stay the holdings source; aggregators and an extension wait

## Status

Proposed (2026-12-14)

## Context

Phase 3 aims for a full family update in under 10 minutes, with Glidepath
naming every stale account (#127, #131). Glidepath needs per-account
**holdings**, not balances or transactions, from three places: Fidelity,
E-Trade (Morgan Stanley), and NYSaves (New York's 529, run by Ascensus), whose
non-public portfolios match `VirtualFund` rows by name
([ADR-0003](0003-virtual-funds-look-through.md)). Each import is a full
snapshot ([ADR-0004](0004-holdings-as-full-snapshots.md)).

Today you upload Fidelity and E-Trade CSV files, and a NYSaves bookmarklet
posts the page's holdings to a token-authenticated endpoint. #128 and #129
generalize that endpoint to `/import/<source>/submit/` and add Fidelity and
E-Trade bookmarklets. #147 asks whether an aggregator or a private browser
extension should replace or supplement them.

The research, with sources and dates, is in the
[#147 comment](https://github.com/dsmorgan/glidepath/issues/147#issuecomment-7722323596).
The facts that decide this:

- **No aggregator verifiably returns NYSaves holdings.** SimpleFIN Bridge lists
  the plan; Plaid and SnapTrade don't. NYSaves keeps its bookmarklet whatever
  else you choose.
- **SimpleFIN Bridge** ($15 a year) lists all three institutions and returns an
  undocumented `holdings` array. Its developer said in November 2025 that
  investment support "is definitely not as good as the banking side" and that
  Bridge relies on MX alone.
- **SnapTrade Personal** is free, covers Fidelity and E-Trade through OAuth,
  and returns positions, but it's for "your own accounts," with no 529 plans.
- **Plaid** has a free Trial (10 Items, US teams created since 2026-04-15) and
  full holdings data, but it needs Plaid Link, a production checklist, and a
  separate Fidelity OAuth request on paid plans.
- **Aggregator connections to these brokerages break.** Users report E-Trade
  holdings vanishing after the Morgan Stanley migration (February 2026) and
  repeated connection errors. Fidelity shut off OFX Direct Connect around
  December 2025. Fidelity lets only the primary account holder aggregate, so
  each family member authorizes their own connection.
- **Nothing blocks the bookmarklets today.** The public Fidelity, E-Trade, and
  NYSaves sign-in pages send no CSP `connect-src` (checked 2026-12-14), and the
  NYSaves bookmarklet works (PR #83).

## Decision

Glidepath keeps browser-side capture through bookmarklets as its only
automated holdings source for Phase 3.

- Build #128 and #129 as planned. Keep a "Copy as CSV" variant of each
  bookmarklet, like the NYSaves one, as the fallback when a site blocks the
  POST.
- Don't build an aggregator integration or a browser extension now.
- Keep the shape a bookmarklet posts (source, account identifier, positions)
  free of anything bookmarklet-specific, so a later pull source can feed the
  same importer.

## Consequences

- Holdings data goes only from the family member's browser to Glidepath. No
  third party stores credentials or holdings, and nothing costs money.
- One path covers all three institutions, including NYSaves.
- Every update still needs each person to sign in to each site and click.
  The 10-minute target rests on sign-in and MFA time, which Glidepath can't
  shorten.
- Site redesigns break a bookmarklet without warning. The stale-account list
  (#127) and digest (#131) are how you notice.
- A site that adds CSP `connect-src` blocks the direct POST; the Copy as CSV
  fallback still works. Chrome 142 and later ask for permission when a public
  site sends a request to a private IP address, so expect a one-time prompt per
  site if Glidepath resolves to a LAN address.

Revisit this ADR when any of these happens:

- A full family update regularly takes over 10 minutes, or family members
  stop running bookmarklets. Then spike SimpleFIN Bridge with one Fidelity
  account to check holdings quality, and SnapTrade if SimpleFIN's data is
  poor. An aggregator would supplement bookmarklets, not replace them.
- A site blocks bookmarklets entirely (script execution, not just the POST).
  Then build a private extension, starting with Firefox.
- You want capture to happen automatically on every visit.

## Alternatives considered

- **SimpleFIN Bridge.** Cheapest and simplest to integrate (one
  `GET /accounts`), and the only aggregator listing NYSaves. Rejected for now:
  holdings are undocumented and weaker than its banking data, MX sees
  credentials and holdings, and broken connections fail silently. The
  strongest candidate if you revisit.
- **SnapTrade Personal.** Free, OAuth-based, and holdings-focused. Rejected:
  no 529 coverage, and its terms cover only the key holder's own accounts.
- **Plaid Investments.** Best documented holdings data. Rejected: the most
  integration work, a third party holding all the data, Trial slots that
  don't free up when you remove an Item, and no confirmed NYSaves coverage.
- **Private browser extension.** Avoids the page's CSP and can capture on
  every visit. Rejected for now: each family member installs it in each
  browser, Chrome requires a Web Store listing or enterprise policy, and it
  breaks on site changes just like a bookmarklet.
- **Akoya, MX, Yodlee, Finicity, Teller, E-Trade's own API, OFX Direct
  Connect.** Not available to individuals, no holdings, daily interactive
  sign-in, or shut down. Details are in the #147 comment.
