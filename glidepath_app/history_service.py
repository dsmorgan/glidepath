"""Historical year-end portfolio values, cash-flow totals, and the
flow-adjusted benchmark comparison.

All series are yearly, valued as of Dec 31 (matching HistoricalValue /
BenchmarkValue semantics). A HistoricalValue is one of three kinds: an
*account entry* (account number only), a *holding entry* (account number and
symbol; ``capture_year_end_values`` records one per holding next to the
account entry) or a *fund entry* (symbol only: a user-wide total, kept for
backfills). A portfolio-year follows the portfolio's members (ADR-0014):

- A whole-account member (``PortfolioAccount``) counts its account entry, or
  failing that the sum of its holding entries. Fund entries never stand in
  for it: a fund entry doesn't say which account it was in.
- A symbol-level member account counts its member symbols' holding entries
  when the account has holding entries that year (a member symbol without
  one wasn't held). Without them it counts the account entry, but only when
  the portfolio lists every holding in the account's current snapshot (or
  the account has no snapshot); otherwise fund entries for its symbols fill
  in, each symbol counted once.

Cash flows are recorded per account, so a portfolio counts them only for the
accounts it holds whole by either rule above. Flows of an account it holds
only part of are left out and reported.

A year is incomplete when a member that existed then has no value for it. A
member exists from the first to the last year with evidence of it: a value,
a cash flow, or an upload that holds it. The flow-adjusted benchmark starts
at the first complete year.
"""
from .timeutil import current_calendar_year
from decimal import Decimal

from django.db.models import Max, Min, Q
from django.utils import timezone

from .models import (
    AccountPosition, Benchmark, HistoricalCashFlow, HistoricalValue, Portfolio,
)


def _local_year(moment) -> int:
    if timezone.is_aware(moment):
        moment = timezone.localtime(moment)
    return moment.year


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

    def whole_account_value(self, year, account):
        """The account's value for the year: its account entry, else the sum
        of its holding entries, else None."""
        if (year, account) in self.account:
            return self.account[(year, account)]
        held = self.holdings.get((year, account))
        if held is not None:
            return sum(held.values(), Decimal("0"))
        return None

    def years(self) -> set:
        return ({y for y, _ in self.account} | {y for y, _ in self.holdings}
                | {y for y, _ in self.fund})


def _upload_years(user, accounts) -> dict:
    """{(account, symbol): (first_year, last_year)} of the uploads that hold
    each position: evidence the holding existed in those years."""
    if not accounts:
        return {}
    rows = (AccountPosition.objects
            .filter(upload__user=user, account_number__in=accounts)
            .values("account_number", "symbol").order_by()
            .annotate(first=Min("upload__as_of"), last=Max("upload__as_of")))
    return {(r["account_number"], r["symbol"]): (_local_year(r["first"]), _local_year(r["last"]))
            for r in rows if r["first"] is not None}


class _Member:
    """One thing a year's total needs a value for: a whole account, or one
    symbol of a symbol-level member account."""

    def __init__(self, account, symbol=""):
        self.account = account
        self.symbol = symbol
        self.valued = set()    # years with a value
        self.evidence = set()  # years it provably existed

    def missing_in(self, year) -> bool:
        seen = self.valued | self.evidence
        return (bool(seen) and min(seen) <= year <= max(seen)
                and year not in self.valued)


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
    existed then is missing)."""
    past = [y for y in known_years if y < current_year]
    if not past:
        return []
    return list(range(min(past), current_year))


def _portfolio_series(portfolio: Portfolio) -> dict:
    """Year-end values, attributable cash flows and incomplete years for a
    portfolio, by the rules in the module docstring."""
    from .account_services import member_holdings
    holdings = member_holdings(portfolio)
    membership = holdings["membership"]
    whole_members = set(membership.whole)
    symbol_members = membership.symbols
    # Symbol-level member accounts the portfolio holds only part of now.
    partly_held = {p.account_number for p in holdings["excluded"]} & set(symbol_members)
    accounts = whole_members | set(symbol_members)
    result = {"values": {}, "flows": {}, "missing": {}, "left_out_flows": {}}
    if not accounts:
        return result

    member_symbols = {s for syms in symbol_members.values() for s in syms}
    entries = _Entries(HistoricalValue.objects.filter(user=portfolio.user).filter(
        Q(account_number__in=accounts)
        | Q(account_number="", symbol__in=member_symbols)))
    uploads = _upload_years(portfolio.user, accounts)

    # Cash flows: whole-account members and symbol-level members held whole.
    flow_years: dict = {}
    for flow in HistoricalCashFlow.objects.filter(
            user=portfolio.user, account_number__in=accounts):
        flow_years.setdefault(flow.account_number, set()).add(flow.year)
        if flow.account_number in partly_held:
            result["left_out_flows"][flow.account_number] = (
                result["left_out_flows"].get(flow.account_number, 0) + 1)
            continue
        year = result["flows"].setdefault(
            flow.year, {"contributions": Decimal("0"), "withdrawals": Decimal("0")})
        key = "contributions" if flow.flow_type == "contribution" else "withdrawals"
        year[key] += flow.amount

    members = []
    whole_by_account = {}
    for account in whole_members:
        member = _Member(account)
        member.evidence |= flow_years.get(account, set())
        for (acct, _sym), span in uploads.items():
            if acct == account:
                member.evidence |= set(span)
        whole_by_account[account] = member
        members.append(member)
    symbol_by_pair = {}
    for account, symbols in symbol_members.items():
        for symbol in symbols:
            member = _Member(account, symbol)
            span = uploads.get((account, symbol))
            if span:
                member.evidence |= set(span)
            symbol_by_pair[(account, symbol)] = member
            members.append(member)

    current_year = current_calendar_year()
    known_years = entries.years() | set(result["flows"])
    for year in sorted(known_years):
        total = Decimal("0")
        any_value = False
        for account, member in whole_by_account.items():
            value = entries.whole_account_value(year, account)
            if value is not None:
                total += value
                any_value = True
                member.valued.add(year)
        funds_counted = set()
        for account, symbols in symbol_members.items():
            held = entries.holdings.get((year, account))
            if held is not None:
                # The account's holdings that year: a member symbol missing
                # from them wasn't held, so it counts as zero.
                total += sum((held.get(s, Decimal("0")) for s in symbols), Decimal("0"))
                any_value = True
                for symbol in symbols:
                    symbol_by_pair[(account, symbol)].valued.add(year)
            elif account not in partly_held and (year, account) in entries.account:
                total += entries.account[(year, account)]
                any_value = True
                for symbol in symbols:
                    symbol_by_pair[(account, symbol)].valued.add(year)
            else:
                for symbol in symbols:
                    if (year, symbol) in entries.fund:
                        symbol_by_pair[(account, symbol)].valued.add(year)
                        if symbol not in funds_counted:
                            total += entries.fund[(year, symbol)]
                            funds_counted.add(symbol)
                        any_value = True
        if any_value:
            result["values"][year] = total

    for year in _history_years(set(result["values"]) | set(result["flows"]), current_year):
        labels = _missing_labels(members, year)
        if labels:
            result["missing"][year] = labels
    return result


def portfolio_year_end_values(portfolio: Portfolio) -> dict:
    """{year: Decimal} year-end totals for the portfolio from HistoricalValue."""
    return _portfolio_series(portfolio)["values"]


def portfolio_cash_flows(portfolio: Portfolio) -> dict:
    """{year: {'contributions': Decimal, 'withdrawals': Decimal}} for flows of
    the accounts the portfolio holds whole (see the module docstring)."""
    return _portfolio_series(portfolio)["flows"]


def household_year_end_totals(user) -> dict:
    """{year: {'total': Decimal or None, 'missing': [account numbers]}} for
    the History page.

    Each account counts once: its account entry, else the sum of its holding
    entries (holding entries never add to an account entry). Fund entries,
    which name no account, are added as they are. A year is flagged when an
    account that existed then (a value, a cash flow or an upload in or around
    it) has no value for it. Includes every completed year from the first
    one with data, so a year with nothing entered shows as missing.
    """
    entries = _Entries(HistoricalValue.objects.filter(user=user))
    flows = HistoricalCashFlow.objects.filter(user=user).exclude(account_number="")
    accounts = ({a for _y, a in entries.account} | {a for _y, a in entries.holdings}
                | set(flows.values_list("account_number", flat=True)))
    uploads = _upload_years(user, set(
        AccountPosition.objects.filter(upload__user=user)
        .values_list("account_number", flat=True).order_by().distinct()))
    accounts |= {a for a, _s in uploads}

    members = {a: _Member(a) for a in accounts}
    for flow_account, flow_year in flows.values_list("account_number", "year"):
        members[flow_account].evidence.add(flow_year)
    for (account, _symbol), span in uploads.items():
        members[account].evidence |= set(span)

    current_year = current_calendar_year()
    flow_years = set(HistoricalCashFlow.objects.filter(user=user).values_list("year", flat=True))
    totals = {}
    for year in sorted(entries.years() | flow_years):
        total = None
        for account, member in members.items():
            value = entries.whole_account_value(year, account)
            if value is not None:
                total = (total or Decimal("0")) + value
                member.valued.add(year)
        for (fund_year, _symbol), value in entries.fund.items():
            if fund_year == year:
                total = (total or Decimal("0")) + value
        totals[year] = {"total": total, "missing": []}
    for year in _history_years(set(totals), current_year):
        labels = _missing_labels(members.values(), year)
        if labels:
            totals.setdefault(year, {"total": None, "missing": []})["missing"] = labels
    return totals


def flow_adjusted_benchmark(values_by_year: dict, flows_by_year: dict,
                            benchmark: Benchmark, incomplete_years=()) -> dict:
    """Simulate 'the same dollars in the benchmark': {year: float}.

    Starts at the portfolio's first complete year-end value (years in
    ``incomplete_years`` are passed over: starting from a partial total
    would understate the position); each later year the simulated position
    grows at the benchmark's return and then receives that year's net flows
    (contributions - withdrawals). Flows are applied at year-end (no
    partial-year growth), matching the one-value-per-year model.
    """
    if not values_by_year:
        return {}
    bench = {bv.year: bv.value for bv in benchmark.values.all()}
    incomplete = set(incomplete_years)
    startable_years = [y for y in values_by_year if y in bench and y not in incomplete]
    if not startable_years:
        return {}
    start_year = min(startable_years)

    last_bench_year = max(bench)
    sim = {start_year: Decimal(values_by_year[start_year])}
    position = sim[start_year]
    prev_bench = bench[start_year]
    pending_flows = Decimal("0")
    for year in range(start_year + 1, last_bench_year + 1):
        year_flows = flows_by_year.get(year, {})
        net_flow = (year_flows.get("contributions", Decimal("0"))
                    - year_flows.get("withdrawals", Decimal("0")))
        if year not in bench:
            # Benchmark-data gap: the return spans the gap, but the year's
            # flows must not vanish — carry them to the next benchmark year.
            pending_flows += net_flow
            continue
        growth = bench[year] / prev_bench
        position = position * growth + net_flow + pending_flows
        pending_flows = Decimal("0")
        sim[year] = position
        prev_bench = bench[year]
    return sim


def portfolio_history(portfolio: Portfolio, benchmark: Benchmark | None = None,
                      current_value=None) -> dict:
    """Chart-ready history for a portfolio: yearly values, flow totals, and the
    flow-adjusted benchmark line. current_value (today's live total of the
    portfolio's member holdings) is appended as the current year's point on
    the portfolio line only.

    Rows carry ``incomplete`` and ``missing`` (members with no value that
    year); ``left_out_flows`` lists the accounts whose cash flows are left
    out because the portfolio holds only part of them.
    """
    series = _portfolio_series(portfolio)
    values, flows, missing = series["values"], series["flows"], series["missing"]
    if not values and not flows and not missing:
        return {"available": False}

    if benchmark is None:
        benchmark = Benchmark.objects.filter(name="S&P 500").first() or Benchmark.objects.first()
    sim = flow_adjusted_benchmark(values, flows, benchmark, set(missing)) if benchmark else {}
    # Years whose benchmark value is a fetched mid-year estimate, not a close.
    provisional_years = set(
        benchmark.values.filter(is_provisional=True).values_list("year", flat=True)
    ) if benchmark else set()

    years = sorted(set(values) | set(flows) | set(sim) | set(missing))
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
            "contributions": float(year_flows.get("contributions", 0)),
            "withdrawals": float(year_flows.get("withdrawals", 0)),
            "benchmark": float(sim[year]) if year in sim else None,
            "benchmark_estimated": year in sim and year in provisional_years,
        })

    # The benchmark passed over incomplete years before its start (or found
    # no complete year at all): the template says so.
    incomplete_valued = [y for y in values if y in missing]
    benchmark_start = min(sim) if sim else None
    benchmark_skipped = bool(benchmark) and any(
        benchmark_start is None or y < benchmark_start for y in incomplete_valued)
    return {
        "available": True,
        "benchmark": benchmark,
        "benchmarks": list(Benchmark.objects.all()),
        "rows": rows,
        "years": [r["year"] for r in rows],
        "values": [r["value"] for r in rows],
        "benchmark_values": [r["benchmark"] for r in rows],
        "incomplete_years": sorted(missing),
        "benchmark_start": benchmark_start,
        "benchmark_skipped_incomplete": benchmark_skipped,
        "left_out_flows": sorted(series["left_out_flows"]),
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
        if amount is None or amount <= 0:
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
