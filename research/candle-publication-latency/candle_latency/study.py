"""Aggregate tables of the study, from loaded observations. Pure: no files, no network."""

from bisect import bisect_left
from collections import Counter, defaultdict
from functools import lru_cache
import logging
import math

from candle_latency import observations as obs, policies, replay
from candle_latency.candles import CLOSE_ASK, CLOSE_BID, START, iso, span
from trading_bot.strategies.indicators import MULTIPLE_HISTORY

# Minimum price increment (Capital.com ``minStepDistance``) per instrument.
TICKS = {"EURUSD": 1e-5, "GBPUSD": 1e-5, "AUDUSD": 1e-5, "EURJPY": 1e-3, "GOLD": 0.01,
         "US500": 0.1, "AAPL": 0.01}
DECISION_OFFSETS = (5, 10, 15, 20, 25, 30, 40, 50, 60)  # Where recorded; MINUTE stops at 30.
TIMEFRAME_OFFSETS = (*DECISION_OFFSETS, 75, 90)  # Only HOUR and HOUR_4 were read after +60 s.
SINGLE, SHARED, INDEPENDENT = "single", "shared", "independent"  # How inputs share a delay.
MAX_SIGNAL_DELAY = 120  # Production default of --max-signal-delay, capped by the interval.
LATE_REVISION = 120  # A change of a candle already read this long after completion.
ADAPTIVE_TARGET = 0.01  # Development wrong-candle rate an adaptive delay must reach.


def r(value, digits=4):
    return "" if value is None or (isinstance(value, float) and math.isnan(value)) else (
        "inf" if value == math.inf else round(value, digits))


def interval(hits, n, boundaries):
    """95% Wilson interval of ``hits / n`` with the distinct boundaries as sample size.

    Instruments read at one moment can fail together, so a boundary counts once however
    many instruments or decisions share it. This is the cautious extreme, and unlike a
    bootstrap it does not collapse to zero width when nothing was observed. It does not
    cover dependence between boundaries, or days unlike the recorded one.
    """
    return obs.wilson(hits / n * boundaries, boundaries) if n else (math.nan, math.nan)


class InsufficientHistory(Exception):
    """Too few candles are known to judge a window: unevaluable, not a skipped decision."""


def opens(strategy):
    """sma and moving-average decide on opening prices, the others on completed closes."""
    return strategy.rule in ("sma", "moving-average")


class Study:
    def __init__(self, data):
        self.data = data
        self.series = sorted(data.reads, key=lambda s: (s[0], span(s[1])))
        self.references = {s: obs.Reference(data, *s) for s in self.series}
        self.candles = {s: obs.candles_of(data, *s, self.references[s]) for s in self.series}
        self.by_boundary = {s: defaultdict(dict) for s in self.series}
        for s in self.series:
            for read in data.reads[s]:
                # A read queued past the next boundary answers for that one, whatever its
                # intended offset: no decision could still use it (``on_time``).
                if not math.isnan(read.sent) and read.sent < read.boundary + span(s[1]):
                    self.by_boundary[s][read.boundary].setdefault(read.offset, read)
        self.round_trips = defaultdict(list)  # Recorded candles -> request durations.
        for reads in data.reads.values():
            for read in reads:
                if read.error is None:
                    self.round_trips[len(read.rows)].append(read.done - read.sent)
        self._wrong_responses = {}

    def closed(self, candle):
        """No such candle exists: the market was closed or had no valid data."""
        return candle.final is None and all(s.row is None for s in candle.sightings)

    @staticmethod
    def on_time(candle):
        """The reads of the candle's own boundary that were requested before the next one."""
        return [x for x in candle.own if x.lo < span(candle.timeframe)]

    # --- candles -----------------------------------------------------------

    def availability(self):
        misses = Counter((m["epic"], m["tf"], m["off"]) for m in self.data.misses)
        for s in self.series:
            groups = defaultdict(list)
            closed = sum(self.closed(c) for c in self.candles[s])
            for candle in self.candles[s]:
                if not self.closed(candle):
                    for sighting in self.on_time(candle):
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
                for sighting in self.on_time(candle):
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
            boundaries = len({c.boundary for c, _ in seen})
            cautious = interval(wrong, len(seen), boundaries)
            yield {"group": "/".join(key) if isinstance(key, tuple) else key, "offset": offset,
                   "candles": len(seen), "stale": states[obs.STALE], "shifted": states[obs.SHIFTED],
                   "absent": states[obs.ABSENT], "wrong_rate": r(wrong / len(seen)),
                   "wrong_ci95_low": r(low), "wrong_ci95_high": r(high),
                   "boundaries_distinct": boundaries,
                   "boundaries_with_any_wrong": len({c.boundary for c, x in seen if obs.state(c, x) != obs.FINAL}),
                   "wrong_ci95_low_by_boundary": r(cautious[0]), "wrong_ci95_high_by_boundary": r(cautious[1]),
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
                   # Misaligned settled reads are no revision of the candle; they never enter
                   # the reference, and are counted here instead.
                   "settled_reads_misaligned": reference.dropped,
                   "reference_from_own_boundary": sum(
                       x.lo == c.reference_age for c in known for x in c.own),
                   "reference_candles_ask_below_bid": sum(map(policies.crossed, reference.rows.values())),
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

    def eligible(self, strategy, epic):
        """Boundaries of the run at which the market produced every candle a decision needs.

        Known only afterwards, from the reference: this is the scope of the evaluation,
        not something a policy could use. It does not depend on which reads were recorded.
        """
        series = [(epic, t) for t in strategy.inputs]
        recorded_at, step = self.by_boundary[series[0]], span(strategy.inputs[0])
        ahead = 0 if opens(strategy) else 1
        return [b for b in range(min(recorded_at), max(recorded_at) + 1, step)
                if all(b - ahead * span(s[1]) in self.references[s].rows
                       for s in series if b % span(s[1]) == 0)]

    def decisions(self, strategy, epic, candidates):
        """One record per eligible boundary: what every policy would have decided there.

        ``policies`` maps (policy, timing) to a judged decision and ``unevaluable`` to the
        reason why there is none. ``index`` counts eligible boundaries, so a jump shows
        that a replay left some out.
        """
        inputs = [(epic, t) for t in strategy.inputs]
        counts = [replay.needed(strategy, t) for t in strategy.inputs]
        kind = policies.OPENING if opens(strategy) else policies.COMPLETED
        timings = (SINGLE,) if len(inputs) == 1 else (SHARED, INDEPENDENT)
        earlier = {s: replay.Earlier(self.data.reads[s] + self.data.context[s], s[1]) for s in inputs[1:]}
        records = []
        for index, boundary in enumerate(self.eligible(strategy, epic)):
            due = [i for i, s in enumerate(inputs) if boundary % span(s[1]) == 0]
            apis = [replay.reference(self._history(s), boundary, n, include_forming=opens(strategy))
                    for s, n in zip(inputs, counts)]
            prices = replay.selected(strategy, apis, boundary)
            record = {"boundary": boundary, "epic": epic, "index": index, "policies": {}, "unevaluable": {},
                      "shared_boundary": len(due) == len(inputs) > 1,
                      "reference": None if prices is None else replay.decided(strategy, prices)}
            records.append(record)
            if prices is None:
                record["unevaluable"] = {(p.name, t): "no_settled_signal" for p in candidates for t in timings}
                continue
            settled = replay.consumed(strategy, apis, boundary, prices)
            record["long_history"] = None if len(inputs) == len(due) else self._long_history(
                earlier[inputs[1]], boundary, inputs[1], settled[1])
            needs = [self._need(inputs[i], boundary, kind, counts[i]) for i in due]
            reads = [self.by_boundary[inputs[i]].get(boundary, {}) for i in due]
            judged = {}
            for policy in candidates:
                for timing in timings:
                    try:
                        outcomes = (
                            [policies.apply(policy, recorded, epic, need) for recorded, need in zip(reads, needs)]
                            if timing == INDEPENDENT else [policies.apply_shared(policy, epic, reads, needs)])
                        if None in outcomes:
                            record["unevaluable"][policy.name, timing] = "read_not_recorded"
                            continue
                        last = [read for o in outcomes for read in o.rounds[-1]]
                        key = tuple(read.offset for read in last)
                        if key not in judged:
                            judged[key] = self._judge(strategy, record["reference"], settled, apis, inputs, due,
                                                      needs, last, boundary)
                    except InsufficientHistory:
                        record["unevaluable"][policy.name, timing] = "insufficient_history"
                        continue
                    record["policies"][policy.name, timing] = self._decision(
                        policy, outcomes, judged[key], [counts[i] for i in due],
                        [n for i, n in enumerate(counts) if i not in due])
        return records

    @staticmethod
    def _long_history(earlier, boundary, series, settled):
        """Could the assumed long history have been known before the boundary? Compares it
        with the responses received until then. It says nothing about the response that a
        request at this boundary would have got: none was made."""
        step = span(series[1])
        found = earlier.advance(boundary).history(boundary // step * step - step, len(settled))
        if found is None:
            return "not_known_before"
        known = tuple((row[START], row[CLOSE_ASK]) for row in found.rows)
        return "known_before" if known == settled else "differs_from_before"

    def _decision(self, policy, outcomes, judged, counts, standing):
        """One policy at one boundary. ``counts``: request sizes of the inputs read here;
        ``standing``: those of inputs whose newest candle completed earlier."""
        accepted = all(o.accepted for o in outcomes) and judged["value"] is not None
        sizes = [counts] if len(outcomes) == 1 else [[n] for n in counts]
        seen = {policies.evidence(policy, o, n) for o, n in zip(outcomes, sizes)}
        ready = [read.done - read.boundary for o in outcomes for read in o.rounds[-1]]
        # Production asks for one history after the other: the slowest chain, not the maximum.
        elapsed = 0
        for outcome, sized in sorted(zip(outcomes, sizes), key=lambda x: x[0].scheduled):
            elapsed = max(elapsed, outcome.scheduled) + sum(map(self._full_round_trip, outcome.rounds[-1], sized))
        elapsed += sum(map(self.round_trip, standing))
        return {**(judged if accepted else {**dict.fromkeys(judged), "latest_right": judged["latest_right"]}),
                "skipped": not accepted,
                "evidence": policies.RECONSTRUCTED if standing or policies.RECONSTRUCTED in seen
                else policies.OBSERVED,
                "requests": sum(o.requests for o in outcomes) + len(standing),
                "scheduled": max(o.scheduled for o in outcomes), "ready": ready,
                "measured": max(ready), "sequential": elapsed}

    def _judge(self, strategy, reference, settled, apis, inputs, due, needs, reads, boundary):
        """What accepting ``reads`` (one per due input) would have meant. Only the windows
        come from the reads; every comparison uses the later reference."""
        latest = [self._latest_wrong(inputs[i], read, need) for i, read, need in zip(due, reads, needs)]
        result = {"value": None, "latest": any(latest), "latest_right": not any(latest), "response": None,
                  "input": None, "inputs": None, "signal": None, "cause": None}
        if any(read.error for read in reads):
            return result
        apis = list(apis)
        for i, read, need in zip(due, reads, needs):
            apis[i] = replay.Served(list(need.window(read)))
        prices = replay.selected(strategy, apis, boundary)
        if prices is None:
            return result
        differ = replay.inputs_differ(replay.consumed(strategy, apis, boundary, prices), settled)
        value = replay.decided(strategy, prices)
        changed = replay.comparable(strategy, value) != replay.comparable(strategy, reference)
        return {**result, "value": value, "input": any(differ), "inputs": differ, "signal": changed,
                "response": any(self._response_wrong(inputs[i], read) for i, read in zip(due, reads)),
                "cause": self._cause([inputs[i] for i in due], reads, needs) if any(differ) else None}

    @lru_cache(None)
    def round_trip(self, count, q=.5):
        """Recorded duration of a request for at least ``count`` candles."""
        sizes = [n for n in self.round_trips if n >= count]
        return obs.quantile(self.round_trips[min(sizes) if sizes else max(self.round_trips)], q)

    def _full_round_trip(self, read, count):
        """This request's duration, plus what ``count`` candles take longer in the median."""
        extra = 0 if read.error else self.round_trip(count) - self.round_trip(min(count, len(read.rows)))
        return read.done - read.sent + max(0, extra)

    def _window(self, series, read, count):
        """The newest ``count`` candles: as recorded, or else reconstructed from later knowledge."""
        found = replay.recorded(read, count)
        if found is None:
            found = replay.served(read, self._history(series), count, self.references[series].association(read))
        if len(found.rows) < count:
            raise InsufficientHistory
        return found.rows[-count:]

    def _need(self, series, boundary, kind, count):
        """Windows are cached: many policies judge the same few reads."""
        seen = {}

        def window(read, n):
            if (read.offset, n) not in seen:
                seen[read.offset, n] = self._window(series, read, n)
            return seen[read.offset, n]
        return policies.Need(series[1], kind, self._trusted(series, boundary),
                             lambda read: window(read, count),
                             lambda read: window(read, max(count, policies.WIDE)))

    def _cause(self, series, reads, needs):
        """Why accepted inputs differ: joined to the wrong ask prices, an older newest
        candle (opening prices), or final ticks missing."""
        if any(self.references[s].association(read) in (obs.OLDER, obs.NEWER) for s, read in zip(series, reads)):
            return "misaligned"
        if any(need.kind == policies.OPENING and not need.superseded(read) for need, read in zip(needs, reads)):
            return "next_candle_not_listed"
        return "missing_ticks"

    def _latest_wrong(self, series, read, need):
        """Does the newest required candle differ in any of its eight prices (completed) or
        in its bid or ask open (opening), or is it missing?"""
        start = read.boundary - (span(series[1]) if need.kind == policies.COMPLETED else 0)
        final = self.references[series].rows[start]
        return need.value(read) != (final[1:9] if need.kind == policies.COMPLETED else final[1:3])

    def _response_wrong(self, series, read):
        """Is anything wrong anywhere in the response as recorded: a completed candle that is
        missing, unknown or has other prices, or another open of the candle just started?"""
        key = series, read.boundary, read.offset
        if key not in self._wrong_responses:
            reference, step = self.references[series], span(series[1])
            listed = {row[START]: row for row in read.rows}
            oldest = min(listed, default=read.boundary - step)
            wrong = any(
                start not in listed or listed[start][1:9] != reference.rows[start][1:9]
                for start in reference.starts[bisect_left(reference.starts, oldest):
                                              bisect_left(reference.starts, read.boundary)])
            wrong = wrong or any(start < read.boundary and start not in reference.rows for start in listed)
            forming, known = listed.get(read.boundary), reference.rows.get(read.boundary)
            self._wrong_responses[key] = wrong or bool(forming and known and forming[1:3] != known[1:3])
        return self._wrong_responses[key]

    def timeframe_policies(self, candidates, splits, count=48):
        """Every policy judged per timeframe on the recorded response alone, without a signal.

        Covers the boundaries at which a strategy could not be replayed, HOUR and HOUR_4
        above all. Checks that need a window see ``count`` candles, the shortest request
        of the strategies that use completed candles; where fewer were recorded, the row
        says ``reconstructed``. ``splits``: {name: boundary -> bool}.
        """
        table = defaultdict(list)
        for s in self.series:
            offsets = {x.offset for x in self.data.reads[s]}
            compared = candidates(tuple(o for o in TIMEFRAME_OFFSETS if o in offsets))
            for boundary, reads in self.by_boundary[s].items():
                if boundary - span(s[1]) not in self.references[s].rows:
                    continue
                need = self._need(s, boundary, policies.COMPLETED, count)
                for method, policy in compared:
                    outcome = policies.apply(policy, reads, s[0], need)
                    if outcome is None:
                        continue
                    # Only the check needs a window here: the signal is not computed.
                    proof = policies.evidence(policy, outcome, [policies.required(policy.check, count)])
                    found = (boundary, outcome, outcome.accepted and self._latest_wrong(s, outcome.read, need),
                             outcome.accepted and self._response_wrong(s, outcome.read))
                    for name, inside in splits.items():
                        if inside(boundary):
                            table[s[1], name, method, policy.name, proof].append(found)
        for (timeframe, name, method, policy, proof), found in table.items():
            accepted = sum(o.accepted for _, o, *_ in found)
            latest, response = sum(x[2] for x in found), sum(x[3] for x in found)
            boundaries = len({b for b, o, *_ in found if o.accepted})
            low, high = interval(latest, accepted, boundaries)
            waits = [o.waited for _, o, *_ in found]
            yield {"timeframe": timeframe, "split": name, "method": method, "policy": policy, "evidence": proof,
                   "decisions": len(found), "accepted": accepted, "boundaries_distinct": boundaries,
                   "latest_candle_discrepancies": latest,
                   "latest_candle_discrepancy_rate": r(latest / accepted) if accepted else "",
                   "latest_ci95_low": r(low), "latest_ci95_high": r(high),
                   "response_discrepancies": response,
                   "response_discrepancy_rate": r(response / accepted) if accepted else "",
                   "skipped": len(found) - accepted, "skipped_rate": r(1 - accepted / len(found)),
                   "requests_per_decision": r(sum(o.requests for _, o, *_ in found) / len(found), 2),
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

    def judgeable(self):
        """(series, read, truth) of every response that can be compared with the reference
        and was requested before the next boundary."""
        for s in self.series:
            reference, step = self.references[s], span(s[1])
            for read in self.data.reads[s]:
                final = reference.rows.get(read.boundary - step)
                if read.error or not read.rows or final is None or read.sent >= read.boundary + step:
                    continue
                how = reference.association(read)
                own = next((x for x in read.rows if x[START] == read.boundary - step), None)
                yield s, read, ("shifted" if how in (obs.OLDER, obs.NEWER) else
                                "mixed" if how == obs.MIXED else "absent" if own is None else
                                "final" if own[1:9] == final[1:9] else "stale")

    def integrity(self):
        """What each response-only check sees in the response **as recorded**, by what the
        response really was."""
        table = defaultdict(list)
        for s, read, what in self.judgeable():
            need = policies.Need(s[1])
            table[s[1], what, len(read.rows)].append((need.superseded(read), not need.plausible(read)))
        for (timeframe, what, size), rows in sorted(
                table.items(), key=lambda x: (span(x[0][0]), x[0][1:])):
            yield {"timeframe": timeframe, "response": what, "recorded_candles": size, "reads": len(rows),
                   "next_candle_listed": sum(a for a, _ in rows),
                   "sides_flagged_recorded": sum(b for _, b in rows)}

    def classification(self, windows=(21, 48, 201)):
        """Each check as a detector: true and false positives and negatives, kept apart by
        evidence. A positive is a response the check refuses.

        ``sides`` is meant to find misaligned ask prices, ``forming`` missing final ticks of
        a correctly joined response, and ``guard`` and ``complete`` anything wrong in the
        response. ``window``: candles the check was judged on, the newest of the response
        (``observed``) or completed from the reference (``reconstructed``).
        """
        table = defaultdict(list)
        for s, read, what in self.judgeable():
            need = policies.Need(s[1])
            wrong = self._response_wrong(s, read) or what != "final"
            found = []
            if what != "shifted":
                found.append(("forming", "", policies.OBSERVED, not need.superseded(read), what != "final"))
            for n in windows:
                proof = policies.OBSERVED if len(read.rows) >= n else policies.RECONSTRUCTED
                try:
                    rows = self._window(s, read, n)
                except InsufficientHistory:
                    continue
                sized = policies.Need(s[1], window=lambda _, rows=rows: rows)
                found += [("sides", n, proof, not sized.plausible(read), what == "shifted"),
                          ("guard", n, proof, not sized.sound(read), wrong),
                          ("complete", n, proof, not policies.passes(policies.COMPLETE, sized, read), wrong)]
            for check, n, proof, flagged, positive in found:
                for group in (s[1], "all"):
                    table[check, n, proof, group].append((read.boundary, flagged, positive))
        rank = lambda group: 0 if group == "all" else span(group)  # noqa: E731
        for (check, n, proof, group), rows in sorted(
                table.items(), key=lambda x: (x[0][0], x[0][1] or 0, x[0][2], rank(x[0][3]))):
            cells = Counter((flagged, positive) for _, flagged, positive in rows)
            result = {"check": check, "window": n, "evidence": proof, "timeframe": group, "responses": len(rows),
                      "boundaries_distinct": len({b for b, *_ in rows}),
                      "true_positives": cells[True, True], "false_negatives": cells[False, True],
                      "true_negatives": cells[False, False], "false_positives": cells[True, False]}
            for name, right, total in (
                    ("sensitivity", cells[True, True], cells[True, True] + cells[False, True]),
                    ("specificity", cells[False, False], cells[False, False] + cells[True, False])):
                kind = name == "sensitivity"
                low, high = interval(right, total, len({b for b, _, positive in rows if positive == kind}))
                result.update({name: r(right / total) if total else "", name + "_ci95_low": r(low),
                               name + "_ci95_high": r(high)})
            yield result

    def causal_windows(self):
        """Do the reconstructions depend on later knowledge? Every response shorter than a
        full request is completed twice: from the reference, and from nothing but the
        responses received before it was requested. Either way it stays a reconstruction."""
        totals = defaultdict(Counter)
        for s in self.series:
            count = max(policies.WIDE, MULTIPLE_HISTORY + 1 if s[1] == "HOUR_4" else 0)
            earlier = replay.Earlier(self.data.reads[s] + self.data.context[s], s[1])
            total = totals[s[1]]
            for read in self.data.reads[s]:
                if read.error is not None or not read.rows:
                    continue
                total["responses"] += 1
                if len(read.rows) >= count:
                    total["recorded_in_full"] += 1
                    continue
                before = earlier.advance(read.sent).window(read, count)
                if before is None:
                    total["not_known_before"] += 1
                    continue
                later = self._window(s, read, count)
                same = [row[:9] for row in before.rows] == [row[:9] for row in later]
                total["identical" if same else "different"] += 1
                verdicts = {sum(map(policies.crossed, rows)) >= policies.CROSSED_LIMIT
                            for rows in (before.rows, later)}
                total["sides_verdict_differs"] += len(verdicts) > 1
        for timeframe, total in sorted(totals.items(), key=lambda x: span(x[0])):
            yield {"timeframe": timeframe, **{k: total[k] for k in (
                "responses", "recorded_in_full", "identical", "different", "not_known_before",
                "sides_verdict_differs")}}

    def late_anomalies(self):
        """Candles still read wrongly at +30 s or later (HOUR and HOUR_4: +60 s), each with
        what is known about its recovery."""
        for s in self.series:
            limit = 60 if span(s[1]) >= 3600 else 30
            for candle in self.candles[s]:
                if candle.final is None:
                    continue
                seen = [(x, obs.state(candle, x)) for x in candle.own if x.lo < span(s[1])]
                wrong = [(x, what) for x, what in seen if what != obs.FINAL]
                if not wrong or wrong[-1][0].offset < limit:
                    continue
                last = wrong[-1][0]
                after = next((x.hi for x, _ in seen if x.lo > last.lo), None)
                later = next((x.hi for x in candle.sightings if x.lo > last.lo
                              and obs.state(candle, x) == obs.FINAL), None)
                yield {"epic": s[0], "timeframe": s[1], "boundary": iso(candle.boundary),
                       "right_before_it": any(what == obs.FINAL and x.lo < last.lo for x, what in seen),
                       "wrong_at_offsets": " ".join(str(x.offset) for x, _ in wrong if x.offset >= limit),
                       "kind": wrong[-1][1], "ask_prices": last.association, "last_wrong_s": r(last.lo, 1),
                       "recovery": "observed_at_own_boundary" if after else "right_censored",
                       "next_right_response_s": r(later, 1)}

    def delay_budget(self, delays):
        """Seconds a decision has left once its candles are in, under the existing deadline.

        ``delays``: [(strategy, case, delay, request sizes)]. The histories are requested
        one after the other. Indicators, position checks and orders come out of the rest.
        """
        for strategy, case, delay, sizes in delays:
            limit = min(MAX_SIGNAL_DELAY, span(strategy.inputs[0]))
            median, p95 = (sum(self.round_trip(n, q) for n in sizes) for q in (.5, .95))
            yield {"strategy": strategy.name, "case": case, "delay_s": delay, "history_requests": len(sizes),
                   "deadline_s": limit, "inputs_ready_median_s": r(delay + median, 1),
                   "inputs_ready_p95_s": r(delay + p95, 1), "left_at_p95_s": r(limit - delay - p95, 1),
                   "left_after_slowest_request_s": r(limit - delay - sum(
                       max(self.round_trips[min(n for n in self.round_trips if n >= size)]) for size in sizes), 1)}

    def epics_for(self, strategy):
        return [e for e in sorted({s[0] for s in self.series})
                if all((e, t) in self.by_boundary for t in strategy.inputs)]


def evaluate(strategy, records, key):
    """Sequential replay of one (policy, timing) over the ``records`` in which it can be
    evaluated: one strategy, any instruments.

    Both position paths start flat and step through the same boundaries. At a boundary
    that was left out neither steps, so each keeps its position (``replay_gaps`` counts
    those places). The result compares decisions; it is not a continuous trading history.
    """
    records = [x for x in records if key in x["policies"]]
    if not records:
        return None
    total, sums, gaps = Counter(), Counter(), 0
    for epic in sorted({x["epic"] for x in records}):
        rows = sorted((x for x in records if x["epic"] == epic), key=lambda x: x["index"])
        gaps += sum(b["index"] - a["index"] > 1 for a, b in zip(rows, rows[1:]))
        candidate, settled = replay.Position(strategy), replay.Position(strategy)
        paths = [candidate.step(x["policies"][key]["value"]) for x in rows], [
            settled.step(x["reference"]) for x in rows]
        total.update(replay.compare_paths([x["boundary"] for x in rows], *paths))
    found = [x["policies"][key] for x in records]
    for own in found:
        sums.update({name: 1 for name in ("latest", "response", "input", "signal") if own[name]})
        sums["skipped"] += own["skipped"]
        sums["skipped_right"] += own["skipped"] and own["latest_right"]
        sums["input", own["cause"]] += bool(own["input"])
        sums["signal", own["cause"]] += bool(own["signal"])
        sums[own["evidence"]] += 1
    n, accepted = len(records), len(records) - sums["skipped"]
    boundaries = len({x["boundary"] for x in records})
    used = len({x["boundary"] for x in records if not x["policies"][key]["skipped"]})
    low, high = interval(sums["signal"], accepted, used)
    causes = "misaligned", "missing_ticks", "next_candle_not_listed"
    share = lambda hits: r(hits / accepted, 5) if accepted else ""  # noqa: E731
    stats = lambda name: [own[name] for own in found]  # noqa: E731
    return {
        "decisions": n, "boundaries_distinct": boundaries, "observed_decisions": sums[policies.OBSERVED],
        "reconstructed_decisions": sums[policies.RECONSTRUCTED], "accepted": accepted,
        "skipped": sums["skipped"], "skipped_rate": r(sums["skipped"] / n),
        "skipped_though_latest_right": sums["skipped_right"],
        "latest_candle_discrepancies": sums["latest"], "latest_candle_discrepancy_rate": share(sums["latest"]),
        "response_discrepancies": sums["response"], "response_discrepancy_rate": share(sums["response"]),
        "input_discrepancies": sums["input"], "input_discrepancy_rate": share(sums["input"]),
        "signal_disagreements": sums["signal"], "signal_disagreement_rate": share(sums["signal"]),
        "signal_ci95_low": r(low, 5), "signal_ci95_high": r(high, 5),
        "same_signal_rate_all_decisions": r((accepted - sums["signal"]) / n, 5),
        "target_disagreements": total["position_differs"],
        "target_disagreement_rate": r(total["position_differs"] / n, 5), "replay_gaps": gaps,
        **{f"{what}_{cause}": sums[what, cause] for what in ("input", "signal") for cause in causes},
        **{k: total[k] for k in ("entries", "entries_missed", "entries_delayed", "entries_unintended", "exits",
                                 "exits_delayed", "exits_unintended", "reversals", "reversals_differ")},
        "requests_per_decision": r(sum(stats("requests")) / n, 2),
        "scheduled_delay_mean_s": r(sum(stats("scheduled")) / n, 1),
        "measured_latency_mean_s": r(sum(stats("measured")) / n, 1),
        "measured_latency_p95_s": r(obs.quantile(stats("measured"), .95), 1),
        "measured_latency_max_s": r(max(stats("measured")), 1),
        "sequential_latency_mean_s": r(sum(stats("sequential")) / n, 1),
        "sequential_latency_p95_s": r(obs.quantile(stats("sequential"), .95), 1)}


def choose_adaptive(study, cut, *, per_instrument):
    """Smallest delay whose development wrong-candle rate meets the target, per series or
    timeframe; only candles that completed before ``cut`` are used."""
    counts = defaultdict(Counter)
    for s in study.series:
        key = s if per_instrument else s[1]
        for candle in study.candles[s]:
            if candle.final is not None and candle.boundary < cut:
                for sighting in study.on_time(candle):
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
