"""Historical year-end portfolio values, cash-flow totals, and the
flow-adjusted benchmark comparison.

All series are yearly, valued as of Dec 31 (matching HistoricalValue /
BenchmarkValue semantics). A HistoricalValue is one of three kinds: an
*account entry* (account number only), a *holding entry* (account number and
symbol; ``capture_year_end_values`` records one per holding next to the
account entry) or a *fund entry* (symbol only: a user-wide total, kept for
backfills). A portfolio-year follows the portfolio's members (ADR-0015):

- A whole-account member (``PortfolioAccount``) counts its account entry.
  Holding entries are parts of an account value and never stand in for it,
  and neither do fund entries (a fund entry names no account).
- A symbol-level member account counts its account entry in a year the
  portfolio held every holding of the account, judged from that year's own
  evidence: the year's holding entries when they are complete (they add up
  to the account entry, see ``_complete``), else the account's upload closest
  to that year end. Cash-like, pending-activity and zero positions don't
  count as holdings for this. With no evidence for the year the account
  entry counts too, marked approximate. Otherwise each member symbol counts
  its holding entry; a symbol the evidence shows wasn't held counts as not
  held; else its fund entry fills in (once per symbol, and only when no
  account has a holding entry for that symbol that year).

Cash flows are recorded per account, so a portfolio counts an account's
flows only in years it held the whole account by the same rule. Flows from
other years are left out and reported; the benchmark is hidden when they
fall inside its span.

A year is incomplete when a member that existed then has no value for it. A
member exists from the first to the last year with evidence of it: a value,
an upload where it has a positive value, or, for a whole account, a cash
flow. Years whose total is zero (every member not held, say) show no value.
The flow-adjusted benchmark starts at the first complete year with a value.
"""
from .timeutil import current_calendar_year
from datetime import datetime
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

from .models import (
    AccountPosition, Benchmark, HistoricalCashFlow, HistoricalValue, Portfolio,
)

ZERO = Decimal("0")
# An upload counts as evidence of what an account held at a year end only
# within this many days of it; capture's January window is wider (#114).
YEAR_END_EVIDENCE_DAYS = 31
CENT = Decimal("0.01")


def _local_year(moment) -> int:
    if timezone.is_aware(moment):
        moment = timezone.localtime(moment)
    return moment.year


def _year_bounds(year):
    """(start, year_end, end) as in capture_year_end_values._year_window: the
    year plus January of the next, and midnight on January 1 between them."""
    bounds = [datetime(year, 1, 1), datetime(year + 1, 1, 1), datetime(year + 1, 2, 1)]
    if timezone.is_naive(timezone.now()):
        return bounds
    return [timezone.make_aware(b) for b in bounds]


def _ignored_holding(symbol) -> bool:
    """Positions that don't decide whether a portfolio held every holding:
    blank symbols, cash-like positions, and pending activity."""
    from .account_services import is_cash_like_symbol, is_pending_activity_symbol
    return (not symbol or is_cash_like_symbol(symbol)
            or is_pending_activity_symbol(symbol))


class _Snapshot:
    """One account's positions in one upload, summed per symbol."""

    def __init__(self, as_of):
        self.as_of = as_of
        self.symbols = {}

    def add(self, symbol, value):
        self.symbols[symbol] = self.symbols.get(symbol, ZERO) + (value or ZERO)

    @property
    def total(self):
        return sum(self.symbols.values(), ZERO)

    @property
    def held(self) -> set:
        """Symbols with a positive value."""
        return {s for s, v in self.symbols.items() if v > 0}

    @property
    def listed(self) -> set:
        """Holdings that decide whether a portfolio held the whole account."""
        return {s for s in self.held if not _ignored_holding(s)}

    @property
    def leftover(self):
        """What capture leaves out of the holding entries: blank symbols,
        pending activity, and symbols totaling zero or less."""
        from .account_services import is_pending_activity_symbol
        recorded = sum((v for s, v in self.symbols.items()
                        if s and v > 0 and not is_pending_activity_symbol(s)), ZERO)
        return self.total - recorded


class _Uploads:
    """A user's uploads of some accounts, for year-end evidence."""

    def __init__(self, user, accounts):
        self.by_account = {}  # account -> {upload_id: _Snapshot}
        if not accounts:
            return
        rows = (AccountPosition.objects
                .filter(upload__user=user, account_number__in=accounts)
                .values_list("upload_id", "upload__as_of", "account_number", "symbol",
                             "current_value_decimal")
                .order_by())
        for upload_id, as_of, account, symbol, value in rows:
            snapshots = self.by_account.setdefault(account, {})
            snapshot = snapshots.get(upload_id)
            if snapshot is None:
                snapshot = snapshots[upload_id] = _Snapshot(as_of)
            snapshot.add((symbol or "").strip(), value)
        self._year_end = {}

    def year_end(self, account, year):
        """The account's usable upload closest to midnight on January 1 after
        ``year``, within YEAR_END_EVIDENCE_DAYS of it, or None. An upload
        from earlier in the year says nothing about what the account held
        at the year end."""
        key = (account, year)
        if key not in self._year_end:
            _start, year_end, _end = _year_bounds(year)
            limit = YEAR_END_EVIDENCE_DAYS * 86400
            usable = [s for s in self.by_account.get(account, {}).values()
                      if abs((s.as_of - year_end).total_seconds()) <= limit
                      and s.total > 0]
            usable.sort(key=lambda s: (abs((s.as_of - year_end).total_seconds()),
                                       s.as_of >= year_end))
            self._year_end[key] = usable[0] if usable else None
        return self._year_end[key]

    def account_years(self, account) -> set:
        """Years with an upload where the account totals more than zero."""
        return {_local_year(s.as_of) for s in self.by_account.get(account, {}).values()
                if s.total > 0}

    def symbol_years(self, account, symbol) -> set:
        """Years with an upload where the holding has a positive value."""
        return {_local_year(s.as_of) for s in self.by_account.get(account, {}).values()
                if s.symbols.get(symbol, ZERO) > 0}


class _Entries:
    """A user's HistoricalValue rows, indexed by kind and year."""

    def __init__(self, rows):
        self.account = {}   # (year, account) -> value
        self.holdings = {}  # (year, account) -> {symbol: value}
        self.fund = {}      # (year, symbol) -> value
        for row in rows:
            if row.account_number and row.symbol:
                self.holdings.setdefault((row.year, row.account_number), {})[row.symbol] = row.value
            elif row.account_number:
                self.account[(row.year, row.account_number)] = row.value
            else:
                self.fund[(row.year, row.symbol)] = row.value
        # (year, symbol) pairs some account has a holding entry for: a fund
        # entry for the same pair would count the money twice.
        self.held_symbols = {(year, symbol) for (year, _a), held in self.holdings.items()
                             for symbol in held}

    def years(self) -> set:
        return ({y for y, _ in self.account} | {y for y, _ in self.holdings}
                | {y for y, _ in self.fund})


def _complete(entries, uploads, account, year) -> bool:
    """True when the year's holding entries are the account's full list:
    the account entry exists and the holding entries add up to it, apart
    from what capture leaves out (taken from the year-end upload when that
    upload is the one the account entry came from)."""
    held = entries.holdings.get((year, account))
    total = entries.account.get((year, account))
    if held is None or total is None:
        return False
    tolerance = CENT * (len(held) + 1)
    parts = sum(held.values(), ZERO)
    snapshot = uploads.year_end(account, year)
    leftover = ZERO
    if snapshot is not None and abs(snapshot.total - total) <= tolerance:
        leftover = snapshot.leftover
    return abs(total - parts - leftover) <= tolerance


class _Member:
    """One thing a year's total needs a value for: a whole account, or one
    symbol of a symbol-level member account."""

    def __init__(self, account, symbol=""):
        self.account = account
        self.symbol = symbol
        self.valued = set()    # years with a value
        self.not_held = set()  # years the evidence shows it wasn't held
        self.evidence = set()  # years it provably existed

    def missing_in(self, year) -> bool:
        seen = self.valued | self.evidence
        return (bool(seen) and min(seen) <= year <= max(seen)
                and year not in self.valued and year not in self.not_held)


def _missing_labels(members, year) -> list:
    """Display labels for the members missing a value in ``year``: the
    account number, plus the symbols for a symbol-level member account."""
    by_account: dict = {}
    for member in members:
        if member.missing_in(year):
            by_account.setdefault(member.account, []).append(member.symbol)
    labels = []
    for account in sorted(by_account):
        symbols = sorted(s for s in by_account[account] if s)
        labels.append(f"{account} ({', '.join(symbols)})" if symbols else account)
    return labels


def _history_years(known_years, current_year) -> list:
    """Every completed year from the first known one through last year, so
    a year nobody entered still shows (and is flagged when a member that
    existed then is missing). The current year is never included."""
    past = [y for y in known_years if y < current_year]
    if not past:
        return []
    return list(range(min(past), current_year))


def _coverage(entries, uploads, account, symbols, year) -> str:
    """Whether a symbol-level portfolio held the whole account in ``year``:
    'whole' (the year's evidence lists no other holding), 'partial' (it
    does), or 'approximate' (no evidence for the year)."""
    if _complete(entries, uploads, account, year):
        listed = {s for s, v in entries.holdings[(year, account)].items()
                  if v > 0 and not _ignored_holding(s)}
    else:
        snapshot = uploads.year_end(account, year)
        if snapshot is not None:
            listed = snapshot.listed
        else:
            held = entries.holdings.get((year, account), {})
            others = {s for s, v in held.items()
                      if v > 0 and not _ignored_holding(s)} - set(symbols)
            return "partial" if others else "approximate"
    return "whole" if listed <= set(symbols) else "partial"


def _portfolio_series(portfolio: Portfolio) -> dict:
    """Year-end values, attributable cash flows and incomplete years for a
    portfolio, by the rules in the module docstring."""
    from .account_services import portfolio_membership
    membership = portfolio_membership(portfolio)
    whole_members = set(membership.whole)
    symbol_members = membership.symbols
    accounts = whole_members | set(symbol_members)
    result = {"values": {}, "flows": {}, "missing": {}, "left_out_flows": {},
              "approximate": {}, "hidden": {}}
    if not accounts:
        return result

    member_symbols = {s for syms in symbol_members.values() for s in syms}
    entries = _Entries(HistoricalValue.objects.filter(user=portfolio.user).filter(
        Q(account_number__in=accounts) | Q(symbol__in=member_symbols)))
    uploads = _Uploads(portfolio.user, accounts)
    flows = list(HistoricalCashFlow.objects.filter(
        user=portfolio.user, account_number__in=accounts))

    whole_by_account = {}
    holding_years = {}
    for year, account in entries.holdings:
        holding_years.setdefault(account, set()).add(year)
    for account in whole_members:
        member = _Member(account)
        member.evidence |= uploads.account_years(account)
        member.evidence |= holding_years.get(account, set())
        member.evidence |= {f.year for f in flows if f.account_number == account}
        whole_by_account[account] = member
    symbol_by_pair = {}
    for account, symbols in symbol_members.items():
        for symbol in symbols:
            member = _Member(account, symbol)
            member.evidence |= uploads.symbol_years(account, symbol)
            symbol_by_pair[(account, symbol)] = member
    members = list(whole_by_account.values()) + list(symbol_by_pair.values())

    coverage = {}

    def covered(account, year):
        if (account, year) not in coverage:
            coverage[(account, year)] = _coverage(
                entries, uploads, account, symbol_members[account], year)
        return coverage[(account, year)]

    # Cash flows: whole-account members, and symbol-level member accounts in
    # years the portfolio held the whole account.
    for flow in flows:
        account = flow.account_number
        if account in symbol_members and covered(account, flow.year) == "partial":
            result["left_out_flows"].setdefault(account, set()).add(flow.year)
            continue
        year = result["flows"].setdefault(
            flow.year, {"contributions": ZERO, "withdrawals": ZERO})
        key = "contributions" if flow.flow_type == "contribution" else "withdrawals"
        year[key] += flow.amount

    current_year = current_calendar_year()
    years = entries.years() | set(result["flows"])
    for year in sorted(years | set(_history_years(years, current_year))):
        total = ZERO
        any_value = False
        for account, member in whole_by_account.items():
            if (year, account) in entries.account:
                total += entries.account[(year, account)]
                any_value = True
                member.valued.add(year)
        funds_counted = set()
        for account, symbols in symbol_members.items():
            account_value = entries.account.get((year, account))
            cover = covered(account, year)
            if account_value is not None and cover != "partial":
                total += account_value
                any_value = True
                for symbol in symbols:
                    symbol_by_pair[(account, symbol)].valued.add(year)
                if cover == "approximate":
                    result["approximate"].setdefault(year, []).append(account)
                continue
            held = entries.holdings.get((year, account), {})
            complete = _complete(entries, uploads, account, year)
            if account_value is not None and not complete:
                # Unused and not replaced by a complete holding list: say so.
                result["hidden"].setdefault(year, []).append(account)
            snapshot = uploads.year_end(account, year)
            for symbol in sorted(symbols):
                member = symbol_by_pair[(account, symbol)]
                if symbol in held:
                    total += held[symbol]
                    any_value = True
                    member.valued.add(year)
                elif complete or (snapshot is not None and symbol not in snapshot.held):
                    member.not_held.add(year)
                elif ((year, symbol) in entries.fund
                      and (year, symbol) not in entries.held_symbols):
                    member.valued.add(year)
                    any_value = True
                    if symbol not in funds_counted:
                        total += entries.fund[(year, symbol)]
                        funds_counted.add(symbol)
                elif (account_value is not None or held
                      or (year, symbol) in entries.fund):
                    # The account has a value or some holding values that
                    # year, or the symbol has a fund value left uncounted
                    # because a holding value covers it: it existed, and this
                    # member's part is unknown.
                    member.evidence.add(year)
        # A year whose total is zero (every member not held, say) shows no
        # value and can't start the benchmark.
        if any_value and total != 0:
            result["values"][year] = total

    for year in _history_years(set(result["values"]) | set(result["flows"])
                               | entries.years(), current_year):
        labels = _missing_labels(members, year)
        if labels:
            result["missing"][year] = labels
    result["left_out_flows"] = {a: sorted(y) for a, y in result["left_out_flows"].items()}
    return result


def portfolio_year_end_values(portfolio: Portfolio) -> dict:
    """{year: Decimal} year-end totals for the portfolio from HistoricalValue."""
    return _portfolio_series(portfolio)["values"]


def portfolio_cash_flows(portfolio: Portfolio) -> dict:
    """{year: {'contributions': Decimal, 'withdrawals': Decimal}} for flows the
    portfolio counts (see the module docstring)."""
    return _portfolio_series(portfolio)["flows"]


def household_year_end_totals(user) -> dict:
    """{year: {'total': Decimal or None, 'missing': [account numbers],
    'fund_overlaps': [symbols]}} for the History page.

    Each account counts once, through its account entry; holding entries are
    parts of it and never add to the total. Fund entries, which name no
    account, are added unless some account has a holding entry for the same
    symbol that year (that pair is listed in ``fund_overlaps``). A year is
    flagged when an account that existed then (a value, a cash flow or an
    upload with a positive total in or around it) has no value for it.
    Includes every completed year from the first one with data, so a year
    with nothing entered shows as missing.
    """
    entries = _Entries(HistoricalValue.objects.filter(user=user))
    flows = list(HistoricalCashFlow.objects.filter(user=user)
                 .values_list("account_number", "year"))
    upload_accounts = set(
        AccountPosition.objects.filter(upload__user=user)
        .values_list("account_number", flat=True).order_by().distinct())
    uploads = _Uploads(user, upload_accounts)
    accounts = ({a for _y, a in entries.account} | {a for _y, a in entries.holdings}
                | {a for a, _y in flows if a} | upload_accounts)

    members = {a: _Member(a) for a in accounts}
    for account, year in flows:
        if account:
            members[account].evidence.add(year)
    for account in upload_accounts:
        members[account].evidence |= uploads.account_years(account)
    for year, account in entries.holdings:
        members[account].evidence.add(year)  # its parts prove it existed

    current_year = current_calendar_year()
    totals = {}
    for year in sorted(entries.years() | {y for _a, y in flows}):
        total = None
        for account, member in members.items():
            if (year, account) in entries.account:
                total = (total or ZERO) + entries.account[(year, account)]
                member.valued.add(year)
        overlaps = []
        for (fund_year, symbol), value in sorted(entries.fund.items()):
            if fund_year != year:
                continue
            if (year, symbol) in entries.held_symbols:
                overlaps.append(symbol)
                continue
            total = (total or ZERO) + value
        totals[year] = {"total": total, "missing": [], "fund_overlaps": overlaps}
    for year in _history_years(set(totals), current_year):
        labels = _missing_labels(members.values(), year)
        if labels:
            totals.setdefault(year, {"total": None, "missing": [], "fund_overlaps": []})
            totals[year]["missing"] = labels
    return totals


def flow_adjusted_benchmark(values_by_year: dict, flows_by_year: dict,
                            benchmark: Benchmark, incomplete_years=()) -> dict:
    """Simulate 'the same dollars in the benchmark': {year: float}.

    Starts at the portfolio's first complete year-end value above zero
    (years in ``incomplete_years`` are passed over: starting from a partial
    total would understate the position); each later year the simulated
    position grows at the benchmark's return and then receives that year's
    net flows (contributions - withdrawals). Flows are applied at year-end
    (no partial-year growth), matching the one-value-per-year model.
    """
    if not values_by_year:
        return {}
    bench = {bv.year: bv.value for bv in benchmark.values.all()}
    incomplete = set(incomplete_years)
    startable_years = [y for y, v in values_by_year.items()
                       if y in bench and y not in incomplete and v > 0]
    if not startable_years:
        return {}
    start_year = min(startable_years)

    last_bench_year = max(bench)
    sim = {start_year: Decimal(values_by_year[start_year])}
    position = sim[start_year]
    prev_bench = bench[start_year]
    pending_flows = ZERO
    for year in range(start_year + 1, last_bench_year + 1):
        year_flows = flows_by_year.get(year, {})
        net_flow = (year_flows.get("contributions", ZERO)
                    - year_flows.get("withdrawals", ZERO))
        if year not in bench:
            # Benchmark-data gap: the return spans the gap, but the year's
            # flows must not vanish — carry them to the next benchmark year.
            pending_flows += net_flow
            continue
        growth = bench[year] / prev_bench
        position = position * growth + net_flow + pending_flows
        pending_flows = ZERO
        sim[year] = position
        prev_bench = bench[year]
    return sim


def portfolio_history(portfolio: Portfolio, benchmark: Benchmark | None = None,
                      current_value=None) -> dict:
    """Chart-ready history for a portfolio: yearly values, flow totals, and the
    flow-adjusted benchmark line. current_value (today's live total of the
    portfolio's member holdings) is appended as the current year's point on
    the portfolio line only.

    Rows carry ``incomplete``/``missing`` (members with no value that year),
    ``approximate`` (accounts counted whole without evidence for the year)
    and ``hidden`` (accounts whose account value isn't used because the
    portfolio held only part of them). ``left_out_flows`` maps accounts to
    the years whose cash flows are left out. ``benchmark_status`` says why
    the benchmark line starts late or is missing: 'after_incomplete',
    'hidden_flows', 'no_complete_year', 'no_benchmark_data', or None.
    """
    series = _portfolio_series(portfolio)
    values, flows, missing = series["values"], series["flows"], series["missing"]
    if not values and not flows and not missing and not series["hidden"]:
        return {"available": False}

    if benchmark is None:
        benchmark = Benchmark.objects.filter(name="S&P 500").first() or Benchmark.objects.first()
    sim = flow_adjusted_benchmark(values, flows, benchmark, set(missing)) if benchmark else {}
    status = None
    if benchmark:
        left_out_years = {y for years in series["left_out_flows"].values() for y in years}
        if sim and any(y > min(sim) for y in left_out_years):
            # The portfolio's growth includes money the benchmark never got,
            # so the comparison would favor the portfolio: hide it.
            sim = {}
            status = "hidden_flows"
        elif sim:
            if any(y < min(sim) for y in values if y in missing):
                status = "after_incomplete"
        elif any(y not in missing and v > 0 for y, v in values.items()):
            status = "no_benchmark_data"
        elif values:
            status = "no_complete_year"
    # Years whose benchmark value is a fetched mid-year estimate, not a close.
    provisional_years = set(
        benchmark.values.filter(is_provisional=True).values_list("year", flat=True)
    ) if benchmark else set()

    years = sorted(set(values) | set(flows) | set(sim) | set(missing)
                   | set(series["hidden"]) | set(series["approximate"]))
    current_year = current_calendar_year()
    if current_value and current_value > 0 and current_year not in values:
        if current_year not in years:
            years.append(current_year)

    rows = []
    for year in years:
        year_flows = flows.get(year, {})
        value = values.get(year)
        if value is None and year == current_year and current_value:
            value = Decimal(str(current_value))
        rows.append({
            "year": year,
            "value": float(value) if value is not None else None,
            "is_live": year == current_year and year not in values and current_value is not None,
            "incomplete": year in missing,
            "missing": missing.get(year, []),
            "approximate": sorted(series["approximate"].get(year, [])),
            "hidden": sorted(series["hidden"].get(year, [])),
            "contributions": float(year_flows.get("contributions", 0)),
            "withdrawals": float(year_flows.get("withdrawals", 0)),
            "benchmark": float(sim[year]) if year in sim else None,
            "benchmark_estimated": year in sim and year in provisional_years,
        })

    return {
        "available": True,
        "benchmark": benchmark,
        "benchmarks": list(Benchmark.objects.all()),
        "rows": rows,
        "years": [r["year"] for r in rows],
        "values": [r["value"] for r in rows],
        "benchmark_values": [r["benchmark"] for r in rows],
        "incomplete_years": sorted(missing),
        "benchmark_start": min(sim) if sim else None,
        "benchmark_status": status,
        "left_out_flows": series["left_out_flows"],
        "approximate_accounts": sorted({a for accts in series["approximate"].values()
                                        for a in accts}),
        "hidden_accounts": sorted({a for accts in series["hidden"].values() for a in accts}),
    }


def import_history_csv(file_obj, user) -> dict:
    """Import year-end values and cash flows from a CSV (all-or-nothing).

    Columns: Year, Type (value|contribution|withdrawal), Account Number,
    Symbol, Label, Amount. Value rows update-or-create (same as the form);
    flow rows that exactly match an existing one are skipped, so re-uploading
    a file never double-counts. Raises ValueError listing every bad row.
    """
    import csv
    import io

    from django.db import transaction

    from .account_services import _parse_money
    from .models import HistoricalCashFlow, HistoricalValue

    data = file_obj.read()
    if isinstance(data, bytes):
        data = data.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(data))
    if reader.fieldnames is None:
        raise ValueError("The CSV file is empty.")
    headers = {(h or "").strip().lower(): h for h in reader.fieldnames}
    required = ["year", "type", "amount"]
    missing = [h for h in required if h not in headers]
    if missing:
        raise ValueError(
            f"Missing column(s): {', '.join(missing)}. Expected: "
            "Year, Type, Account Number, Symbol, Label, Amount."
        )

    def _cell(row, name):
        header = headers.get(name)
        return (row.get(header) or "").strip() if header else ""

    errors = []
    parsed_rows = []
    for line_no, row in enumerate(reader, start=2):  # 1 is the header line
        if not any((v or "").strip() for v in row.values()):
            continue  # blank line
        row_type = _cell(row, "type").lower()
        year_raw = _cell(row, "year")
        account = _cell(row, "account number")
        symbol = _cell(row, "symbol")
        label = _cell(row, "label")
        amount = _parse_money(_cell(row, "amount"))

        problems = []
        try:
            year = int(year_raw)
            if not 1900 <= year <= 2100:
                problems.append("year out of range")
        except ValueError:
            year = None
            problems.append(f"bad year '{year_raw}'")
        if row_type not in ("value", "contribution", "withdrawal"):
            problems.append(f"bad type '{row_type}' (use value/contribution/withdrawal)")
        if amount is None:
            problems.append("amount must be a dollar value")
        elif row_type == "value" and amount < 0:
            problems.append("a value can't be negative (use 0 for an emptied account)")
        elif row_type != "value" and amount <= 0:
            problems.append("amount must be a positive dollar value")
        if row_type == "value" and not account and not symbol:
            problems.append("value rows need an Account Number, a Symbol, or both "
                            "(both: one holding in that account)")
        if row_type in ("contribution", "withdrawal") and symbol:
            problems.append("flow rows use Account Number, not Symbol")

        if problems:
            errors.append(f"Row {line_no}: {'; '.join(problems)}")
        else:
            parsed_rows.append((row_type, year, account, symbol, label, amount))

    if errors:
        raise ValueError("Nothing imported. " + " | ".join(errors[:10])
                         + (f" | …and {len(errors) - 10} more" if len(errors) > 10 else ""))
    if not parsed_rows:
        raise ValueError("No data rows found in the CSV.")

    created = updated = skipped = 0
    with transaction.atomic():
        for row_type, year, account, symbol, label, amount in parsed_rows:
            if row_type == "value":
                _, was_created = HistoricalValue.objects.update_or_create(
                    user=user, year=year, account_number=account, symbol=symbol,
                    defaults={"value": amount},
                )
                created += was_created
                updated += not was_created
            else:
                exists = HistoricalCashFlow.objects.filter(
                    user=user, year=year, flow_type=row_type,
                    account_number=account, label=label, amount=amount,
                ).exists()
                if exists:
                    skipped += 1
                else:
                    HistoricalCashFlow.objects.create(
                        user=user, year=year, flow_type=row_type,
                        account_number=account, label=label, amount=amount,
                    )
                    created += 1
    return {"created": created, "updated": updated, "skipped": skipped}


def import_benchmark_csv(file_obj) -> dict:
    """Import benchmark year-end closes from a CSV (all-or-nothing, admin).

    Columns: Benchmark, Year, Value. Unknown benchmarks are created; values
    update-or-create and clear any provisional (fetched) flag.
    """
    import csv
    import io

    from django.db import transaction

    from .account_services import _parse_money
    from .models import BenchmarkValue

    data = file_obj.read()
    if isinstance(data, bytes):
        data = data.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(data))
    if reader.fieldnames is None:
        raise ValueError("The CSV file is empty.")
    headers = {(h or "").strip().lower(): h for h in reader.fieldnames}
    missing = [h for h in ("benchmark", "year", "value") if h not in headers]
    if missing:
        raise ValueError(f"Missing column(s): {', '.join(missing)}. "
                         "Expected: Benchmark, Year, Value.")

    def _cell(row, name):
        return (row.get(headers[name]) or "").strip()

    errors = []
    parsed_rows = []
    for line_no, row in enumerate(reader, start=2):
        if not any((v or "").strip() for v in row.values()):
            continue
        name = _cell(row, "benchmark")
        value = _parse_money(_cell(row, "value"))
        problems = []
        try:
            year = int(_cell(row, "year"))
            if not 1900 <= year <= 2100:
                problems.append("year out of range")
        except ValueError:
            year = None
            problems.append(f"bad year '{_cell(row, 'year')}'")
        if not name:
            problems.append("benchmark name is required")
        if value is None or value <= 0:
            problems.append("value must be a positive number")
        if problems:
            errors.append(f"Row {line_no}: {'; '.join(problems)}")
        else:
            parsed_rows.append((name, year, value))

    if errors:
        raise ValueError("Nothing imported. " + " | ".join(errors[:10])
                         + (f" | …and {len(errors) - 10} more" if len(errors) > 10 else ""))
    if not parsed_rows:
        raise ValueError("No data rows found in the CSV.")

    created = updated = 0
    with transaction.atomic():
        for name, year, value in parsed_rows:
            benchmark, _ = Benchmark.objects.get_or_create(name=name)
            _, was_created = BenchmarkValue.objects.update_or_create(
                benchmark=benchmark, year=year,
                defaults={"value": value, "is_provisional": False, "as_of": None},
            )
            created += was_created
            updated += not was_created
    return {"created": created, "updated": updated}
