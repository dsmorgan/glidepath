"""Seed the S&P 500 benchmark with Dec-31 closing values, 1995-2025.

Values are the index's last-trading-day close for each year. Future years
(and other indexes) are maintained by admins on the History page.
"""
from decimal import Decimal

from django.db import migrations

SP500_NAME = "S&P 500"

# year -> last-trading-day close
SP500_CLOSES = {
    1995: "615.93",
    1996: "740.74",
    1997: "970.43",
    1998: "1229.23",
    1999: "1469.25",
    2000: "1320.28",
    2001: "1148.08",
    2002: "879.82",
    2003: "1111.92",
    2004: "1211.92",
    2005: "1248.29",
    2006: "1418.30",
    2007: "1468.36",
    2008: "903.25",
    2009: "1115.10",
    2010: "1257.64",
    2011: "1257.60",
    2012: "1426.19",
    2013: "1848.36",
    2014: "2058.90",
    2015: "2043.94",
    2016: "2238.83",
    2017: "2673.61",
    2018: "2506.85",
    2019: "3230.78",
    2020: "3756.07",
    2021: "4766.18",
    2022: "3839.50",
    2023: "4769.83",
    2024: "5881.63",
    2025: "6845.50",
}


def seed_sp500(apps, schema_editor):
    Benchmark = apps.get_model("glidepath_app", "Benchmark")
    BenchmarkValue = apps.get_model("glidepath_app", "BenchmarkValue")
    benchmark, _ = Benchmark.objects.get_or_create(name=SP500_NAME)
    for year, close in SP500_CLOSES.items():
        BenchmarkValue.objects.get_or_create(
            benchmark=benchmark, year=year, defaults={"value": Decimal(close)}
        )


def unseed_sp500(apps, schema_editor):
    Benchmark = apps.get_model("glidepath_app", "Benchmark")
    Benchmark.objects.filter(name=SP500_NAME).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("glidepath_app", "0028_benchmark_historicalvalue_historicalcashflow_and_more"),
    ]

    operations = [
        migrations.RunPython(seed_sp500, unseed_sp500),
    ]
