"""Describe fixed holdout quarters and attribute the nine strategies by trade exit."""

import argparse
from decimal import Decimal
from math import log, sqrt
from pathlib import Path
from statistics import median, stdev

from acquire import DEFAULT_DATA, read_main
from artifacts import load_trades, read_holdout_summaries, write_csv
from run import NINE, utc_date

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


def generate_report(daily, output, *, ids=NINE):
    windows = {sid: (HOLDOUT[0][0], HOLDOUT[-1][1]) for sid in ids}
    summaries = read_holdout_summaries(output / "holdout.csv", windows)
    ledgers = {sid: load_trades(output / "details" / f"{sid}-trades.csv.gz", summaries[sid])
               for sid in windows}
    benchmark = median(market_metrics(daily, a, b)[1] for a, b in TRAIN)
    quarters = {(a, b): market_metrics(daily, a, b) for a, b in HOLDOUT}
    rows = []
    for sid, trades in ledgers.items():
        for (start, end), (move, volatility) in quarters.items():
            start_at, end_at = utc_date(start), utc_date(end)
            # An exit at the exact final boundary belongs to the last quarter.
            closed = [t for t in trades if start_at <= t.exit_timestamp < end_at
                      or (end == HOLDOUT[-1][1] and t.exit_timestamp == end_at)]
            rows.append(dict(
                id=sid, start=start, end=end, exit_trade_count=len(closed),
                net_usd=sum((t.net_pnl for t in closed), Decimal(0)),
                market_return_pct=move, annualized_daily_vol_pct=volatility,
                training_median_vol_pct=benchmark,
                market="bullish" if move > 2 else "bearish" if move < -2 else "sideways",
                volatility="high" if volatility > benchmark else "low",
            ))
    write_csv(output / "regimes.csv", rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--output", type=Path, default=DEFAULT_DATA / "results")
    args = parser.parse_args()
    candles, _ = read_main(args.data / "eurusd-30m.json.gz")
    daily = {c.timestamp.date(): float(c.prices.close) for c in candles}
    generate_report(daily, args.output)


if __name__ == "__main__":
    main()
