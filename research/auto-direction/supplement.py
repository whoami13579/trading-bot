"""Reproduce frozen metrics and run the post-hoc PR #26 matched controls."""

import argparse
from collections import Counter
from dataclasses import asdict, replace
import csv
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import platform

from acquire import DEFAULT_DATA
from artifacts import write_csv
from run import (
    COSTS, FRAMES, NINE, POLICY, ROOT, build, complete_ends, manifest, prepare,
    run_spec, write_json,
)
from trading_bot.backtesting.auto_direction import (
    NEUTRAL, SIDES, combined_trend, expected_completion,
)
from trading_bot.backtesting.evaluation import sha256_file
from trading_bot.backtesting.models import DataError
from trading_bot.backtesting.timeframes import floor_time

REVIEWED = "3fff9bfb647356ab47adaa1ec4b50ddc07756224"
DELAYS = ("G-strict-delay-60", "G-strict-delay-1800")
EMA = ("ema-hma-original", "ema-hma-matched", "ema-hma-gate")
MATCHED_HMA = ("A-B-availability", "D-availability")
HMA_DIAGNOSTICS = ("A-B", "D", *MATCHED_HMA, "G-strict", *DELAYS)
SKIP_REASONS = (
    "incomplete_primary", "primary_warmup", "publication_delay", "trend_warmup",
    "missing_hour", "missing_hour_4", "missing_both",
)


class AvailabilityDiagnostic:
    """Observe a research HMA target, optionally imposing G-strict's availability mask."""

    position_aware = True

    def __init__(self, inner, primary_ends, trend_ends, *, availability_only=False):
        self.inner = inner
        self.name = inner.name
        self.warmup = inner.warmup
        self.primary_ends = primary_ends
        self.trend_ends = trend_ends
        self.availability_only = availability_only
        self.reasons = Counter()
        self.skipped_timestamps = hashlib.sha256()

    @property
    def skipped(self):
        return sum(self.reasons.values())

    def target(self, candles, position):
        moment = candles[-1].end
        reason = self.skip_reason(moment)
        if reason is not None:
            self.reasons[reason] += 1
            self.skipped_timestamps.update(f"{moment.isoformat()}\n".encode())
            if self.availability_only:
                return position
        return self.inner.target(candles, position)

    def skip_reason(self, moment):
        if self.inner.trigger.get(moment) not in (*SIDES, NEUTRAL):
            return "primary_warmup" if moment in self.primary_ends else "incomplete_primary"
        missing = [trend for trend in self.inner.trends
                   if trend.at(moment) not in (*SIDES, NEUTRAL)]
        if not missing:
            return None
        if any(trend.delay for trend in missing) and combined_trend(
            replace(trend, delay=timedelta(0)).at(moment)
            for trend in self.inner.trends
        ) is not None:
            return "publication_delay"
        slots = {trend.timeframe: expected_completion(
            floor_time(moment - trend.delay, trend.timeframe), trend.timeframe)
            for trend in missing}
        absent = {tf for tf, stamp in slots.items() if stamp not in self.trend_ends[tf]}
        if not absent:
            return "trend_warmup"
        if len(absent) == 2:
            return "missing_both"
        return "missing_hour" if "HOUR" in absent else "missing_hour_4"


def diagnostic_strategy(spec):
    if spec.id == "ema-hma-matched":
        return build(spec, strict_primary=True)
    inner = build(spec)
    if spec.id not in HMA_DIAGNOSTICS:
        return inner
    return AvailabilityDiagnostic(
        inner, complete_ends(spec.dataset, spec.timeframe),
        {trend.timeframe: complete_ends(spec.dataset, trend.timeframe) for trend in inner.trends},
        availability_only=spec.id in MATCHED_HMA,
    )


def compare_frozen(path, rows, ids):
    """Compare every published field, with exact Decimal/string serialization."""
    with path.open(encoding="utf-8", newline="") as source:
        reference = list(csv.DictReader(source, strict=True))

    def key(row):
        return row["id"], row["window"], row.get("direction")

    expected = {key(row): row for row in reference if row["id"] in ids}
    actual = {key(row): {k: "" if v is None else str(v) for k, v in row.items()}
              for row in rows if row["id"] in ids}
    if not expected or expected.keys() != actual.keys():
        raise DataError(f"{path}: expected frozen comparisons are incomplete")
    for case, row in actual.items():
        if row != expected[case]:
            differing = sorted(k for k in row.keys() | expected[case].keys()
                               if row.get(k) != expected[case].get(k))
            raise DataError(f"{path}: frozen result changed for {case}: {', '.join(differing)}")
    return len(actual)


def diagnostic_specs():
    original = {spec.id: spec for spec in manifest()}
    consensus = original["G-strict"]
    specs = [original[sid] for sid in (*NINE, *DELAYS, EMA[0], EMA[2])]
    specs.extend(replace(original[sid], id=f"{sid}-availability", trends=consensus.trends)
                 for sid in ("A-B", "D"))
    specs.append(replace(original[EMA[0]], id=EMA[1]))
    return specs


def run_diagnostics(output, specs):
    holdout, development, sides, skip_rows = [], [], [], []
    for spec in specs:
        for stage in (("development", "holdout") if spec.id in EMA else ("holdout",)):
            instances = []

            def capture(current):
                strategy = diagnostic_strategy(current)
                instances.append(strategy)
                return strategy

            rows, by_side = run_spec((spec, stage, output), build_strategy=capture,
                                     detail_development=True)
            (holdout if stage == "holdout" else development).extend(rows)
            sides.extend(by_side)
            for row, instance in zip(rows, instances, strict=True):
                if not isinstance(instance, AvailabilityDiagnostic):
                    continue
                reasons = {k: instance.reasons[k] for k in SKIP_REASONS}
                skipped, candidates = row["skipped_decisions"], row["candidate_decisions"]
                skip_rows.append(dict(id=spec.id, window=row["window"],
                                      delay_seconds=spec.delay_seconds,
                                      candidate_decisions=candidates, skipped_decisions=skipped,
                                      skipped_pct=100 * skipped / candidates if candidates else 0,
                                      skipped_timestamps_sha256=instance.skipped_timestamps.hexdigest(),
                                      **reasons))
    return holdout, development, sides, skip_rows


def run_supplement(data, output):
    output.mkdir(parents=True, exist_ok=False)
    (output / "details").mkdir()
    specs = diagnostic_specs()
    audit = prepare(data, specs)
    frozen = ROOT / "results"
    reference = json.loads((frozen / "study.json").read_text())
    if any(audit[name]["metadata"]["candles_sha256"]
           != reference["coverage"][name]["metadata"]["candles_sha256"] for name in FRAMES):
        raise DataError("Supplement inputs must match the frozen data fingerprints")
    holdout, development, sides, skips = run_diagnostics(output, specs)
    replayed_holdout = set((*NINE, *DELAYS, EMA[0], EMA[2]))
    replayed_development = {EMA[0], EMA[2]}
    verified = {
        "holdout": compare_frozen(frozen / "holdout.csv", holdout, replayed_holdout),
        "holdout_sides": compare_frozen(
            frozen / "holdout-sides.csv", [r for r in sides if r["window"] == "holdout"],
            replayed_holdout),
        "development": compare_frozen(frozen / "development.csv", development,
                                      replayed_development),
        "development_sides": compare_frozen(
            frozen / "development-sides.csv", [r for r in sides if r["window"] != "holdout"],
            replayed_development),
    }
    skip_by_id = {row["id"]: row for row in skips}
    comparison_fields = ("candidate_decisions", "skipped_decisions", "skipped_timestamps_sha256")
    if any(skip_by_id[sid][key] != skip_by_id["G-strict"][key]
           for sid in MATCHED_HMA for key in comparison_fields):
        raise DataError("Matched HMA controls and G-strict used different eligibility masks")
    for name, rows in (("holdout.csv", holdout), ("development.csv", development),
                       ("sides.csv", sides), ("skips.csv", skips)):
        write_csv(output / name, rows)
    write_json(output / "supplement.json", {
        "reviewed_commit": REVIEWED,
        "scope": "post-hoc diagnostics on the frozen datasets and windows",
        "frozen_selection": json.loads((frozen / "freeze.json").read_text())["selection"],
        "exact_frozen_rows_verified": verified,
        "matched_hma_skip_timestamps_sha256": skip_by_id["G-strict"]["skipped_timestamps_sha256"],
        "frozen_result_sha256": {path.name: sha256_file(path)
                                 for path in sorted(frozen.iterdir()) if path.is_file()},
        "data_candle_sha256": {name: audit[name]["metadata"]["candles_sha256"] for name in audit},
        "research_source_sha256": {name: sha256_file(ROOT / name) for name in (
            "REVIEW.md", "acquire.py", "artifacts.py", "run.py", "regimes.py", "publish.py",
            "supplement.py")},
        "shared_backtester_source_sha256": {name: sha256_file(Path(name))
                                             for name in reference["source_sha256"]
                                             if name.startswith("src/")},
        "lock_sha256": sha256_file(Path("uv.lock")),
        "python": platform.python_version(),
        "cases": [dict(asdict(s), latest_primary_complete=s.strategy == "hma" or s.id in EMA[1:],
                       availability_only=s.id in MATCHED_HMA) for s in specs],
        "costs": {name: asdict(case) for name, case in COSTS.items()},
        "execution": asdict(POLICY),
        "output_sha256": {path.name: sha256_file(path) for path in sorted(output.glob("*.csv"))},
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--output", type=Path, default=DEFAULT_DATA / "review")
    args = parser.parse_args()
    run_supplement(args.data, args.output)


if __name__ == "__main__":
    main()
