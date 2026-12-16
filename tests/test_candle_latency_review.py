"""Regression tests for the review of the issue #17 analysis (REVIEW_CORRECTIONS.md). No network.

One synthetic market with known final prices answers every question here: each test
records responses that say something wrong about it and checks what the analysis concludes.
"""

import csv
import logging
import math
from pathlib import Path
import sys
import tempfile
import unittest

from trading_bot.config.paths import ROOT

RESEARCH = ROOT / "research" / "candle-publication-latency"
sys.path.insert(0, str(RESEARCH))

from candle_latency import observations as obs, policies, replay, study  # noqa: E402
from candle_latency.candles import CLOSE_ASK, OPEN_ASK, START, span  # noqa: E402
import analyze  # noqa: E402
import manifest  # noqa: E402

B = 1797336000  # 2026-12-15T12:00:00Z: a HOUR_4 and MINUTE_30 boundary.
HALF = B + 1800  # Only MINUTE_30 completes here.
LATER = B + 14400 + 45  # When a full history was read, long after every decision.
EPIC = "EURUSD"
STRATEGY = {s.name: s for s in replay.STRATEGIES}


def setUpModule():
    study.quiet_selection_logs()


def tearDownModule():
    logging.getLogger("trading_bot.utils.candles").setLevel(logging.NOTSET)


def final(timeframe, start, drift=0.0):
    """The settled candle: a wave, so that neighbouring candles always differ."""
    level = lambda k: 100 + math.sin(k / 3) + k % 2 / 50 + drift  # noqa: E731
    i = start // span(timeframe)
    first, last, spread = level(i), level(i + .9), .002
    high, low = max(first, last) + .01, min(first, last) - .01
    return (start, first, first + spread, high, high + spread, low, low + spread, last, last + spread, 1)


def edited(row, **prices):
    row = list(row)
    for name, value in prices.items():
        row[{"open_ask": OPEN_ASK, "close_ask": CLOSE_ASK, "high_ask": 4}[name]] = value
    return tuple(row)


def response(timeframe, boundary, offset, count, *, forming=True, shift=0, edit=None, trip=1.0):
    """``count`` candles as a broker would answer. ``shift``: the ask prices belong to the
    candle that many places away. ``edit``: {candles back from the newest completed: prices}."""
    step = span(timeframe)
    newest = boundary if forming else boundary - step
    rows = [final(timeframe, newest - step * i) for i in range(count - 1, -1, -1)]
    if shift:
        rows = [replay.with_ask_of(row, final(timeframe, row[START] + shift * step)) for row in rows]
    for back, prices in (edit or {}).items():
        place = next(i for i, row in enumerate(rows) if row[START] == boundary - step * (1 + back))
        rows[place] = edited(rows[place], **prices)
    return obs.Read(EPIC, timeframe, boundary, offset, boundary + offset, boundary + offset + trip, tuple(rows))


def history(timeframe, at, count=400, drift=0.0):
    newest = int(at) // span(timeframe) * span(timeframe)
    rows = tuple(final(timeframe, newest - span(timeframe) * i, drift) for i in range(count, -1, -1))
    return obs.Read(EPIC, timeframe, None, None, at, at + 1, rows)


def studied(*reads, context=None):
    data = obs.Data()
    for read in reads:
        data.reads[EPIC, read.timeframe].append(read)
    for timeframe in {read.timeframe for read in reads}:
        data.reads[EPIC, timeframe].sort(key=lambda r: r.sent)
        data.context[EPIC, timeframe] = context or [history(timeframe, LATER)]
    return study.Study(data)


def decide(strategy, reads, policy, timing=study.SINGLE, boundary=B, context=None):
    """The judged decision of one policy, or the reason why there is none."""
    records = studied(*reads, context=context).decisions(STRATEGY[strategy], EPIC, [policy])
    record = next(x for x in records if x["boundary"] == boundary)
    key = policy.name, timing
    return record["policies"].get(key) or record["unevaluable"][key]


def two_inputs(boundary=B, short=((30, {}), (60, {})), long_=((30, {}), (60, {})), sizes=(61, 211)):
    return [*(response("MINUTE_30", boundary, o, sizes[0], **{"trip": 0.7, **k}) for o, k in short),
            *(response("HOUR_4", boundary, o, sizes[1], **{"trip": 1.2, **k}) for o, k in long_)]


def published(name):
    with open(RESEARCH / "results" / name, encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


STALE = {"edit": {0: {"close_ask": 90.0}}}
FIXED, SIXTY, SEVENTY_FIVE = policies.FixedDelay(30), analyze.by_timeframe(60), analyze.by_timeframe(75)


class SharedDelayTests(unittest.TestCase):
    """Finding 1."""

    def test_a_shared_delay_reads_both_inputs_later_than_independent_delays_do(self):
        reads = two_inputs(short=((30, STALE), (60, {})))
        shared = decide("multiple-hma", reads, SIXTY, study.SHARED)
        independent = decide("multiple-hma", reads, SIXTY, study.INDEPENDENT)
        self.assertEqual((shared["input"], independent["input"]), (False, True))
        self.assertEqual(independent["inputs"], [True, False])
        for found, ready in ((shared, (60.7, 61.2)), (independent, (30.7, 61.2))):
            self.assertEqual(tuple(round(x, 3) for x in found["ready"]), ready)
            self.assertEqual((found["scheduled"], found["requests"]), (60, 2))

    def test_both_inputs_at_one_boundary_can_be_fully_observed(self):
        found = decide("multiple-hma", two_inputs(), SIXTY, study.SHARED)
        self.assertEqual((found["evidence"], found["signal"]), (policies.OBSERVED, False))

    def test_only_the_short_input_completing_is_conditional_however_complete_its_response(self):
        reads = two_inputs() + two_inputs(HALF, long_=())
        result = studied(*reads)
        record = next(x for x in result.decisions(STRATEGY["multiple-hma"], EPIC, [SIXTY])
                      if x["boundary"] == HALF)
        found = record["policies"][SIXTY.name, study.SHARED]
        self.assertEqual((record["shared_boundary"], found["scheduled"]), (False, 30))
        self.assertEqual((found["evidence"], found["requests"]), (policies.RECONSTRUCTED, 2))
        self.assertEqual(len(found["ready"]), 1)  # Nothing was measured for the long input.

    def test_the_assumed_long_history_is_compared_with_what_was_known_before(self):
        def label(long_):
            records = studied(*two_inputs(long_=long_), *two_inputs(HALF, long_=())).decisions(
                STRATEGY["multiple-hma"], EPIC, [SIXTY])
            return {x["boundary"]: x["long_history"] for x in records}
        self.assertEqual(label(((60, {}),)), {B: None, HALF: "known_before"})
        self.assertEqual(label(((60, STALE),))[HALF], "differs_from_before")
        self.assertEqual(label(((5, {}),))[HALF], "not_known_before")  # Never read while settled.

    def test_a_missing_read_at_the_shared_offset_is_never_replaced(self):
        reads = two_inputs(long_=((60, {}), (75, {})))  # MINUTE_30 was not read at +75 s.
        self.assertEqual(decide("multiple-hma", reads, SEVENTY_FIVE, study.SHARED), "read_not_recorded")
        self.assertEqual(decide("multiple-hma", reads, SEVENTY_FIVE, study.INDEPENDENT)["scheduled"], 75)
        both = two_inputs(short=((75, {}),), long_=((75, {}),))
        self.assertEqual(decide("multiple-hma", both, SEVENTY_FIVE, study.SHARED)["scheduled"], 75)

    def test_a_short_recorded_response_is_not_called_fully_observed(self):
        for sizes in ((6, 211), (61, 6), (6, 6)):
            found = decide("multiple-hma", two_inputs(sizes=sizes), SIXTY, study.SHARED)
            self.assertEqual((found["evidence"], found["signal"]), (policies.RECONSTRUCTED, False))

    def test_sequential_requests_add_up_while_the_concurrent_measurement_is_their_maximum(self):
        found = decide("multiple-hma", two_inputs(), SIXTY, study.SHARED)
        self.assertEqual((round(found["measured"], 3), round(found["sequential"], 3)), (61.2, 61.9))
        single = decide("hma", two_inputs(long_=()), FIXED)
        self.assertEqual(round(single["measured"], 3), round(single["sequential"], 3))

    def test_the_sequential_estimate_charges_a_short_recording_for_the_full_request(self):
        full = [response("MINUTE_30", B - 1800, 30, 61, trip=1.5)]
        short = decide("hma", [response("MINUTE_30", B, 30, 6, trip=.7), *full], FIXED)
        self.assertEqual((round(short["measured"], 3), round(short["sequential"], 3)), (30.7, 31.5))

    def test_a_shared_retry_accepts_only_a_round_in_which_every_input_passes(self):
        policy = policies.Verified((5, 10, 15), matches=1, check=policies.FORMING)
        late = {"forming": False}
        reads = two_inputs(short=((5, {}), (10, late), (15, {})), long_=((5, late), (10, {}), (15, {})))
        shared = decide("multiple-hma", reads, policy, study.SHARED)
        independent = decide("multiple-hma", reads, policy, study.INDEPENDENT)
        self.assertEqual((shared["scheduled"], shared["requests"]), (15, 6))
        self.assertEqual((independent["scheduled"], independent["requests"]), (10, 3))


class EvidenceTests(unittest.TestCase):
    """Finding 2."""

    def test_a_window_is_observed_only_when_the_response_held_all_of_it(self):
        self.assertEqual(len(replay.recorded(response("MINUTE_30", B, 30, 61), 48).rows), 48)
        self.assertIsNone(replay.recorded(response("MINUTE_30", B, 30, 47), 48))
        for count, expected in ((61, policies.OBSERVED), (48, policies.OBSERVED), (47, policies.RECONSTRUCTED)):
            found = decide("hma", [response("MINUTE_30", B, 30, count)], FIXED)
            self.assertEqual((count, found["evidence"], found["input"]), (count, expected, False))

    def test_a_check_wider_than_the_response_makes_the_decision_reconstructed(self):
        reads = [response("MINUTE_30", B, 30, 61)]
        for check, expected in (("", policies.OBSERVED), (policies.GUARD, policies.OBSERVED),
                                (policies.FORMING, policies.OBSERVED), (policies.GUARD_WIDE, policies.RECONSTRUCTED)):
            self.assertEqual(decide("hma", reads, policies.FixedDelay(30, check))["evidence"], expected)
        retry = policies.Verified((20, 30), matches=1, check=policies.SIDES)
        reads.append(response("MINUTE_30", B, 20, 6, shift=1, forming=False))  # Refused on a filled-in window.
        self.assertEqual(decide("hma", reads, retry)["evidence"], policies.RECONSTRUCTED)

    def test_insufficient_history_is_unevaluable_not_a_skip(self):
        reads, wide = [response("MINUTE_30", B, 30, 6)], policies.FixedDelay(30, policies.SIDES_WIDE)
        for known, narrow_enough in ((30, False), (100, True)):  # Candles before the boundary.
            context = [history("MINUTE_30", LATER, count=8 + known)]
            found = decide("hma", reads, FIXED, context=context)
            self.assertEqual(found != "insufficient_history", narrow_enough)
            self.assertEqual(decide("hma", reads, wide, context=context), "insufficient_history")

    DECIDED = "value", "skipped", "evidence", "requests", "scheduled", "measured"

    def choices(self, strategy, reads, context=None, relabel=False):
        compared = [p for _, p in analyze.candidates((5, 10, 15, 20, 25, 30))]
        result = studied(*reads, context=context)
        if relabel:
            self.relabel(result)
        records = result.decisions(STRATEGY[strategy], EPIC, compared)
        return {key: tuple(str(found[name]) for name in self.DECIDED) for x in records
                for key, found in x["policies"].items() if found["evidence"] == policies.OBSERVED}

    @staticmethod
    def relabel(result):
        for reference in result.references.values():
            reference.association = lambda read: obs.NEWER

    def observed_reads(self):
        offsets = (5, 10, 15, 20, 25, 30)
        shifted = {5: {"shift": 1, "forming": False}, 10: STALE, 15: {"shift": -1}}
        return [response("MINUTE_5", B, o, 201, **shifted.get(o, {})) for o in offsets]

    def test_a_later_reference_cannot_change_a_fully_observed_decision(self):
        before = self.choices("ema-hma", self.observed_reads())
        after = self.choices("ema-hma", self.observed_reads(), [history("MINUTE_5", LATER, drift=5.0)])
        self.assertGreater(len(before), 30)
        self.assertEqual(before, after)
        wrong = decide("ema-hma", self.observed_reads(), FIXED,
                       context=[history("MINUTE_5", LATER, drift=5.0)])
        self.assertTrue(wrong["input"])  # Only the judgement changed.

    def test_a_later_classification_of_the_shift_cannot_change_a_fully_observed_decision(self):
        before = self.choices("ema-hma", self.observed_reads())
        self.assertEqual(self.choices("ema-hma", self.observed_reads(), relabel=True), before)
        inputs = []  # A reconstruction does change.
        for relabel in (False, True):
            result = studied(response("MINUTE_5", B, 30, 6))
            if relabel:
                self.relabel(result)
            record = next(x for x in result.decisions(STRATEGY["ema-hma"], EPIC, [FIXED]) if x["boundary"] == B)
            inputs.append(record["policies"][FIXED.name, study.SINGLE]["input"])
        self.assertEqual(inputs, [False, True])

    def test_observed_and_reconstructed_decisions_are_never_mixed_silently(self):
        reads = [response("MINUTE_30", B, 30, 61), response("MINUTE_30", HALF, 30, 6, **STALE)]
        records = studied(*reads).decisions(STRATEGY["hma"], EPIC, [FIXED])
        key = FIXED.name, study.SINGLE
        row = {proof: analyze.measure(STRATEGY["hma"], records, key, proof)
               for proof in (None, policies.OBSERVED, policies.RECONSTRUCTED)}
        self.assertEqual([row[p]["decisions"] for p in row], [2, 1, 1])
        self.assertEqual([row[p]["input_discrepancies"] for p in row], [1, 0, 1])
        self.assertEqual((row[None]["observed_decisions"], row[None]["reconstructed_decisions"]), (1, 1))
        self.assertEqual(row[policies.OBSERVED]["reconstructed_decisions"], 0)

    def test_detector_counts_are_published_per_kind_of_evidence(self):
        shifted = {"shift": -1}
        reads = [response("MINUTE_5", B, 5, 60, **shifted), response("MINUTE_5", B, 30, 60),
                 response("MINUTE_5", B + 300, 5, 6, **shifted), response("MINUTE_5", B + 300, 30, 6)]
        table = {(x["check"], x["window"], x["evidence"]): x for x in studied(*reads).classification((6, 48))
                 if x["timeframe"] == "all"}
        wide = {proof: table["sides", 48, proof] for proof in (policies.OBSERVED, policies.RECONSTRUCTED)}
        for row in wide.values():
            self.assertEqual([row[k] for k in ("true_positives", "false_negatives", "true_negatives",
                                               "false_positives")], [1, 0, 1, 0])
        self.assertEqual(table["sides", 6, policies.OBSERVED]["responses"], 4)
        self.assertNotIn(("sides", 6, policies.RECONSTRUCTED), table)
        alone = studied(response("MINUTE_5", B, 5, 6, **shifted)).classification((6,))
        self.assertNotIn("forming", {x["check"] for x in alone})  # Not its question when misaligned.

    def test_earlier_responses_complete_a_window_without_any_later_one(self):
        known = history("MINUTE_5", B - 240)
        later = history("MINUTE_5", B + 3660, drift=5.0)
        short = response("MINUTE_5", B, 5, 6, shift=-1)
        earlier = replay.Earlier([known, later, short], "MINUTE_5").advance(short.sent)
        self.assertEqual(earlier.association(short), obs.OLDER)
        window = earlier.window(short, 48).rows
        self.assertEqual([r[:9] for r in window], [r[:9] for r in response("MINUTE_5", B, 5, 48, shift=-1).rows])
        self.assertIsNone(replay.Earlier([later], "MINUTE_5").advance(short.sent).window(short, 48))
        table = list(studied(short, context=[known, history("MINUTE_5", B + 3660)]).causal_windows())
        self.assertEqual((table[0]["identical"], table[0]["different"]), (1, 0))


class InputWindowTests(unittest.TestCase):
    """Finding 3: the newest candle, the response, the consumed input and the signal are
    four different questions."""

    def check(self, strategy, reads, *, latest, response, input, timing=study.SINGLE, policy=FIXED):
        found = decide(strategy, reads, policy, timing)
        self.assertEqual({k: found[k] for k in ("latest", "response", "input")},
                         {"latest": latest, "response": response, "input": input})
        return found

    def test_complete_window_is_right(self):
        for strategy, timeframe, count in (("hma", "MINUTE_30", 48), ("ema-hma", "MINUTE_5", 201),
                                           ("sma", "MINUTE", 22), ("moving-average", "MINUTE", 22)):
            found = self.check(strategy, [response(timeframe, B, 30, count)],
                               latest=False, response=False, input=False)
            self.assertEqual((found["signal"], found["cause"]), (False, None))

    def test_an_older_consumed_candle_is_wrong_behind_a_correct_newest_one(self):
        old = {"edit": {30: {"close_ask": 90.0}}}
        self.check("hma", [response("MINUTE_30", B, 30, 61, **old)], latest=False, response=True, input=True)
        self.check("ema-hma", [response("MINUTE_5", B, 30, 201, **old)], latest=False, response=True, input=True)
        opens = {"edit": {10: {"open_ask": 90.0}}}
        self.check("sma", [response("MINUTE", B, 30, 22, **opens)], latest=False, response=True, input=True)

    def test_only_the_newest_candle_is_wrong(self):
        self.check("hma", [response("MINUTE_30", B, 30, 61, **STALE)], latest=True, response=True, input=True)

    def test_a_wrong_newest_candle_need_not_touch_the_consumed_price(self):
        high = {"edit": {0: {"high_ask": 150.0}}}  # The strategies read closes only.
        self.check("hma", [response("MINUTE_30", B, 30, 61, **high)], latest=True, response=True, input=False)

    def test_a_wrong_candle_outside_the_consumed_window_does_not_count_as_input(self):
        far = {"edit": {55: {"close_ask": 90.0}}}  # hma requests 48 of the 61 candles.
        self.check("hma", [response("MINUTE_30", B, 30, 61, **far)], latest=False, response=True, input=False)
        close = {"edit": {3: {"close_ask": 90.0}}}  # sma reads opening prices.
        self.check("sma", [response("MINUTE", B, 30, 22, **close)], latest=False, response=True, input=False)
        oldest = {"edit": {19: {"open_ask": 90.0}}}  # 21 opens against 20.
        self.check("sma", [response("MINUTE", B, 30, 22, **oldest)], latest=False, response=True, input=True)
        self.check("moving-average", [response("MINUTE", B, 30, 22, **oldest)],
                   latest=False, response=True, input=False)

    def test_a_shifted_window_with_a_coincidentally_right_newest_ask(self):
        right = final("MINUTE_30", B - 1800)
        read = response("MINUTE_30", B, 30, 61, shift=-1)
        rows = tuple(right if row[START] == B - 1800 else row for row in read.rows)
        read = obs.Read(EPIC, "MINUTE_30", B, 30, read.sent, read.done, rows)
        found = self.check("hma", [read], latest=False, response=True, input=True)
        self.assertTrue(found["input"])

    def test_either_input_of_multiple_hma_can_be_the_wrong_one(self):
        old = {"edit": {100: {"close_ask": 90.0}}}
        reads = two_inputs(long_=((30, old), (60, old)))
        found = self.check("multiple-hma", reads, latest=False, response=True, input=True,
                           timing=study.SHARED, policy=SIXTY)
        self.assertEqual(found["inputs"], [False, True])

    def test_an_open_price_strategy_that_gets_the_previous_candle(self):
        for strategy in ("sma", "moving-average"):
            found = self.check(strategy, [response("MINUTE", B, 30, 22, forming=False)],
                               latest=True, response=False, input=True)
            self.assertEqual(found["cause"], "next_candle_not_listed")

    def test_hma_windows_of_47_and_48_closes_agree(self):
        for forming in (True, False):
            self.check("hma", [response("MINUTE_30", B, 30, 48, forming=forming)],
                       latest=False, response=False, input=False)

    def test_windows_are_compared_by_timestamp_not_by_position(self):
        pairs = ((1, 5.0), (2, 5.0), (3, 5.0))
        moved = ((0, 5.0), (1, 5.0), (2, 5.0))  # Same prices, one candle earlier.
        self.assertEqual(replay.inputs_differ([pairs, moved], [pairs, pairs]), [False, True])

    def test_skips_and_unevaluable_decisions_have_no_discrepancy(self):
        missing = [response("MINUTE_30", B - 1800, 30, 61)]
        absent = obs.Read(EPIC, "MINUTE_30", B, 30, B + 30, B + 31, missing[0].rows[:-1])
        failed = obs.Read(EPIC, "MINUTE_30", B, 30, B + 30, B + 31, (), "http_429")
        for read in (absent, failed):
            found = decide("hma", [read], FIXED)
            self.assertEqual([found[k] for k in ("skipped", "latest", "response", "input", "signal", "value")],
                             [True, None, None, None, None, None])
            self.assertFalse(found["latest_right"])
        reads = [response("MINUTE_30", HALF, 30, 61), absent]
        records = studied(*reads).decisions(STRATEGY["hma"], EPIC, [FIXED, policies.FixedDelay(20)])
        row = analyze.measure(STRATEGY["hma"], records, (FIXED.name, study.SINGLE))
        self.assertEqual((row["decisions"], row["accepted"], row["skipped"], row["input_discrepancies"],
                          row["same_signal_rate_all_decisions"]), (2, 1, 1, 0, .5))
        self.assertIsNone(analyze.measure(STRATEGY["hma"], records, ("fixed_20s", study.SINGLE)))


class PairedComparisonTests(unittest.TestCase):
    """Finding 4."""

    def test_a_boundary_without_any_read_is_unevaluable_not_invisible(self):
        reads = [response("MINUTE_30", B + 1800 * i, 30, 61) for i in (0, 3)]
        records = studied(*reads).decisions(STRATEGY["hma"], EPIC, [FIXED])
        self.assertEqual([len(x["policies"]) for x in records], [1, 0, 0, 1])
        row = analyze.measure(STRATEGY["hma"], records, (FIXED.name, study.SINGLE))
        self.assertEqual((row["eligible"], row["unevaluable"], row["decisions"], row["replay_gaps"]), (4, 2, 2, 1))

    def test_skipping_lowers_the_outcome_over_all_decisions(self):
        quiet = {"forming": False}
        reads = [response("MINUTE_30", B + 1800 * i, 30, 61, **(quiet if i % 2 else {})) for i in range(4)]
        picky = policies.FixedDelay(30, policies.FORMING)
        records = studied(*reads).decisions(STRATEGY["hma"], EPIC, [FIXED, picky])
        plain, checked = (analyze.measure(STRATEGY["hma"], records, (p.name, study.SINGLE)) for p in (FIXED, picky))
        self.assertEqual((plain["signal_disagreement_rate"], checked["signal_disagreement_rate"]), (0, 0))
        self.assertEqual((plain["same_signal_rate_all_decisions"], checked["same_signal_rate_all_decisions"]), (1, .5))
        self.assertEqual(checked["skipped_though_latest_right"], 2)

    def test_a_left_out_boundary_moves_neither_position(self):
        def record(index, value, reference):
            found = dict.fromkeys(("latest", "response", "input", "signal", "cause"))
            return {"index": index, "boundary": B + index, "epic": EPIC, "reference": reference, "policies": {"p": {
                **found, "value": value, "skipped": False, "latest_right": True, "evidence": policies.OBSERVED,
                "requests": 1, "scheduled": 5, "measured": 6.0, "sequential": 6.0}}}
        rows = [record(0, "BUY", "BUY"), record(5, "BUY", "BUY"), record(6, "SELL", "BUY")]
        row = study.evaluate(STRATEGY["hma"], rows, "p")
        self.assertEqual((row["entries"], row["replay_gaps"], row["target_disagreements"]), (1, 1, 1))

    def test_a_read_queued_past_the_next_boundary_is_not_an_observation_of_its_offset(self):
        late = response("MINUTE", B + 60, 17, 22)  # What a "+30 s" read at +77 s really got.
        late = obs.Read(EPIC, "MINUTE", B, 30, late.sent, late.done, late.rows)
        result = studied(late, response("MINUTE", B, 5, 22))
        record = result.decisions(STRATEGY["sma"], EPIC, [FIXED])[0]
        self.assertEqual(record["unevaluable"], {(FIXED.name, study.SINGLE): "read_not_recorded"})
        self.assertEqual([x["offset"] for x in result.revisions()], [5])

    def test_published_tables_reconcile(self):
        """The committed tables: paired denominators, evidence and outcomes add up."""
        rows = published("mitigation_comparison.csv")
        paired = {}
        for row in rows:
            count = {k: int(row[k]) for k in (
                "eligible", "unevaluable", "decisions", "accepted", "skipped", "observed_decisions",
                "reconstructed_decisions", "signal_disagreements", "input_discrepancies")}
            self.assertEqual(count["eligible"], count["unevaluable"] + count["decisions"])
            self.assertEqual(count["decisions"], count["accepted"] + count["skipped"])
            self.assertEqual(count["decisions"], count["observed_decisions"] + count["reconstructed_decisions"])
            self.assertLessEqual(count["signal_disagreements"], count["input_discrepancies"])
            if row["sample"] == "common" and row["policy"] not in analyze.NOT_RECORDED:
                self.assertEqual(count["unevaluable"], 0)
                paired.setdefault((row["strategy"], row["split"]), set()).add(count["decisions"])
        self.assertTrue(paired and all(len(sizes) == 1 for sizes in paired.values()))
        parts = {}
        for row in published("mitigation_by_evidence.csv"):
            key = tuple(row[k] for k in ("strategy", "policy", "timing", "split", "sample"))
            parts[key] = parts.get(key, 0) + int(row["decisions"])
            other = "reconstructed" if row["evidence"] == "observed" else "observed"
            self.assertEqual(int(row[other + "_decisions"]), 0)
        whole = {tuple(row[k] for k in ("strategy", "policy", "timing", "split", "sample")): int(row["decisions"])
                 for row in rows if row["split"] in ("all", "evaluation") and row["online_default"] == "True"}
        self.assertEqual(parts, whole)


class UncertaintyTests(unittest.TestCase):
    """Finding 5."""

    def test_no_failure_in_few_boundaries_is_not_a_zero_rate(self):
        low, high = study.interval(0, 42, 6)  # HOUR_4: 42 candles, six moments.
        self.assertEqual(low, 0)
        self.assertAlmostEqual(high, .390, 3)
        self.assertAlmostEqual(obs.wilson(0, 42)[1], .084, 3)
        self.assertTrue(math.isnan(study.interval(0, 0, 0)[1]))
        reads = [response("MINUTE_30", B + 1800 * i, 30, 61) for i in range(3)]
        row = analyze.measure(STRATEGY["hma"], studied(*reads).decisions(STRATEGY["hma"], EPIC, [FIXED]),
                              (FIXED.name, study.SINGLE))
        self.assertEqual((row["signal_disagreements"], row["signal_ci95_low"]), (0, 0))
        self.assertGreater(row["signal_ci95_high"], .5)

    def test_a_recovered_anomaly_is_told_from_one_whose_recovery_was_not_seen(self):
        good, bad = {}, {"shift": -1}
        recovered = [response("MINUTE_30", B, o, 61, **k) for o, k in ((30, good), (60, bad), (120, good))]
        censored = [response("MINUTE_30", HALF, o, 61, **k) for o, k in ((30, good), (60, good), (300, bad))]
        result = studied(*recovered, *censored, response("MINUTE_30", HALF + 1800, 5, 61))
        rows = {x["boundary"][11:16]: x for x in result.late_anomalies()}
        self.assertEqual([(rows[t]["recovery"], rows[t]["last_wrong_s"], rows[t]["right_before_it"])
                          for t in ("12:00", "12:30")],
                         [("observed_at_own_boundary", 60, True), ("right_censored", 300, True)])
        self.assertEqual(rows["12:30"]["next_right_response_s"], 1806)  # Only at the next boundary.
        table = next(x for x in result.stabilization(lambda s, c: ["x"]) if x["cause"] == "any")
        self.assertEqual((table["right_censored"], table["max_by_s"]), (1, "inf"))

    def test_a_late_misaligned_response_is_not_a_late_revision(self):
        reads = [response("MINUTE_30", B, o, 61, **k) for o, k in ((120, {}), (300, {"shift": -1}))]
        row = next(studied(*reads).candle_summary())
        self.assertEqual((row["revised_after_120s"], row["settled_reads_misaligned"],
                          row["reference_from_own_boundary"]), (0, 1, 0))

    def test_a_reference_taken_from_the_judged_boundary_is_counted(self):
        reads = [response("MINUTE_30", B, o, 61) for o in (5, 60)]
        row = next(studied(*reads, context=[history("MINUTE_30", B - 600)]).candle_summary())
        self.assertEqual(row["reference_from_own_boundary"], 1)


class GuardTests(unittest.TestCase):
    """The lightweight integrity guard, an additional research candidate."""

    def accepted(self, read, kind=policies.COMPLETED):
        need = policies.Need(read.timeframe, kind)
        return policies.apply(policies.FixedDelay(30, policies.GUARD), {30: read}, EPIC, need).accepted

    def test_guard_accepts_a_valid_response_without_the_next_candle(self):
        for forming in (True, False):
            self.assertTrue(self.accepted(response("MINUTE_30", B, 30, 61, forming=forming)))
        self.assertFalse(self.accepted(response("MINUTE", B, 30, 22, forming=False), policies.OPENING))
        self.assertTrue(self.accepted(response("MINUTE", B, 30, 22), policies.OPENING))

    def test_guard_refuses_structural_faults(self):
        good = response("MINUTE_30", B, 30, 61)
        self.assertFalse(self.accepted(response("MINUTE_30", B, 30, 61, shift=-1)))
        self.assertFalse(self.accepted(response("MINUTE_30", B, 30, 61, edit={5: {"high_ask": 1.0}})))
        for rows in (good.rows[:-2], ((good.rows[0][0] + 60, *good.rows[0][1:]), *good.rows[1:]),
                     (good.rows[1], good.rows[0], *good.rows[2:])):  # Missing, off the grid, unordered.
            self.assertFalse(self.accepted(obs.Read(EPIC, "MINUTE_30", B, 30, good.sent, good.done, tuple(rows))))

    def test_guard_does_not_prove_alignment_or_final_ticks(self):
        flat = [(B - 1800 * i, *(v for _ in range(4) for v in (100.0, 100.5 + i / 1000)), 1) for i in range(60, -1, -1)]
        shifted = tuple(replay.with_ask_of(a, b) for a, b in zip(flat[1:], flat))
        self.assertTrue(self.accepted(obs.Read(EPIC, "MINUTE_30", B, 30, B + 30, B + 31, shifted)))
        self.assertTrue(self.accepted(response("MINUTE_30", B, 30, 61, edit={0: {"close_ask": final(
            "MINUTE_30", B - 1800)[2]}})))


class BudgetTests(unittest.TestCase):
    def test_the_delay_is_charged_against_the_unchanged_deadline(self):
        result = studied(response("MINUTE", B, 30, 22, trip=1.0), *two_inputs())
        rows = {(x["strategy"], x["case"]): x for x in result.delay_budget(analyze.budget_cases())}
        sma = rows["sma", "every boundary"]
        self.assertEqual((sma["deadline_s"], sma["delay_s"], sma["left_at_p95_s"]), (60, 30, 29))
        both = rows["multiple-hma", "both inputs complete"]
        self.assertEqual((both["deadline_s"], both["history_requests"], both["inputs_ready_median_s"]), (120, 2, 76.9))


class ManifestTests(unittest.TestCase):
    def test_manifest_describes_raw_files_without_their_content(self):
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory) / "r"
            run.mkdir()
            (run / "observations.jsonl").write_text('{"k":"obs","rows":[[1,2.5]]}\n{"k":"miss"}\n{"k":"obs","err":"x"}\n')
            (run / "state.json").write_text('{"run":"r","config":"pilot","started":"a","updated":"b","pid":7}')
            found = manifest.describe("r", Path(directory))
        self.assertEqual(found["records"], {"miss": 1, "obs": 1, "obs_error": 1})
        self.assertEqual(found["files"]["observations.jsonl"]["bytes"], 64)
        self.assertEqual(len(found["files"]["observations.jsonl"]["sha256"]), 64)
        self.assertNotIn("pid", str(found))
        self.assertNotIn("2.5", str(found))


if __name__ == "__main__":
    unittest.main()
