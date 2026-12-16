"""Offline tests of the issue #17 analysis: censoring, policies, replay. No network."""

import json
import logging
from pathlib import Path
import sys
import tempfile
import unittest

from trading_bot.config.paths import ROOT
from trading_bot.strategies import signals

RESEARCH = ROOT / "research" / "candle-publication-latency"
sys.path.insert(0, str(RESEARCH))

from candle_latency import observations as obs, policies, replay, study  # noqa: E402
import analyze  # noqa: E402

B = 1797321600  # 2026-12-15T08:00:00Z, a HOUR_4 boundary.
STEP = 300


def row(start, close=1.0, open_=1.0):
    return (start, open_, open_, 2.0, 2.0, 0.5, 0.5, close, close, 1)


def read(offset, *rows, boundary=B, rtt=0.7, error=None, tf="MINUTE_5"):
    return obs.Read("EURUSD", tf, boundary, offset, boundary + offset, boundary + offset + rtt,
                    tuple(rows), error)


def data(*reads, context=()):
    result = obs.Data()
    result.reads["EURUSD", "MINUTE_5"] = sorted(reads, key=lambda r: r.sent)
    result.context["EURUSD", "MINUTE_5"] = list(context)
    return result


OLD, LAST = row(B - 2 * STEP), B - STEP


def settled_context(*rows, at=B + 9060):
    return obs.Read("EURUSD", "MINUTE_5", None, None, at, at + 1, tuple(rows))


SERIES = [row(B + STEP * i, close=1 + i / 100) for i in range(-6, 2)]  # Final prices.


def joined(distance):
    """A response whose timestamps carry the ask prices of the candle ``distance`` away."""
    return tuple(replay.with_ask_of(SERIES[i], SERIES[i + distance]) for i in range(1, 7))


class AssociationTests(unittest.TestCase):
    def reference(self, *reads):
        return obs.Reference(data(*reads, context=[settled_context(*SERIES)]), "EURUSD", "MINUTE_5")

    def test_shifted_responses_are_recognized_in_both_directions(self):
        reference = self.reference()
        self.assertEqual(reference.association(read(5, *joined(0))), obs.ALIGNED)
        self.assertEqual(reference.association(read(5, *joined(-1))), obs.OLDER)
        self.assertEqual(reference.association(read(5, *joined(1)[:-1])), obs.NEWER)

    def test_missing_final_ticks_of_the_newest_candle_are_not_a_shift(self):
        rows = [*SERIES[:5], row(B - STEP, 9.9)]
        self.assertEqual(self.reference().association(read(5, *rows)), obs.ALIGNED)

    def test_unexplained_or_unjudgeable_responses(self):
        rows = [SERIES[2], row(SERIES[3][0], 7), row(SERIES[4][0], 8), SERIES[5]]
        self.assertEqual(self.reference().association(read(5, *rows)), obs.MIXED)
        self.assertEqual(self.reference().association(read(5, SERIES[5])), obs.UNKNOWN)
        whole = tuple((SERIES[i][0], *SERIES[i - 1][1:]) for i in range(1, 7))  # Bid moved too.
        self.assertEqual(self.reference().association(read(5, *whole)), obs.MIXED)

    def test_reads_inside_the_transition_window_are_never_references(self):
        reference = self.reference(read(5, *joined(-1)), read(300 + 5, *joined(-1)))
        self.assertEqual(reference.rows[B - STEP], SERIES[5])
        alone = obs.Reference(data(read(5, *joined(-1))), "EURUSD", "MINUTE_5")
        self.assertEqual(alone.rows, {})

    def test_a_long_transition_cannot_become_the_reference(self):
        reads = [read(o, *joined(0)) for o in (60, 120)] + [read(300 + 40, *joined(-1))]
        reference = obs.Reference(data(*reads), "EURUSD", "MINUTE_5")
        self.assertEqual((reference.dropped, reference.revisions), (1, []))
        self.assertEqual(reference.rows[B - STEP], SERIES[5])

    def test_a_settled_candle_that_changes_later_is_reported_as_a_revision(self):
        data_ = data(read(60, OLD, row(LAST, 1.1)), context=[settled_context(OLD, row(LAST, 1.2))])
        reference = obs.Reference(data_, "EURUSD", "MINUTE_5")
        self.assertEqual([r[0] for r in reference.revisions], [LAST])
        self.assertEqual(reference.rows[LAST][8], 1.2)


class StabilizationTests(unittest.TestCase):
    def candle(self, *reads, context=(), final=None):
        context = list(context) + ([settled_context(OLD, final)] if final else [])
        return next(c for c in obs.candles_of(data(*reads, context=context), "EURUSD", "MINUTE_5")
                    if c.start == LAST)

    def test_revision_is_interval_censored_between_two_reads(self):
        candle = self.candle(read(2, OLD, row(LAST, 1.1)), read(5, OLD, row(LAST, 1.1)),
                             read(10, OLD, row(LAST, 1.2)), read(30, OLD, row(LAST, 1.2)))
        stable = obs.stabilization(candle)
        self.assertEqual((stable.lo, round(stable.hi, 3), stable.censored, stable.changes),
                         (5, 10.7, False, 1))
        self.assertEqual([obs.state(candle, s) for s in candle.own], ["stale", "stale", "final", "final"])

    def test_final_at_the_first_read_is_bounded_by_it(self):
        stable = obs.stabilization(self.candle(read(2, OLD, row(LAST)), read(30, OLD, row(LAST))))
        self.assertEqual((stable.lo, round(stable.hi, 3), stable.censored), (0, 2.7, False))

    def test_still_wrong_at_the_last_read_is_right_censored(self):
        stable = obs.stabilization(self.candle(read(2, OLD, row(LAST, 1.1)), read(285, OLD, row(LAST, 1.1)),
                                               final=row(LAST, 1.2)))
        self.assertEqual((stable.lo, stable.hi, stable.censored), (285, float("inf"), True))

    def test_a_read_at_the_next_boundary_belongs_to_that_transition(self):
        stable = obs.stabilization(self.candle(read(2, OLD, row(LAST)), read(60, OLD, row(LAST)),
                                               read(300, OLD, row(LAST, 1.1)), final=row(LAST)))
        self.assertEqual((stable.lo, stable.censored), (0, False))

    def test_late_publication_is_absence_not_a_revision(self):
        candle = self.candle(read(2, OLD), read(5, OLD, row(LAST)), read(30, OLD, row(LAST)))
        self.assertEqual([obs.state(candle, s) for s in candle.own], ["absent", "final", "final"])
        self.assertEqual(obs.stabilization(candle, causes=(obs.STALE,)).lo, 0)
        self.assertEqual(obs.stabilization(candle).lo, 2)

    def test_never_listed_candle_has_no_reference_or_stabilization(self):
        candle = self.candle(read(2, OLD), read(300, OLD))
        self.assertIsNone(candle.final)
        self.assertIsNone(obs.stabilization(candle))

    def test_shift_is_timed_separately_from_missing_ticks(self):
        stale = [*SERIES[:5], row(B - STEP, 9.9)]
        candle = self.candle(read(2, *stale), read(5, *joined(-1)), read(10, *joined(-1)),
                             read(30, *SERIES[:7]), context=[settled_context(*SERIES)])
        self.assertEqual([obs.state(candle, s) for s in candle.own],
                         ["stale", "shifted", "shifted", "final"])
        self.assertEqual(obs.stabilization(candle).lo, 10)
        self.assertEqual(obs.stabilization(candle, causes=(obs.STALE,)).lo, 2)

    def test_out_of_order_records_are_ordered_by_request_time(self):
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory) / "r"
            run.mkdir()
            lines = [{"k": "obs", "epic": "EURUSD", "tf": "MINUTE_5", "b": B, "off": off, "sent": B + off,
                      "done": B + off + 1, "rows": [OLD, row(LAST, close)]}
                     for off, close in ((30, 1.2), (2, 1.1), (60, 1.2))]
            (run / "observations.jsonl").write_text(
                "\n".join(map(json.dumps, lines)) + '\n{"k":"obs","ep')  # Torn last line.
            loaded = obs.load(["r"], Path(directory))
        candle = obs.candles_of(loaded, "EURUSD", "MINUTE_5")[0]
        self.assertEqual([s.lo for s in candle.sightings], [2, 30, 60])
        self.assertEqual(obs.stabilization(candle).lo, 2)

    def test_reads_at_later_boundaries_extend_the_reference_not_the_decision(self):
        later = read(30, row(LAST, 1.3), row(B), boundary=B + STEP)
        candle = self.candle(read(2, OLD, row(LAST, 1.1)), later, context=[settled_context(row(LAST, 1.3), row(B))])
        self.assertEqual([s.offset for s in candle.sightings], [2, None, None])
        self.assertEqual((len(candle.own), candle.reference_age, candle.final[8]), (1, 9060, 1.3))

    def test_a_read_sent_before_completion_and_errors_are_not_sightings(self):
        candle = self.candle(read(-1, OLD, row(LAST, 9.0)), read(2, error="http_429"),
                             read(30, OLD, row(LAST)))
        self.assertEqual(len(candle.sightings), 1)

    def test_reversion_is_detected(self):
        candle = self.candle(*(read(o, OLD, row(LAST, c)) for o, c in ((2, 1.1), (5, 1.2), (10, 1.1))))
        self.assertTrue(obs.reverted(candle))

    def test_quantile_is_an_observed_value_and_wilson_brackets(self):
        self.assertEqual(obs.quantile([1, 2, 3, 100], 0.5), 2)
        self.assertEqual(obs.quantile([1, 2, 3, 100], 0.95), 100)
        low, high = obs.wilson(0, 100)
        self.assertEqual(low, 0)
        self.assertAlmostEqual(high, 0.0370, 3)


class PolicyTests(unittest.TestCase):
    need = policies.Need("MINUTE_5")

    def reads(self, *closes, offsets=(5, 10, 15, 20)):
        return {o: read(o, OLD) if c is None else read(o, OLD, row(LAST, c)) for o, c in zip(offsets, closes)}

    def apply(self, policy, reads, need=None):
        return policies.apply(policy, reads, "EURUSD", need or self.need)

    def test_fixed_delay_uses_exactly_its_read(self):
        reads = self.reads(1.1, 1.2, 1.2, 1.2)
        self.assertIs(self.apply(policies.FixedDelay(5), reads).read, reads[5])
        outcome = self.apply(policies.FixedDelay(10), reads)
        self.assertEqual((outcome.read, outcome.requests, round(outcome.waited, 3)), (reads[10], 1, 10.7))

    def test_missing_candle_or_error_skips(self):
        self.assertIsNone(self.apply(policies.FixedDelay(5), self.reads(None)).read)
        self.assertIsNone(self.apply(policies.FixedDelay(5), {5: read(5, error="read_timeout")}).read)

    def test_unrecorded_read_makes_the_policy_unevaluable_not_failed(self):
        self.assertIsNone(self.apply(policies.FixedDelay(30), self.reads(1.1)))
        self.assertIsNone(self.apply(policies.Verified((5, 10)), self.reads(1.1)))

    def test_matching_reads_can_be_falsely_stable_and_the_deadline_skips(self):
        reads = self.reads(1.1, 1.1, 1.2, 1.2)
        outcome = self.apply(policies.Verified((5, 10, 15, 20)), reads)
        self.assertEqual((outcome.read, outcome.requests), (reads[10], 2))  # Later revised.
        three = self.apply(policies.Verified((5, 10, 15, 20), matches=3), reads)
        self.assertEqual((three.read, three.requests), (None, 4))  # Bounded: skip.

    def test_absence_and_errors_reset_the_streak(self):
        reads = self.reads(1.1, 1.1, 1.1, 1.1)
        reads[10] = read(10, error="http_429")
        self.assertIs(self.apply(policies.Verified((5, 10, 15, 20)), reads).read, reads[20])

    def test_history_check_rejects_a_stable_but_shifted_response(self):
        before = obs.Read("EURUSD", "MINUTE_5", B - STEP, 120, B - 180, B - 179, tuple(SERIES[:6]))
        need = policies.Need("MINUTE_5", trusted=policies.trusted_rows(before, "MINUTE_5", B))
        self.assertNotIn(B - STEP, need.trusted)  # Still forming before the boundary.
        reads = {5: read(5, *joined(-1)), 10: read(10, *joined(-1)), 15: read(15, *SERIES[:7]),
                 20: read(20, *SERIES[:7])}
        self.assertIs(self.apply(policies.Verified((5, 10, 15, 20)), reads, need).read, reads[10])
        checked = policies.Verified((5, 10, 15, 20), check=policies.HISTORY)
        self.assertIs(self.apply(checked, reads, need).read, reads[20])
        self.assertIsNone(self.apply(policies.FixedDelay(5, policies.HISTORY), reads, need).read)
        self.assertIs(self.apply(policies.FixedDelay(15, policies.HISTORY), reads, need).read, reads[15])
        self.assertIsNone(self.apply(checked, reads))  # Nothing trusted: not evaluable.

    def test_sides_check_rejects_a_shifted_response_from_that_response_alone(self):
        real, shifted = read(5, *joined(0)), read(5, *joined(-1))  # Rising: ask falls below bid.
        self.assertTrue(self.need.plausible(real))
        self.assertFalse(self.need.plausible(shifted))
        isolated = (SERIES[1], (SERIES[2][0], 1.0, 0.9, *SERIES[2][3:]), *SERIES[3:7])
        self.assertTrue(self.need.plausible(read(5, *isolated)))  # One bad candle never blocks.
        whole = policies.Need("MINUTE_5", window=lambda r: joined(-1))
        self.assertFalse(whole.plausible(real))  # Judged on the full response.
        policy = policies.Verified((5, 10), matches=1, check=policies.SIDES)
        reads = {5: shifted, 10: read(10, *joined(0))}
        self.assertIs(self.apply(policy, reads).read, reads[10])

    def test_complete_check_needs_the_next_candle_and_matching_sides(self):
        stale = read(5, *SERIES[:5], row(LAST, 9.9))  # Stable, unshifted, final ticks missing.
        shifted, good = read(15, *joined(-1), row(B)), read(20, *SERIES[:7])
        reads = {5: stale, 10: read(10, *stale.rows), 15: shifted, 20: good}
        policy = lambda check: policies.Verified((5, 10, 15, 20), matches=1, check=check)  # noqa: E731
        accepted = {check: self.apply(policy(check), reads).read
                    for check in (policies.SIDES, policies.FORMING, policies.COMPLETE)}
        self.assertEqual(accepted, {policies.SIDES: stale, policies.FORMING: shifted,
                                    policies.COMPLETE: good})
        before = obs.Read("EURUSD", "MINUTE_5", B - STEP, 120, B - 180, B - 179, tuple(SERIES[:6]))
        need = policies.Need("MINUTE_5", trusted=policies.trusted_rows(before, "MINUTE_5", B))
        kept = policy(policies.COMPLETE_HISTORY)
        self.assertIs(self.apply(kept, reads, need).read, good)
        self.assertIsNone(self.apply(kept, reads))  # Nothing trusted: not evaluable.
        quiet = {o: read(o, *stale.rows) for o in (5, 10, 15, 20)}
        outcome = self.apply(policy(policies.COMPLETE), quiet)  # No next candle: bounded skip.
        self.assertEqual((outcome.read, outcome.requests), (None, 4))

    def test_wide_check_sees_a_shift_that_a_short_window_hides(self):
        short = read(5, OLD, row(LAST), row(B))  # Listed the next candle, nothing crossed.
        long = policies.Need("MINUTE_5", window=lambda r: r.rows, wide=lambda r: joined(-1))
        policy = lambda check: policies.Verified((5,), matches=1, check=check)  # noqa: E731
        self.assertIs(self.apply(policy(policies.COMPLETE), {5: short}, long).read, short)
        self.assertIsNone(self.apply(policy(policies.COMPLETE_WIDE), {5: short}, long).read)
        self.assertIsNone(self.apply(policy(policies.SIDES_WIDE), {5: short}, long).read)

    def test_trusted_rows_never_come_from_a_read_at_or_after_the_boundary(self):
        late = obs.Read("EURUSD", "MINUTE_5", B - STEP, 300, B - 0.5, B + 0.2, tuple(SERIES[:6]))
        self.assertEqual(policies.trusted_rows(late, "MINUTE_5", B), {})

    def test_opening_need_waits_for_the_new_candle(self):
        need = policies.Need("MINUTE_5", policies.OPENING)
        reads = {5: read(5, OLD, row(LAST)), 10: read(10, row(LAST), row(B, open_=3.0))}
        self.assertIs(self.apply(policies.FixedDelay(5), reads, need).read, reads[5])  # As online.
        self.assertIs(self.apply(policies.Verified((5, 10), matches=1), reads, need).read, reads[10])

    def test_no_look_ahead(self):
        """A policy must not pull a read later than its decision."""
        for policy, pulls in ((policies.FixedDelay(5), 1), (policies.Verified((5, 10, 15, 20)), 2)):
            pulled = []

            def supply():
                for item in self.reads(1.1, 1.1, 1.2, 1.2).values():
                    pulled.append(item)
                    yield item
            outcome = policies.decide(policy, [supply()], [self.need])
            self.assertEqual(len(pulled), pulls)
            self.assertIs(outcome.read, pulled[-1])

    def test_adaptive_delay_resolves_per_series_then_timeframe_then_default(self):
        policy = policies.AdaptiveDelay(((("EURUSD", "HOUR"), 30), ("HOUR", 20)), 5)
        self.assertEqual([policy.for_series(*s).offset for s in (
            ("EURUSD", "HOUR"), ("GOLD", "HOUR"), ("GOLD", "MINUTE_5"))], [30, 20, 5])


class StudyTests(unittest.TestCase):
    def test_compared_policies_use_only_recorded_offsets(self):
        for offsets in ((5, 10, 15, 20, 25, 30), study.DECISION_OFFSETS):
            found = [p for _, p in analyze.candidates(offsets)]
            self.assertEqual(len({p.name for p in found}), len(found))
            listed = [p for p in found if not isinstance(p, policies.AdaptiveDelay)]
            self.assertLessEqual({o for p in listed for o in p.offsets}, set(offsets))
            self.assertEqual(sum(isinstance(p, policies.FixedDelay) for p in found), len(offsets))
            self.assertLessEqual({p.name for p in analyze.CANDIDATES}, {p.name for p in found})

    def test_integrity_counts_each_check_by_what_the_response_was(self):
        stale = [*SERIES[:5], row(LAST, 9.9)]
        result = study.Study(data(read(5, *stale), read(10, *joined(-1)), read(30, *SERIES[:7]),
                                  context=[settled_context(*SERIES)]))
        table = {x["response"]: x for x in result.integrity()}
        self.assertEqual({k: (x["reads"], x["next_candle_listed"], x["sides_flagged_recorded"])
                          for k, x in table.items()},
                         {"stale": (1, 0, 0), "shifted": (1, int(joined(-1)[-1][0] >= B), 1),
                          "final": (1, 1, 0)})


    def test_only_changes_after_stabilization_count_as_late_revisions(self):
        def late(first, *more):
            result = study.Study(data(read(first, OLD, row(LAST, 1.1)), *more,
                                      context=[settled_context(OLD, row(LAST, 1.2))]))
            return next(result.candle_summary())["revised_after_120s"]
        self.assertEqual(late(60), 0)  # Still stabilizing.
        self.assertEqual(late(150), 1)
        self.assertEqual(late(340), 1)  # Read only after the next boundary: still summarized.

    def test_shift_direction_is_tabulated_with_the_listing_of_the_next_candle(self):
        result = study.Study(data(read(5, *joined(1)[:-1]), read(10, *joined(-1), row(B)),
                                  context=[settled_context(*SERIES)]))
        self.assertEqual({x["ask_prices"]: (x["next_candle_listed"], x["next_candle_not_listed"])
                          for x in result.associations()},
                         {obs.NEWER: (0, 1), obs.OLDER: (1, 0)})

    def test_longer_reference_candles_are_compared_with_their_parts(self):
        half = B - 1800
        parts = [row(half + 300 * i, close=1 + i / 10, open_=1 + i / 10) for i in range(6)]
        for close, expected in ((1.5, (1, 0)), (1.4, (0, 1))):
            loaded = data(read(60, *parts))
            loaded.reads["EURUSD", "MINUTE_30"] = [
                obs.Read("EURUSD", "MINUTE_30", B, 60, B + 60, B + 61, (row(half, close=close),))]
            found, = study.Study(loaded).consistency()
            self.assertEqual((found["equal"], found["different"]), expected)

    def test_a_policy_with_unrecorded_reads_does_not_remove_the_boundary_for_others(self):
        history = [row(B - STEP * i, close=2 - i / 1000) for i in range(60, -2, -1)]
        result = study.Study(data(read(10, *history[-8:-1]), read(30, *history[-8:-1]),
                                  context=[settled_context(*history)]))
        strategy = replay.Strategy("hma@MINUTE_5", "hma", ("MINUTE_5",), False)
        five, ten = (("fixed_5s", study.SINGLE), ("fixed_10s", study.SINGLE))
        (record,) = result.decisions(strategy, "EURUSD", [policies.FixedDelay(5), policies.FixedDelay(10)])
        self.assertEqual((set(record["policies"]), record["unevaluable"]), ({ten}, {five: "read_not_recorded"}))
        self.assertIsNone(study.evaluate(strategy, [record], five))
        measured = study.evaluate(strategy, [record], ten)
        self.assertEqual((measured["decisions"], measured["latest_candle_discrepancies"],
                          measured["input_discrepancies"]), (1, 0, 0))
        table = {x["policy"]: x for x in result.timeframe_policies(
            lambda offsets: [("A_fixed", policies.FixedDelay(o)) for o in (5, 10)], {"all": lambda b: True})}
        self.assertEqual({k: (x["decisions"], x["latest_candle_discrepancies"]) for k, x in table.items()},
                         {"fixed_10s": (1, 0)})


class ReplayTests(unittest.TestCase):
    def setUp(self):
        logger = logging.getLogger("trading_bot.utils.candles")
        logger.disabled = True
        self.addCleanup(setattr, logger, "disabled", False)

    def strategy(self, name):
        return next(s for s in replay.STRATEGIES if s.name == name)

    def history(self, step, count, boundary=B, slope=0.001):
        return replay.History([row(boundary - step * i, close=2 - slope * i, open_=2 - slope * i)
                               for i in range(count, -1, -1)])

    def test_strategies_use_the_online_defaults(self):
        self.assertEqual([s.inputs for s in replay.STRATEGIES if s.default], [
            ("MINUTE_30",), ("MINUTE_5",), ("MINUTE_30", "HOUR_4"), ("MINUTE",), ("MINUTE",)])

    def test_signals_equal_the_shared_rules_on_completed_candles(self):
        strategy, history = self.strategy("ema-hma"), self.history(300, 260)
        api = replay.reference(history, B, replay.needed(strategy, "MINUTE_5"), include_forming=False)
        closes = [r[8] for r in history.rows if r[0] + 300 <= B]
        self.assertEqual(replay.signal(strategy, [api], B), signals.ema_hma_signals(closes, 200, 20, 16))
        multiple = self.strategy("multiple-hma")
        half, four = self.history(1800, 80), self.history(14400, 230)
        apis = [replay.reference(h, B, replay.needed(multiple, t), include_forming=False)
                for h, t in ((half, "MINUTE_30"), (four, "HOUR_4"))]
        expected = signals.multiple_hma_signals([r[8] for r in four.rows[:-1]],
                                                [r[8] for r in half.rows[:-1]], 20)
        self.assertEqual(replay.signal(multiple, apis, B), expected)

    def test_recorded_rows_replace_the_newest_candles_only(self):
        history = self.history(1800, 60)
        stale = read(5, row(B - 3600, 1.998), row(B - 1800, 0.5), tf="MINUTE_30")
        rows = replay.served(stale, history, 48).rows
        self.assertEqual([r[0] for r in rows], sorted({r[0] for r in rows}))
        self.assertEqual(rows[-1][8], 0.5)
        hma = self.strategy("hma")
        settled = replay.signal(hma, [replay.reference(history, B, 48, include_forming=False)], B)
        self.assertEqual((settled, replay.signal(hma, [replay.Served(rows)], B)), ("BUY", "SELL"))

    def test_a_shifted_response_shifts_the_older_asks_too(self):
        history = self.history(1800, 60)
        rows = history.rows
        late = read(5, *(replay.with_ask_of(rows[-k], rows[-k - 1]) for k in (3, 2)), tf="MINUTE_30")
        served = replay.served(late, history, 48, obs.OLDER).rows
        self.assertEqual([r[0] for r in served], [r[0] for r in rows[-50:-1]])
        self.assertEqual([r[8] for r in served], [r[8] for r in rows[-51:-2]])
        self.assertEqual([r[7] for r in served], [r[7] for r in rows[-50:-1]])

    def test_missing_expected_candle_skips_and_keeps_the_position(self):
        hma = self.strategy("hma")
        api = replay.Served(self.history(1800, 60).before(B - 1800, 48))
        self.assertIsNone(replay.signal(hma, [api], B))
        position = replay.Position(hma)
        self.assertEqual(position.step("BUY"), "BUY")
        self.assertEqual(position.step(None), "BUY")
        self.assertIsNone(position.step("SELL"))

    def test_open_price_strategies_use_the_newest_listed_open(self):
        sma = self.strategy("sma")
        history = self.history(60, 40)
        with_forming = replay.signal(sma, [replay.reference(history, B, 21, include_forming=True)], B)
        without = replay.signal(sma, [replay.reference(history, B, 21, include_forming=False)], B)
        self.assertEqual(with_forming[-1], 2)
        self.assertEqual(without, [r[2] for r in history.rows[-22:-1]])

    def test_position_rules(self):
        agreement = replay.Position(self.strategy("ema-hma"))
        self.assertEqual([agreement.step(v) for v in (("BUY", "SELL"), ("BUY", "BUY"), ("SELL", "SELL"),
                                                     ("SELL", "BUY"))], [None, "BUY", "BUY", None])
        sma = replay.Position(self.strategy("sma"))
        up, down = list(range(1, 22)), list(range(21, 0, -1))
        self.assertEqual([sma.step(v) for v in (up, [1] * 21, down)], ["BUY", "BUY", "SELL"])

    def test_path_comparison(self):
        def compare(candidate, reference):
            result = replay.compare_paths(range(len(reference)), candidate, reference)
            return {k: v for k, v in result.items() if v and k != "boundaries"}
        b, s, f = "BUY", "SELL", None
        self.assertEqual(compare([f, b, b, f], [f, b, b, f]), {"entries": 1, "exits": 1})
        self.assertEqual(compare([f, f, b, f], [f, b, b, f]),
                         {"position_differs": 1, "entries": 1, "entries_delayed": 1, "exits": 1})
        self.assertEqual(compare([f, f, f], [f, b, f]),
                         {"position_differs": 1, "entries": 1, "entries_missed": 1, "exits": 1})
        self.assertEqual(compare([b, f, b], [b, b, b]),
                         {"position_differs": 1, "entries": 1, "exits_unintended": 1})
        self.assertEqual(compare([b, b, f], [b, f, f]),
                         {"position_differs": 1, "entries": 1, "exits": 1, "exits_delayed": 1})
        self.assertEqual(compare([f, b, f], [f, f, f]), {"position_differs": 1, "entries_unintended": 1})
        self.assertEqual(compare([b, b, s], [b, s, s]),
                         {"position_differs": 1, "entries": 2, "entries_delayed": 1, "exits": 1,
                          "exits_delayed": 1, "reversals": 1, "reversals_differ": 1})


if __name__ == "__main__":
    unittest.main()
