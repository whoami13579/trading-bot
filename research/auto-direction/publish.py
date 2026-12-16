"""Export compact, LF-terminated study tables and a standalone SVG comparison."""

import argparse
import csv
from datetime import date
from pathlib import Path

from acquire import DEFAULT_DATA
from artifacts import load_trades, read_holdout_summaries
from run import NINE, WINDOWS, manifest

SERIES = {
    "A-B": ("Default BUY", "#2563eb"),
    "C": ("Manual SELL", "#8a580e"),
    "D": ("Direct HMA", "#b91c4c"),
    "G-strict": ("Strict H1/H4", "#04785a"),
}


def chart(path, daily):
    width, x0, x1 = 780, 64, 750
    lo, hi = date(2026, 1, 1), date(2026, 11, 1)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="510" '
        f'viewBox="0 0 {width} 510" role="img" aria-labelledby="title description">',
        '<title id="title">EURUSD HMA holdout daily equity and drawdown</title>',
        '<desc id="description">Strict H1/H4 agreement lost less than all three '
        'baselines in the January to October 2026 holdout.</desc>',
        '<rect width="100%" height="100%" fill="white"/>',
        '<g fill="#182339" font-family="sans-serif" font-size="12">',
        '<text x="64" y="28" font-size="18" font-weight="bold">EURUSD MINUTE_30 holdout</text>',
    ]

    def xpos(stamp):
        return x0 + (x1 - x0) * (stamp - lo).days / (hi - lo).days

    for field, label, ticks, top, bottom in (
        ("equity_usd", "Daily equity (USD)", (975, 980, 985, 990, 995, 1000, 1005), 70, 236),
        ("drawdown_usd", "Daily drawdown (USD)", (0, 5, 10, 15, 20, 25, 30), 292, 452),
    ):
        minimum, maximum = min(ticks), max(ticks)

        def ypos(value):
            fraction = (value - minimum) / (maximum - minimum)
            return top + (bottom - top) * (fraction if field == "drawdown_usd" else 1 - fraction)

        parts.append(f'<text x="{x0}" y="{top - 12}" font-weight="bold">{label}</text>')
        for tick in ticks:
            y = ypos(tick)
            parts.append(f'<path d="M{x0} {y:.1f}H{x1}" stroke="#d8dfeb"/>')
            parts.append(f'<text x="{x0 - 8}" y="{y + 4:.1f}" text-anchor="end">{tick}</text>')
        for month in (1, 3, 5, 7, 9, 11):
            stamp = date(2026, month, 1)
            x = xpos(stamp)
            parts.append(f'<path d="M{x:.1f} {top}V{bottom}" stroke="#edf0f5"/>')
            parts.append(f'<text x="{x:.1f}" y="{bottom + 17}" text-anchor="middle">'
                         f'{stamp:%b}</text>')
        for sid, (_, color) in SERIES.items():
            coords = " ".join(
                f'{xpos(date.fromisoformat(row["date"])):.1f},{ypos(float(row[field])):.1f}'
                for row in daily[sid]
            )
            parts.append(f'<polyline fill="none" stroke="{color}" stroke-width="1.6" '
                         f'points="{coords}"/>')
    for i, (name, color) in enumerate(SERIES.values()):
        x = x0 + i * 150
        parts.append(f'<path d="M{x} 491h20" stroke="{color}" stroke-width="2"/>')
        parts.append(f'<text x="{x + 25}" y="495">{name}</text>')
    parts.append("</g></svg>")
    path.write_text("\n".join(parts) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_DATA / "results")
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    src, dest = args.output, args.destination
    windows = {}
    for spec in manifest():
        _, start, end = WINDOWS[spec.dataset][-1]
        windows[spec.id] = (start, end)
    for sid, summary in read_holdout_summaries(src / "holdout.csv", windows).items():
        load_trades(src / "details" / f"{sid}-trades.csv.gz", summary)
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("study.json", "freeze.json", "ranking.csv", "development.csv",
                 "development-sides.csv", "holdout.csv", "holdout-sides.csv", "regimes.csv"):
        # read_text normalizes line endings. freeze.json retains exact hashes of
        # the original (unpublished) run files.
        (dest / name).write_text((src / name).read_text())
    daily = {}
    for sid in NINE:
        with (src / "details" / f"{sid}-daily.csv").open() as f:
            daily[sid] = list(csv.DictReader(f))
    with (dest / "holdout-daily-equity.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=("id", "date", "equity_usd", "drawdown_usd"),
                                lineterminator="\n")
        writer.writeheader()
        writer.writerows(dict(id=sid, **row) for sid, rows in daily.items() for row in rows)
    chart(dest / "holdout-equity-drawdown.svg", daily)


if __name__ == "__main__":
    main()
