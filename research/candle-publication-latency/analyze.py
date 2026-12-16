"""Offline analysis of recorded runs: aggregate CSV/JSON tables in ``results/``.

  uv run --locked python research/candle-publication-latency/analyze.py --run RUN [--run RUN ...]

Reads ``.cache/candle-latency/<run>/observations.jsonl``; never contacts a broker. Runs
are pooled; they must not overlap in time.
"""

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from candle_latency import observations, policies, replay, study  # noqa: E402
from candle_latency.candles import VOLUME, epoch, iso, span  # noqa: E402

FRESH_FROM = "2026-12-16T02:32:30+00:00"  # Not analyzed before H6 and H7 were written (HYPOTHESES.md).


# Two constants, chosen after all results were seen: an illustration of the recommended design on
# the data that suggested it, not an independent test. HOUR and HOUR_4 decisions are replayed at
# +60 s, the latest offset recorded for every input; timeframe_policies.csv has +75 and +90 s.
BY_TIMEFRAME = policies.AdaptiveDelay((("HOUR", 60), ("HOUR_4", 60)), 30, "fixed_30s_hours_60s")


def candidates(offsets, adaptive=()):
    """The compared policies. ``offsets`` are the recorded decision offsets of a strategy's
    series; nothing is interpolated. Duplicates (no offset above 30 s) are dropped."""
    fixed = [policies.FixedDelay(o) for o in offsets]
    grid = tuple(o for o in offsets if o <= 30)
    sides, history, forming = policies.SIDES, policies.HISTORY, policies.FORMING
    complete, wide, kept = policies.COMPLETE, policies.COMPLETE_WIDE, policies.COMPLETE_HISTORY
    verified = [  # Method C: verification starts at the current read.
        policies.Verified(grid), policies.Verified(grid, matches=3), policies.Verified((5, 15, 25)),
        policies.Verified(grid, matches=1, check=sides), policies.Verified(grid, check=sides),
        policies.Verified(grid, matches=1, check=history), policies.Verified(grid, check=history),
        policies.Verified(grid, matches=1, check=forming),
        policies.Verified(grid, matches=1, check=complete), policies.Verified(grid, check=complete),
        policies.Verified(offsets), policies.Verified(offsets, matches=1, check=sides),
        policies.Verified(offsets, matches=1, check=forming),
        policies.Verified(offsets, matches=1, check=complete),
        policies.Verified(offsets, check=complete),
        policies.Verified(offsets, matches=1, check=wide), policies.Verified(offsets, matches=1, check=kept),
    ]
    hybrid = [  # Method D: an initial delay, then bounded verification.
        policies.Verified(grid[1:], matches=1, check=sides), policies.Verified(grid[1:], check=sides),
        policies.Verified(grid[2:]), policies.Verified(grid[2:], matches=1, check=sides),
        policies.Verified(grid[2:], check=sides), policies.Verified(grid[2:], matches=1, check=history),
        policies.Verified(grid[3:]), policies.Verified(grid[3:], matches=1, check=sides),
        policies.Verified(grid[3:], check=sides),
        *(policies.Verified(part[start:], matches=1, check=complete)
          for part in (grid, offsets) for start in (1, 2, 3, 5)),
        *(policies.Verified(offsets[start:], matches=1, check=check)
          for check in (wide, kept) for start in (2, 3, 4)),
    ]
    late = tuple(o for o in offsets if 30 <= o <= 60)  # One read unless the sides mismatch.
    hybrid.append(policies.Verified(late, matches=1, check=policies.SIDES_WIDE))
    found = [*(("baseline" if p.offset == 5 else "A_fixed", p) for p in fixed),
             ("A_fixed", BY_TIMEFRAME), *(("B_adaptive", p) for p in adaptive), *(("C_verification", p) for p in verified),
             *(("D_hybrid", p) for p in hybrid)]
    return list({p.name: (method, p) for method, p in reversed(found)}.values())[::-1]


def session(s, candle):
    """Measurable condition groups: UTC session and the candle's own tick activity."""
    hour = candle.boundary % 86400 / 3600
    name = ("21:30-00 rollover" if hour >= 21.5 or hour == 0 else "00-07 Asia" if hour <= 7
            else "07-13 Europe" if hour <= 13 else "13-21:30 US")
    return [f"session {name}"]


def activity_groups(result):
    """Terciles of the final tick count within each series."""
    cuts = {}
    for s in result.series:
        volumes = sorted(c.final[VOLUME] or 0 for c in result.candles[s] if c.final)
        if len(volumes) >= 9:
            cuts[s] = volumes[len(volumes) // 3], volumes[2 * len(volumes) // 3]

    def group(s, candle):
        if s not in cuts or candle.final is None:
            return []
        low, high = cuts[s]
        volume = candle.final[VOLUME] or 0
        return ["activity " + ("low" if volume <= low else "mid" if volume <= high else "high")]
    return group


def write(path, rows):
    rows = list(rows)
    if not rows:
        return
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with open(path, "w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", action="append", required=True)
    parser.add_argument("--out", type=Path, default=HERE / "results")
    parser.add_argument("--fresh-from", type=epoch, default=epoch(FRESH_FROM))
    args = parser.parse_args(argv)
    study.quiet_selection_logs()
    data = observations.load(args.run)
    result = study.Study(data)
    args.out.mkdir(parents=True, exist_ok=True)
    by_timeframe = lambda s, candle: [s[1]]  # noqa: E731
    activity = activity_groups(result)

    write(args.out / "availability_summary.csv", result.availability())
    write(args.out / "revision_summary.csv",
          [*result.revisions(by_timeframe), *result.revisions()])
    write(args.out / "candle_summary.csv", result.candle_summary())
    write(args.out / "stabilization_latency.csv",
          [*result.stabilization(by_timeframe), *result.stabilization()])
    write(args.out / "market_conditions.csv",
          [*result.revisions(session), *result.revisions(activity)])
    write(args.out / "integrity_checks.csv", result.integrity())
    write(args.out / "response_associations.csv", result.associations())
    write(args.out / "reference_consistency.csv", result.consistency())
    write(args.out / "quote_moves.csv", study.quote_moves(data))

    times = sorted({c.boundary for s in result.series for c in result.candles[s] if c.final})
    cut = times[len(times) // 2]  # Chronological: development before, evaluation after.
    adaptive = [study.choose_adaptive(result, cut, per_instrument=False),
                study.choose_adaptive(result, cut, per_instrument=True)]
    splits = {"all": lambda b: True, "development": lambda b: b < cut, "evaluation": lambda b: b >= cut,
              "fresh": lambda b: b >= args.fresh_from}
    write(args.out / "timeframe_policies.csv", result.timeframe_policies(
        lambda offsets: candidates(offsets, adaptive), splits))
    signals, mitigation = [], []
    for strategy in replay.STRATEGIES:
        records, dropped = [], Counter()
        compared = candidates(result.offsets_for(strategy), adaptive)
        for epic in result.epics_for(strategy):
            found, missing = result.decisions(strategy, epic, [p for _, p in compared])
            records += found
            dropped.update(missing)
            for method, policy in compared:
                measured = isinstance(policy, policies.FixedDelay) and study.evaluate(strategy, found, policy.name)
                if measured:
                    signals.append({"strategy": strategy.name, "online_default": strategy.default,
                                    "epic": epic, "read_offset_s": policy.offset,
                                    "not_evaluable": missing[policy.name], **measured})
        if not records:
            continue
        # "own": every boundary at which that policy's reads were recorded. "common": only
        # boundaries at which all policies can be evaluated, so that they are paired.
        for split, inside in {**splits, "two_inputs_due": None}.items():
            rows = [x for x in records if (inside(x["boundary"]) if inside else x["inputs_due"] > 1)]
            for sample, part in (("own", rows), ("common", [x for x in rows if x["common"]])):
                for method, policy in compared:
                    measured = study.evaluate(strategy, part, policy.name)
                    if measured:
                        mitigation.append({
                            "strategy": strategy.name, "online_default": strategy.default,
                            "method": method, "policy": policy.name, "split": split, "sample": sample,
                            "not_evaluable": sum(policy.name not in x["policies"] for x in rows), **measured})
        print(f"{strategy.name}: {len(records)} decisions, {sum(x['common'] for x in records)} common", flush=True)
    write(args.out / "signal_disagreements.csv", signals)
    write(args.out / "mitigation_comparison.csv", mitigation)

    reads = [x for table in (data.reads, data.context) for v in table.values() for x in v]
    clock = [(c["sent"] - c["server"], c["done"] - c["server"]) for c in data.clocks if c.get("server")]
    summary = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "runs": args.run,
        "first_boundary": iso(times[0]), "last_boundary": iso(times[-1]), "evaluation_from": iso(cut),
        "fresh_from": iso(args.fresh_from),
        "scheduled_candle_reads": sum(map(len, data.reads.values())),
        "context_reads": sum(map(len, data.context.values())), "quote_reads": len(data.quotes),
        "missed_points": len(data.misses), "failed_candle_reads": sum(x.error is not None for x in reads),
        "distinct_candles": sum(c.final is not None for s in result.series for c in result.candles[s]),
        "distinct_candles_by_series": {f"{e}/{t}": sum(c.final is not None for c in result.candles[e, t])
                                       for e, t in result.series},
        # The server stamps its time inside the exchange: local - server lies in this range.
        "local_minus_server_clock_s": [round(max(a for a, _ in clock), 3),
                                       round(min(b for _, b in clock), 3)] if clock else None,
        "adaptive": {p.name: {"/".join(k) if isinstance(k, tuple) else k: v for k, v in p.table}
                     for p in adaptive},
        "events": [{k: v for k, v in e.items() if k != "pid"} for e in data.events],
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
