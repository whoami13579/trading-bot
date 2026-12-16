"""Aggregate tables of the study, from loaded observations. Pure: no files, no network."""

from collections import Counter, defaultdict
from functools import lru_cache
import logging
import math
import random

from candle_latency import observations as obs, policies, replay
from candle_latency.candles import CLOSE_ASK, CLOSE_BID, START, span

# Minimum price increment (Capital.com ``minStepDistance``) per instrument.
TICKS = {"EURUSD": 1e-5, "GBPUSD": 1e-5, "AUDUSD": 1e-5, "EURJPY": 1e-3, "GOLD": 0.01,
         "US500": 0.1, "AAPL": 0.01}
DECISION_OFFSETS = (5, 10, 15, 20, 25, 30, 40, 50, 60)  # Where recorded; MINUTE stops at 30.
BASELINE = policies.FixedDelay(5)  # The production read starts about 4-5 s after the boundary.
TIMEFRAME_OFFSETS = (*DECISION_OFFSETS, 75, 90)  # Only HOUR and HOUR_4 were read after +60 s.
LATE_REVISION = 120  # A change of a candle already read this long after completion.
ADAPTIVE_TARGET = 0.01  # Development wrong-candle rate an adaptive delay must reach.


def r(value, digits=4):
    return "" if value is None or (isinstance(value, float) and math.isnan(value)) else (
        "inf" if value == math.inf else round(value, digits))


class Study:
    def __init__(self, data):
        self.data = data
        self.series = sorted(data.reads, key=lambda s: (s[0], span(s[1])))
        self.references = {s: obs.Reference(data, *s) for s in self.series}
        self.candles = {s: obs.candles_of(data, *s, self.references[s]) for s in self.series}
        self.by_boundary = {s: defaultdict(dict) for s in self.series}
        for s in self.series:
            for read in data.reads[s]:
                if not math.isnan(read.sent):
                    self.by_boundary[s][read.boundary].setdefault(read.offset, read)

    def closed(self, candle):
        """No such candle exists: the market was closed or had no valid data."""
        return candle.final is None and all(s.row is None for s in candle.sightings)

    # --- candles -----------------------------------------------------------

    def availability(self):
        misses = Counter((m["epic"], m["tf"], m["off"]) for m in self.data.misses)
        for s in self.series:
            groups = defaultdict(list)
            closed = sum(self.closed(c) for c in self.candles[s])
            for candle in self.candles[s]:
                if not self.closed(candle):
                    for sighting in candle.own:
                        groups[sighting.offset].append(sighting)
            errors = Counter(read.offset for read in self.data.reads[s] if read.error)
            first = [next((x.hi for x in c.own if x.row is not None), math.inf)
                     for c in self.candles[s] if c.own and not self.closed(c)]
            for offset, seen in sorted(groups.items()):
                absent = sum(x.row is None for x in seen)
                yield {"epic": s[0], "timeframe": s[1], "offset": offset, "reads": len(seen),
                       "request_errors": errors[offset], "missed_by_harness": misses[(*s, offset)],
                       "boundaries_without_candle": closed,
                       "median_request_age": r(obs.quantile([x.lo for x in seen], .5), 2),
                       "median_response_age": r(obs.quantile([x.hi for x in seen], .5), 2),
                       "completed_candle_absent": absent,
                       "completed_candle_absent_rate": r(absent / len(seen)),
                       "forming_candle_absent_rate": r(sum(not x.forming for x in seen) / len(seen)),
                       "first_available_by_max_s": r(max(first, default=math.nan), 2)}

    def revisions(self, groups=None):
        """Wrong reads by cause and intended offset, per series (or per ``groups`` key)."""
        table = defaultdict(list)
        for s in self.series:
            for candle in self.candles[s]:
                if candle.final is None:
                    continue
                for sighting in candle.own:
                    keys = [s] if groups is None else groups(s, candle)
                    for key in keys:
                        table[key, sighting.offset].append((candle, sighting))
        for (key, offset), seen in sorted(table.items(), key=lambda x: (str(x[0][0]), x[0][1])):
            states = Counter(obs.state(c, x) for c, x in seen)
            close = [(c, x) for c, x in seen if x.row is not None and x.row[CLOSE_ASK] != c.final[CLOSE_ASK]]
            moves = [abs(x.row[CLOSE_ASK] - c.final[CLOSE_ASK]) for c, x in close]
            ticks = [m / TICKS[c.epic] for m, (c, _) in zip(moves, close)]
            spreads = [m / max(TICKS[c.epic], c.final[CLOSE_ASK] - c.final[CLOSE_BID])
                       for m, (c, _) in zip(moves, close)]
            wrong = len(seen) - states[obs.FINAL]
            low, high = obs.wilson(wrong, len(seen))
            yield {"group": "/".join(key) if isinstance(key, tuple) else key, "offset": offset,
                   "candles": len(seen), "stale": states[obs.STALE], "shifted": states[obs.SHIFTED],
                   "absent": states[obs.ABSENT], "wrong_rate": r(wrong / len(seen)),
                   "wrong_ci95_low": r(low), "wrong_ci95_high": r(high),
                   "close_ask_wrong_rate": r((len(close) + states[obs.ABSENT]) / len(seen)),
                   "close_change_median_ticks": r(obs.quantile(ticks, .5), 1) if ticks else "",
                   "close_change_p95_ticks": r(obs.quantile(ticks, .95), 1) if ticks else "",
                   "close_change_max_ticks": r(max(ticks), 1) if ticks else "",
                   "close_change_median_spreads": r(obs.quantile(spreads, .5), 2) if ticks else ""}

    def candle_summary(self):
        """Per series: distinct candles that were ever read differently, and late revisions.

        A late revision is a change between two correctly joined readings that were both made
        at least ``LATE_REVISION`` s after completion. Earlier changes are stabilization.
        """
        for s in self.series:
            known = [c for c in self.candles[s] if c.final is not None and c.own]
            if not known:
                continue
            seen = {c.start: {obs.state(c, x) for x in c.own} for c in known}
            reference = self.references[s]
            late = {start for start, age, *_ in reference.revisions if age >= LATE_REVISION}
            # None: read only after the next boundary, as after an outage.
            changes = [found.changes for c in known if (found := obs.stabilization(c))] or [0]
            ages = [c.reference_age for c in known]
            yield {"epic": s[0], "timeframe": s[1], "candles": len(known),
                   "ever_wrong": sum(v != {obs.FINAL} for v in seen.values()),
                   "ever_stale": sum(obs.STALE in v for v in seen.values()),
                   "ever_shifted": sum(obs.SHIFTED in v for v in seen.values()),
                   "ever_absent": sum(obs.ABSENT in v for v in seen.values()),
                   "reverted": sum(obs.reverted(c) for c in known),
                   "mean_changes_per_candle": r(sum(changes) / len(changes), 3),
                   "max_changes_per_candle": max(changes),
                   "settled_candles_reread": sum(n > 1 for n in reference.readings.values()),
                   f"revised_after_{LATE_REVISION}s": len(late),
                   "median_reference_age_s": r(obs.quantile(ages, .5), 0),
                   "min_reference_age_s": r(min(ages), 0)}

    def stabilization(self, groups=None):
        causes = {"any": (obs.STALE, obs.SHIFTED, obs.ABSENT), "stale": (obs.STALE,),
                  "shifted": (obs.SHIFTED,)}
        table = defaultdict(list)
        for s in self.series:
            for candle in self.candles[s]:
                for cause, kinds in causes.items():
                    found = obs.stabilization(candle, causes=kinds)
                    if found is not None:
                        for key in [s] if groups is None else groups(s, candle):
                            table[key, cause].append(found)
        for (key, cause), found in sorted(table.items(), key=lambda x: (str(x[0][0]), x[0][1])):
            row = {"group": "/".join(key) if isinstance(key, tuple) else key, "cause": cause,
                   "candles": len(found), "settled_at_first_read": sum(x.lo == 0 for x in found),
                   "right_censored": sum(x.censored for x in found),
                   "min_s": f"<={r(min(x.hi for x in found), 1)}"}
            for name, q in (("median", .5), ("p90", .9), ("p95", .95), ("p99", .99), ("max", 1)):
                row[name + "_after_s"] = r(obs.quantile([x.lo for x in found], q), 1)
                row[name + "_by_s"] = r(obs.quantile([x.hi for x in found], q), 1)
            yield row

    # --- decisions ---------------------------------------------------------

    @lru_cache(None)
    def _history(self, series):
        return replay.History(self.references[series].rows.values())

    def _trusted(self, series, boundary):
        """The latest settled read of this series that finished before the boundary."""
        step = span(series[1])
        for previous in range(boundary - step, boundary - 4 * step, -step):
            reads = [x for x in self.by_boundary[series].get(previous, {}).values()
                     if x.error is None and x.done < boundary and obs.settled(x)]
            if reads:
                return policies.trusted_rows(max(reads, key=lambda x: x.sent), series[1], boundary)
        return {}

    def decisions(self, strategy, epic, candidates):
        """One record per boundary, and how often a policy's recorded reads were incomplete.

        Each record holds the policies whose reads were all recorded. ``common`` marks the
        boundaries where that is true of every candidate: the paired comparison.
        """
        inputs = [(epic, t) for t in strategy.inputs]
        kind = policies.OPENING if strategy.rule in ("sma", "moving-average") else policies.COMPLETED
        records, dropped = [], Counter()
        for boundary in sorted(self.by_boundary[inputs[0]]):
            due = [s for s in inputs if boundary % span(s[1]) == 0]
            finals = [boundary - (span(s[1]) if kind == policies.COMPLETED else 0)
                      in self.references[s].rows for s in due]
            if not all(finals):
                continue  # Market closed (no such candle) or no settled reference yet.
            needs = {s: self._need(s, boundary, kind, replay.needed(strategy, s[1])) for s in due}
            outcomes = {p.name: {s: policies.apply(p, self.by_boundary[s].get(boundary, {}), epic,
                                                   needs[s]) for s in due} for p in candidates}
            missing = [name for name, per in outcomes.items() if None in per.values()]
            dropped.update(missing)
            for name in missing:
                del outcomes[name]
            if not outcomes:
                continue
            settled = [replay.reference(self._history(s), boundary, replay.needed(strategy, s[1]),
                                        include_forming=kind == policies.OPENING) for s in inputs]
            record = {"boundary": boundary, "epic": epic, "common": not missing,
                      "inputs_due": len(due),
                      "reference": replay.signal(strategy, settled, boundary), "policies": {}}
            for name, per in outcomes.items():
                skipped = any(o.read is None for o in per.values())
                wrong = value = cause = None
                if not skipped:
                    apis = [self._served(strategy, s, per[s].read) if s in per else settled[i]
                            for i, s in enumerate(inputs)]
                    value = replay.signal(strategy, apis, boundary)
                    wrong = any(self._wrong(s, per[s].read, needs[s]) for s in due)
                    if record["reference"] is not None and (
                            replay.comparable(strategy, value)
                            != replay.comparable(strategy, record["reference"])):
                        cause = self._cause(per, needs)
                record["policies"][name] = {
                    "value": value, "wrong": wrong, "skipped": skipped or value is None, "cause": cause,
                    "requests": sum(o.requests for o in per.values()) + len(inputs) - len(due),
                    "latency": max(o.waited for o in per.values())}
            records.append(record)
        return records, dropped

    def _served(self, strategy, series, read):
        return self._window(series, read, replay.needed(strategy, series[1]))

    def _window(self, series, read, count):
        return replay.served(read, self._history(series), count, self.references[series].association(read))

    def _need(self, series, boundary, kind, count):
        """Windows are cached: many policies judge the same few reads."""
        seen = {}

        def window(read, n):
            if (read.offset, n) not in seen:
                seen[read.offset, n] = self._window(series, read, n).rows
            return seen[read.offset, n]
        return policies.Need(series[1], kind, self._trusted(series, boundary),
                             lambda read: window(read, count),
                             lambda read: window(read, max(count, policies.WIDE)))

    def _cause(self, per, needs):
        """Why accepted reads gave another signal: joined to the wrong ask prices, an older
        newest candle (opening prices), or final ticks missing."""
        reads = {s: o.read for s, o in per.items()}
        if any(self.references[s].association(r) in (obs.OLDER, obs.NEWER) for s, r in reads.items()):
            return "misaligned"
        if any(needs[s].kind == policies.OPENING and not needs[s].superseded(r) for s, r in reads.items()):
            return "next_candle_not_listed"
        return "missing_ticks"

    def _wrong(self, series, read, need):
        start = read.boundary - (span(series[1]) if need.kind == policies.COMPLETED else 0)
        final = self.references[series].rows[start]
        return need.value(read) != (final[1:9] if need.kind == policies.COMPLETED else final[1:3])

    def timeframe_policies(self, candidates, splits, count=48):
        """Every policy judged per timeframe on the completed candle alone, without a signal.

        Covers the boundaries at which a strategy could not be replayed, HOUR and HOUR_4
        above all. The bid/ask check sees ``count`` candles, the shortest request of the
        strategies that use completed candles. ``splits``: {name: boundary -> bool}.
        """
        table = defaultdict(list)
        for s in self.series:
            recorded = {x.offset for x in self.data.reads[s]}
            compared = candidates(tuple(o for o in TIMEFRAME_OFFSETS if o in recorded))
            for boundary, reads in self.by_boundary[s].items():
                if boundary - span(s[1]) not in self.references[s].rows:
                    continue
                need = self._need(s, boundary, policies.COMPLETED, count)
                for method, policy in compared:
                    outcome = policies.apply(policy, reads, s[0], need)
                    if outcome is not None:
                        wrong = outcome.read is not None and self._wrong(s, outcome.read, need)
                        for name, inside in splits.items():
                            if inside(boundary):
                                table[s[1], name, method, policy.name].append((outcome, wrong))
        for (timeframe, name, method, policy), found in table.items():
            wrong = sum(w for _, w in found)
            accepted = sum(o.read is not None for o, _ in found)
            low, high = obs.wilson(wrong, accepted)
            waits = [o.waited for o, _ in found]
            yield {"timeframe": timeframe, "split": name, "method": method, "policy": policy,
                   "decisions": len(found), "accepted": accepted, "wrong_accepted": wrong,
                   "wrong_rate": r(wrong / accepted) if accepted else "", "wrong_ci95_low": r(low),
                   "wrong_ci95_high": r(high), "skipped": len(found) - accepted,
                   "skipped_rate": r(1 - accepted / len(found)),
                   "requests_per_decision": r(sum(o.requests for o, _ in found) / len(found), 2),
                   "latency_mean_s": r(sum(waits) / len(waits), 1),
                   "latency_p95_s": r(obs.quantile(waits, .95), 1), "latency_max_s": r(max(waits), 1)}

    def consistency(self):
        """Reference candles against the aggregate of the MINUTE_5 reference candles."""
        for epic, timeframe in self.series:
            fine = self.references.get((epic, "MINUTE_5"))
            if fine is None or span(timeframe) <= 300:
                continue
            same = differs = 0
            for start, row in self.references[epic, timeframe].rows.items():
                parts = [fine.rows.get(t) for t in range(start, start + span(timeframe), 300)]
                if None not in parts:
                    whole = (*parts[0][1:3], max(p[3] for p in parts), max(p[4] for p in parts),
                             min(p[5] for p in parts), min(p[6] for p in parts), *parts[-1][7:9])
                    same += tuple(row[1:9]) == whole
                    differs += tuple(row[1:9]) != whole
            yield {"epic": epic, "timeframe": timeframe, "candles_compared": same + differs,
                   "equal": same, "different": differs}

    def associations(self):
        """How responses joined the ask prices, and whether they listed the next candle."""
        table = defaultdict(Counter)
        for s in self.series:
            for read in self.data.reads[s]:
                if read.error is None and read.rows:
                    listed = any(row[START] >= read.boundary for row in read.rows)
                    table[s[1], self.references[s].association(read)][listed] += 1
        for (timeframe, how), n in sorted(table.items(), key=lambda x: (span(x[0][0]), x[0][1])):
            yield {"timeframe": timeframe, "ask_prices": how, "responses": sum(n.values()),
                   "next_candle_listed": n[True], "next_candle_not_listed": n[False]}

    def offsets_for(self, strategy):
        """Decision offsets planned for every input series of a strategy."""
        planned = [{read.offset for s in self.series if s[1] == t for read in self.data.reads[s]}
                   for t in strategy.inputs]
        return tuple(o for o in DECISION_OFFSETS if all(o in p for p in planned))

    def integrity(self, windows=(21, 48, 201)):
        """What each response-only check sees, by what the response really was.

        ``sides_flagged_recorded``: at least two crossed candles in the response as recorded.
        ``sides_flagged_N``: the same among the newest N, a reconstruction with older candles
        from the reference history, joined as the response joined them.
        """
        table = defaultdict(list)
        for s in self.series:
            reference, step = self.references[s], span(s[1])
            for read in self.data.reads[s]:
                final = reference.rows.get(read.boundary - step)
                if read.error or not read.rows or final is None or read.sent >= read.boundary + step:
                    continue
                how = reference.association(read)
                own = next((x for x in read.rows if x[START] == read.boundary - step), None)
                what = ("shifted" if how in (obs.OLDER, obs.NEWER) else
                        "mixed" if how == obs.MIXED else "absent" if own is None else
                        "final" if own[1:9] == final[1:9] else "stale")
                need = policies.Need(s[1])
                row = {"forming": need.superseded(read), "recorded": not need.plausible(read)}
                for n in windows:
                    rows = replay.served(read, self._history(s), n, how).rows[-n:]
                    row[n] = sum(map(policies.crossed, rows)) >= policies.CROSSED_LIMIT
                table[s[1], what, len(read.rows)].append(row)
        for (timeframe, what, size), rows in sorted(
                table.items(), key=lambda x: (span(x[0][0]), x[0][1:])):
            yield {"timeframe": timeframe, "response": what, "recorded_candles": size, "reads": len(rows),
                   "next_candle_listed": sum(x["forming"] for x in rows),
                   "sides_flagged_recorded": sum(x["recorded"] for x in rows),
                   **{f"sides_flagged_{n}": sum(x[n] for x in rows) for n in windows}}

    def epics_for(self, strategy):
        return [e for e in sorted({s[0] for s in self.series})
                if all((e, t) in self.by_boundary for t in strategy.inputs)]


def cluster_interval(records, hit, *, draws=2000, seed=17):
    """95% bootstrap interval of a rate, resampling whole boundaries: instruments read
    at the same moment are not independent observations."""
    clusters = defaultdict(lambda: [0, 0])
    for x in records:
        clusters[x["boundary"]][0] += bool(hit(x))
        clusters[x["boundary"]][1] += 1
    values = list(clusters.values())
    if len(values) < 2:
        return math.nan, math.nan
    rng = random.Random(seed)
    rates = []
    for _ in range(draws):
        sample = rng.choices(values, k=len(values))
        rates.append(sum(a for a, _ in sample) / sum(b for _, b in sample))
    rates.sort()
    return rates[int(.025 * draws)], rates[int(.975 * draws) - 1]


def evaluate(strategy, records, name):
    """Sequential replay of one policy over the ``records`` (one strategy, any instruments)
    whose reads for it were recorded. Other boundaries are left out of both position paths."""
    records = [x for x in records if name in x["policies"]]
    if not records:
        return None
    total = Counter()
    latencies, skipped, wrong, accepted, requests, signal_differs, usable = [], 0, 0, 0, 0, 0, 0
    for epic in sorted({x["epic"] for x in records}):
        rows = [x for x in records if x["epic"] == epic]
        candidate, settled = replay.Position(strategy), replay.Position(strategy)
        paths = [], []
        for x in rows:
            own = x["policies"][name]
            paths[0].append(candidate.step(own["value"]))
            paths[1].append(settled.step(x["reference"]))
            latencies.append(own["latency"])
            requests += own["requests"]
            skipped += own["skipped"]
            if not own["skipped"]:
                accepted += 1
                wrong += own["wrong"]
            if x["reference"] is not None:
                usable += 1
                signal_differs += (not own["skipped"] and replay.comparable(strategy, own["value"])
                                   != replay.comparable(strategy, x["reference"]))
        total.update(replay.compare_paths([x["boundary"] for x in rows], *paths))
    n = len(records)
    low, high = cluster_interval(
        [x for x in records if x["reference"] is not None],
        lambda x: not x["policies"][name]["skipped"] and replay.comparable(
            strategy, x["policies"][name]["value"]) != replay.comparable(strategy, x["reference"]))
    return {"decisions": n, "boundaries_distinct": len({x["boundary"] for x in records}),
            "candle_wrong_rate": r(wrong / accepted) if accepted else "",
            "signal_disagreements": signal_differs,
            "signal_disagreement_rate": r(signal_differs / usable) if usable else "",
            "signal_ci95_low": r(low), "signal_ci95_high": r(high),
            "skipped": skipped, "skipped_rate": r(skipped / n),
            "target_disagreement_rate": r(total["position_differs"] / n),
            **{f"differs_{cause}": sum(x["policies"][name]["cause"] == cause for x in records)
               for cause in ("misaligned", "missing_ticks", "next_candle_not_listed")},
            **{k: total[k] for k in ("entries", "entries_missed", "entries_delayed",
                                     "entries_unintended", "exits", "exits_delayed",
                                     "exits_unintended", "reversals", "reversals_differ")},
            "requests_per_decision": r(requests / n, 2),
            "latency_mean_s": r(sum(latencies) / n, 1),
            "latency_p95_s": r(obs.quantile(latencies, .95), 1),
            "latency_max_s": r(max(latencies), 1)}


def choose_adaptive(study, cut, *, per_instrument):
    """Smallest delay whose development wrong-candle rate meets the target, per series or
    timeframe; only candles that completed before ``cut`` are used."""
    counts = defaultdict(Counter)
    for s in study.series:
        key = s if per_instrument else s[1]
        for candle in study.candles[s]:
            if candle.final is not None and candle.boundary < cut:
                for sighting in candle.own:
                    if sighting.offset in DECISION_OFFSETS:
                        counts[key][sighting.offset] += 1
                        counts[key][sighting.offset, "wrong"] += obs.state(candle, sighting) != obs.FINAL
    table = []
    for key, count in counts.items():
        good = [o for o in DECISION_OFFSETS if count[o] and count[o, "wrong"] / count[o] <= ADAPTIVE_TARGET]
        table.append((key, good[0] if good else max(o for o in DECISION_OFFSETS if count[o])))
    return policies.AdaptiveDelay(tuple(table), 30,
                                  "adaptive_instrument" if per_instrument else "adaptive_timeframe")


def quote_moves(data):
    """Mid-price move between the +5 s quote and later quotes of the same boundary."""
    table = defaultdict(dict)
    for q in data.quotes:
        for epic, status, bid, offer, updated in q.get("q", ()):
            if status == "TRADEABLE" and bid and offer:
                table[epic, q["b"]][q["off"]] = (bid, offer)
    moves = defaultdict(list)
    for (epic, _), seen in table.items():
        if 5 in seen:
            start = sum(seen[5]) / 2
            for offset, (bid, offer) in seen.items():
                if offset > 5:
                    moves[epic, offset].append((abs((bid + offer) / 2 - start), offer - bid))
    for (epic, offset), seen in sorted(moves.items()):
        ticks = [m / TICKS[epic] for m, _ in seen]
        spreads = [m / s for m, s in seen if s > 0]
        yield {"epic": epic, "from_offset": 5, "to_offset": offset, "boundaries": len(seen),
               "abs_mid_move_median_ticks": r(obs.quantile(ticks, .5), 1),
               "abs_mid_move_mean_ticks": r(sum(ticks) / len(ticks), 2),
               "abs_mid_move_p95_ticks": r(obs.quantile(ticks, .95), 1),
               "abs_mid_move_mean_spreads": r(sum(spreads) / len(spreads), 3) if spreads else ""}


def quiet_selection_logs():
    logging.getLogger("trading_bot.utils.candles").setLevel(logging.CRITICAL)
