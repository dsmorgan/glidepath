"""Historical year-end portfolio values, cash-flow totals, and the
flow-adjusted benchmark comparison.

All series are yearly, valued as of Dec 31 (matching HistoricalValue /
BenchmarkValue semantics). A portfolio-year value is summed with account-level
precedence: for each account in the portfolio, an account-level entry wins;
symbol-level entries only cover holdings whose account has no entry (each
distinct symbol counted once).
"""
from datetime import datetime
from decimal import Decimal

from django.db.models import Q

from .models import Benchmark, HistoricalCashFlow, HistoricalValue, Portfolio


def portfolio_year_end_values(portfolio: Portfolio) -> dict:
    """{year: Decimal} year-end totals for the portfolio from HistoricalValue."""
    items = list(portfolio.items.values_list("account_number", "symbol"))
    if not items:
        return {}
    accounts = {acct for acct, _sym in items}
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
    accounts = {acct for acct, _sym in portfolio.items.values_list("account_number", "symbol")}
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
    current_year = datetime.now().year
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
