"""Describe fixed holdout quarters and attribute the nine strategies by trade exit."""

import argparse
import csv
from datetime import datetime
from decimal import Decimal
import gzip
from math import log, sqrt
from pathlib import Path
from statistics import median, stdev

from acquire import DEFAULT_DATA, read_main
from run import NINE, write_csv

TRAIN = (
    ("2023-11-01", "2024-01-01"), ("2024-01-01", "2024-04-01"),
    ("2024-04-01", "2024-07-01"), ("2024-07-01", "2024-10-01"),
    ("2024-10-01", "2025-01-01"),
)
HOLDOUT = (
    ("2026-01-01", "2026-04-01"), ("2026-04-01", "2026-07-01"),
    ("2026-07-01", "2026-10-01"), ("2026-10-01", "2026-11-01"),
)


def market_metrics(daily, start, end):
    marks = [p for day, p in daily.items() if start <= day.isoformat() < end]
    returns = [log(b / a) for a, b in zip(marks, marks[1:])]
    return 100 * (marks[-1] / marks[0] - 1), 100 * stdev(returns) * sqrt(252)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--output", type=Path, default=DEFAULT_DATA / "results")
    args = parser.parse_args()
    candles, _ = read_main(args.data / "eurusd-30m.json.gz")
    daily = {c.timestamp.date(): float(c.prices.close) for c in candles}
    benchmark = median(market_metrics(daily, a, b)[1] for a, b in TRAIN)
    rows = []
    for sid in NINE:
        path = args.output / "details" / f"{sid}-trades.csv.gz"
        if path.exists():
            with gzip.open(path, "rt") as src:
                trades = list(csv.DictReader(src))
        else:
            trades = []
        for start, end in HOLDOUT:
            move, volatility = market_metrics(daily, start, end)
            closed = [t for t in trades if start <=
                      datetime.fromisoformat(t["exit_timestamp"]).date().isoformat() < end]
            rows.append(dict(
                id=sid, start=start, end=end, exit_trade_count=len(closed),
                net_usd=sum((Decimal(t["net_pnl"]) for t in closed), Decimal(0)),
                market_return_pct=move, annualized_daily_vol_pct=volatility,
                training_median_vol_pct=benchmark,
                market="bullish" if move > 2 else "bearish" if move < -2 else "sideways",
                volatility="high" if volatility > benchmark else "low",
            ))
    write_csv(args.output / "regimes.csv", rows)


if __name__ == "__main__":
    main()
