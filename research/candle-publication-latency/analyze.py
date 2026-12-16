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


# The recommended design: two constants, chosen after all results were seen. On the data that
# suggested them they are an illustration, not an independent test. MINUTE_30 was not read at
# +75 s, so a decision that reads it together with HOUR_4 cannot be evaluated there; +60 s is the
# latest offset recorded for every input.
def by_timeframe(hours, check=""):
    return policies.AdaptiveDelay((("HOUR", hours), ("HOUR_4", hours)), 30,
                                  f"fixed_30s_hours_{hours}s" + (f"_{check}" if check else ""), check)


CANDIDATES = [by_timeframe(hours, check) for hours in (60, 75)
              for check in ("", policies.GUARD, policies.GUARD_WIDE)]
# Never evaluable at a boundary shared with MINUTE_30: excluded from the definition of "common",
# or the paired sample would lose every such boundary.
NOT_RECORDED = {policy.name for policy in CANDIDATES if "hours_75s" in policy.name}


def primary(offsets):
    """The primary comparison: each method with the policies already discussed in version 1,
    the recommended design and the guard. Retries run to the last recorded offset, at most +60 s."""
    grid = [o for o in offsets if 15 <= o <= 60]
    retry = "match1_" + "_".join(map(str, grid))
    return ("fixed_5s", "fixed_20s", "fixed_30s", *(p.name for p in CANDIDATES), "adaptive_timeframe",
            "adaptive_instrument", "match2_5_10_15_20_25_30", "match2_15_20_25_30",
            retry + "_complete", retry + "_complete_wide", retry + "_complete_history")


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
             *(("A_fixed_guard" if p.check else "A_fixed", p) for p in CANDIDATES),
             *(("B_adaptive", p) for p in adaptive), *(("C_verification", p) for p in verified),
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


def measure(strategy, records, key, proof=None):
    """``study.evaluate`` with the coverage it is based on. ``proof`` limits it to decisions
    resting on that kind of evidence."""
    usable = [x for x in records if key in x["policies"]
              and proof in (None, x["policies"][key]["evidence"])]
    row = study.evaluate(strategy, usable, key)
    if row is None:
        return None
    return {"eligible": len(records), "unevaluable": sum(key in x["unevaluable"] for x in records), **row}


LATE = [f"fixed_{o}s" for o in (30, 40, 50, 60)] + ["fixed_30s_hours_60s", "fixed_30s_hours_60s_guard"]


def multiple_rows(strategy, records, keys):
    """Two-input decisions by kind of boundary and evidence. ``paired_late`` pairs the delays
    from +30 s on, recorded at every shared boundary; earlier ones often were not."""
    for shared in (True, False):
        mine = [x for x in records if x["shared_boundary"] == shared]
        paired = [x for x in mine if all((name, study.SHARED) in x["policies"] for name in LATE)]
        for sample, part in (("own", mine), ("paired_late", paired)):
            for key in keys:
                if sample == "paired_late" and key[0] not in LATE:
                    continue
                for proof in (None, policies.OBSERVED, policies.RECONSTRUCTED):
                    label = {"strategy": strategy.name, "online_default": strategy.default,
                             "boundary": "shared" if shared else "short_input_only", "sample": sample,
                             "policy": key[0], "timing": key[1], "evidence": proof or "combined"}
                    row = measure(strategy, part, key, proof)
                    if row is None:
                        if proof is None:
                            yield {**label, "eligible": len(part), "unevaluable": len(part), "decisions": 0}
                        continue
                    used = [x["policies"][key] for x in part if key in x["policies"]
                            and proof in (None, x["policies"][key]["evidence"])]
                    arrival = lambda i: study.r(  # noqa: E731
                        sum(x["ready"][i] for x in used) / len(used), 1) if i < len(used[0]["ready"]) else ""
                    wrong = lambda i: sum(x["inputs"][i] for x in used if x["inputs"])  # noqa: E731
                    yield {**label, **row, "short_response_mean_s": arrival(0), "long_response_mean_s": arrival(1),
                           "short_input_discrepancies": wrong(0), "long_input_discrepancies": wrong(1)}


def budget_cases():
    """The candidate delays against the existing deadline, for every default strategy."""
    for strategy in replay.STRATEGIES:
        if strategy.default:
            sizes = [replay.needed(strategy, t) for t in strategy.inputs]
            yield strategy, "every boundary" if len(sizes) == 1 else "short input completes", 30, sizes
            if len(sizes) > 1:
                yield strategy, "both inputs complete", 75, sizes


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
    per_timeframe = lambda s, candle: [s[1]]  # noqa: E731
    activity = activity_groups(result)

    write(args.out / "availability_summary.csv", result.availability())
    write(args.out / "revision_summary.csv",
          [*result.revisions(per_timeframe), *result.revisions()])
    write(args.out / "candle_summary.csv", result.candle_summary())
    write(args.out / "stabilization_latency.csv",
          [*result.stabilization(per_timeframe), *result.stabilization()])
    write(args.out / "market_conditions.csv",
          [*result.revisions(session), *result.revisions(activity)])
    write(args.out / "late_anomalies.csv", result.late_anomalies())
    write(args.out / "integrity_checks.csv", result.integrity())
    write(args.out / "integrity_classification.csv", result.classification())
    write(args.out / "causal_reconstruction.csv", result.causal_windows())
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
    signals, mitigation, paired, evidence, multiple, coverage = [], [], [], [], [], {}
    for strategy in replay.STRATEGIES:
        records = []
        compared = candidates(result.offsets_for(strategy), adaptive)
        methods = {p.name: (method, p) for method, p in compared}
        chosen = primary(result.offsets_for(strategy))
        for epic in result.epics_for(strategy):
            found = result.decisions(strategy, epic, [p for _, p in compared])
            records += found
            for name, timing in found[0]["policies"] | found[0]["unevaluable"]:
                policy = methods[name][1]
                if isinstance(policy, policies.FixedDelay) and timing != study.INDEPENDENT:
                    row = measure(strategy, found, (name, timing))
                    if row:
                        signals.append({"strategy": strategy.name, "online_default": strategy.default,
                                        "epic": epic, "read_offset_s": policy.offset, **row})
        if not records:
            continue
        for x in records:
            x["common"] = not any(name not in NOT_RECORDED for name, _ in x["unevaluable"])
        keys = list(records[0]["policies"] | records[0]["unevaluable"])
        # "own": every boundary at which that policy can be evaluated. "common": only those at
        # which all policies can (except NOT_RECORDED), so that they are paired.
        for split, inside in {**splits, "shared_boundaries": None}.items():
            if split == "development":
                continue  # Only fits the adaptive delays.
            rows = [x for x in records if (inside(x["boundary"]) if inside else x["shared_boundary"])]
            for sample, part in (("own", rows), ("common", [x for x in rows if x["common"]])):
                for key in keys:
                    row = measure(strategy, part, key)
                    if row is None:
                        continue
                    label = {"strategy": strategy.name, "online_default": strategy.default,
                             "method": methods[key[0]][0], "policy": key[0], "timing": key[1],
                             "split": split, "sample": sample}
                    mitigation.append({**label, **row})
                    if (key[0] in chosen and split == "evaluation" and sample == "common"
                            and key[1] != study.INDEPENDENT):
                        paired.append(mitigation[-1])
                    if strategy.default and split in ("all", "evaluation"):
                        evidence += [{**label, "evidence": proof, **of_kind}
                                     for proof in (policies.OBSERVED, policies.RECONSTRUCTED)
                                     if (of_kind := measure(strategy, part, key, proof))]
        if len(strategy.inputs) > 1:
            multiple += multiple_rows(
                strategy, records, [k for k in keys if k[0] in chosen or k[0].startswith("fixed_")])
        coverage[strategy.name] = {
            "eligible": len(records), "common": sum(x["common"] for x in records),
            "common_evaluation": sum(x["common"] and x["boundary"] >= cut for x in records),
            "long_history": dict(Counter(x.get("long_history") for x in records if x.get("long_history")))}
        print(f"{strategy.name}: {coverage[strategy.name]}", flush=True)
    write(args.out / "signal_disagreements.csv", signals)
    write(args.out / "mitigation_comparison.csv", mitigation)
    write(args.out / "mitigation_by_evidence.csv", evidence)
    write(args.out / "multiple_hma_decisions.csv", multiple)
    write(args.out / "primary_comparison.csv", paired)
    write(args.out / "delay_budget.csv", result.delay_budget(budget_cases()))

    reads = [x for table in (data.reads, data.context) for v in table.values() for x in v]
    clock = [(c["sent"] - c["server"], c["done"] - c["server"]) for c in data.clocks if c.get("server")]
    summary = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "runs": args.run,
        "first_boundary": iso(times[0]), "last_boundary": iso(times[-1]), "evaluation_from": iso(cut),
        "fresh_from": iso(args.fresh_from),
        "scheduled_candle_reads": sum(map(len, data.reads.values())),
        "context_reads": sum(map(len, data.context.values())), "quote_reads": len(data.quotes),
        "reads_requested_after_the_next_boundary": sum(
            x.sent >= x.boundary + span(s[1]) for s, v in data.reads.items() for x in v),
        "missed_points": len(data.misses), "failed_candle_reads": sum(x.error is not None for x in reads),
        "distinct_candles": sum(c.final is not None for s in result.series for c in result.candles[s]),
        "distinct_candles_by_series": {f"{e}/{t}": sum(c.final is not None for c in result.candles[e, t])
                                       for e, t in result.series},
        # The server stamps its time inside the exchange: local - server lies in this range.
        "local_minus_server_clock_s": [round(max(a for a, _ in clock), 3),
                                       round(min(b for _, b in clock), 3)] if clock else None,
        "decision_coverage": coverage,
        "adaptive": {p.name: {"/".join(k) if isinstance(k, tuple) else k: v for k, v in p.table}
                     for p in adaptive},
        "events": [{k: v for k, v in e.items() if k != "pid"} for e in data.events],
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
