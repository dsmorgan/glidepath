"""Historical year-end portfolio values, cash-flow totals, and the
flow-adjusted benchmark comparison.

All series are yearly, valued as of Dec 31 (matching HistoricalValue /
BenchmarkValue semantics). A portfolio-year value is summed with account-level
precedence: for each account in the portfolio, an account-level entry wins;
symbol-level entries only cover holdings whose account has no entry (each
distinct symbol counted once).
"""
from .timeutil import current_calendar_year
from decimal import Decimal

from django.db.models import Q

from .models import Benchmark, HistoricalCashFlow, HistoricalValue, Portfolio


def portfolio_year_end_values(portfolio: Portfolio) -> dict:
    """{year: Decimal} year-end totals for the portfolio from HistoricalValue."""
    # Symbol-level members plus each whole-account member's current holdings
    # (#113); how history follows membership over time is #114.
    from .account_services import member_pairs, portfolio_membership
    items = member_pairs(portfolio)
    accounts = portfolio_membership(portfolio).accounts
    if not accounts:
        return {}
    symbols = {sym for _acct, sym in items}

    entries = list(HistoricalValue.objects.filter(user=portfolio.user).filter(
        Q(account_number__in=accounts) | Q(symbol__in=symbols)
    ))

    by_year: dict[int, Decimal] = {}
    # (year -> set of accounts covered by an account-level entry)
    covered: dict[int, set] = {}
    for entry in entries:
        if entry.account_number:
            by_year[entry.year] = by_year.get(entry.year, Decimal("0")) + entry.value
            covered.setdefault(entry.year, set()).add(entry.account_number)

    # Symbol-level entries fill in only for holdings whose account isn't covered.
    for entry in entries:
        if entry.symbol:
            uncovered_accounts = accounts - covered.get(entry.year, set())
            if any(sym == entry.symbol and acct in uncovered_accounts for acct, sym in items):
                by_year[entry.year] = by_year.get(entry.year, Decimal("0")) + entry.value
    return by_year


def portfolio_cash_flows(portfolio: Portfolio) -> dict:
    """{year: {'contributions': Decimal, 'withdrawals': Decimal}} for flows
    attributed to the portfolio's accounts."""
    from .account_services import portfolio_membership
    accounts = portfolio_membership(portfolio).accounts
    flows: dict[int, dict] = {}
    for flow in HistoricalCashFlow.objects.filter(
        user=portfolio.user, account_number__in=accounts
    ):
        year = flows.setdefault(
            flow.year, {"contributions": Decimal("0"), "withdrawals": Decimal("0")}
        )
        key = "contributions" if flow.flow_type == "contribution" else "withdrawals"
        year[key] += flow.amount
    return flows


def flow_adjusted_benchmark(values_by_year: dict, flows_by_year: dict,
                            benchmark: Benchmark) -> dict:
    """Simulate 'the same dollars in the benchmark': {year: float}.

    Starts at the portfolio's first tracked year-end value; each later year the
    simulated position grows at the benchmark's return and then receives that
    year's net flows (contributions - withdrawals). Flows are applied at
    year-end (no partial-year growth), matching the one-value-per-year model.
    """
    if not values_by_year:
        return {}
    bench = {bv.year: bv.value for bv in benchmark.values.all()}
    startable_years = [y for y in values_by_year if y in bench]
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
    flow-adjusted benchmark line. current_value (today's live total) is
    appended as the current year's point on the portfolio line only."""
    values = portfolio_year_end_values(portfolio)
    flows = portfolio_cash_flows(portfolio)
    if not values and not flows:
        return {"available": False}

    if benchmark is None:
        benchmark = Benchmark.objects.filter(name="S&P 500").first() or Benchmark.objects.first()
    sim = flow_adjusted_benchmark(values, flows, benchmark) if benchmark else {}
    # Years whose benchmark value is a fetched mid-year estimate, not a close.
    provisional_years = set(
        benchmark.values.filter(is_provisional=True).values_list("year", flat=True)
    ) if benchmark else set()

    years = sorted(set(values) | set(flows) | set(sim))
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
        if row_type == "value" and bool(account) == bool(symbol):
            problems.append("value rows need an Account Number OR a Symbol (exactly one)")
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
