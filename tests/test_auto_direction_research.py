"""Offline causality, direction, archive quality and cost regressions for Issue #24."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from math import sin
import unittest

from trading_bot.backtesting.auto_direction import (
    NEUTRAL, DirectionStrategy, Trend, combined_trend, filtered_target,
    hma_closes, prepare_frame, rolling_signals, trend_signals,
)
from trading_bot.backtesting.engine import RESEARCH_WINDOW
from trading_bot.backtesting.models import Candle, DataError, OHLC
from trading_bot.backtesting.strategy import HmaStrategy
from trading_bot.backtesting.study_engine import CostCase, simulate_window
from trading_bot.strategies.indicators import hma_signal
from trading_bot.strategies.signals import agreement_target
from trading_bot.backtesting.timeframes import duration

MONDAY = datetime(2025, 1, 6, tzinfo=timezone.utc)


def bar(stamp, price="1.10", *, timeframe="MINUTE_30", observations=30, spread=False):
    bid = OHLC(price, price, price, price)
    ask_px = bid.close + Decimal("0.0002")
    ask = OHLC(ask_px, ask_px, ask_px, ask_px)
    return Candle(stamp, ask if spread else bid, "EURUSD", timeframe, "dukascopy",
                  bid if spread else None, ask if spread else None, observations=observations)


def samples(count, start=MONDAY):
    return tuple(bar(start + n * timedelta(minutes=30), 1.1 + sin(n / 3) / 100)
                 for n in range(count))


class DirectionTests(unittest.TestCase):
    def test_strict_targets_across_current_positions(self):
        for position in (None, "BUY", "SELL"):
            for primary, trend, expected in (
                ("BUY", "BUY", "BUY"), ("SELL", "SELL", "SELL"),
                ("BUY", "SELL", None), ("SELL", "BUY", None),
                (NEUTRAL, "BUY", None), ("BUY", NEUTRAL, None),
            ):
                with self.subTest(primary=primary, trend=trend, position=position):
                    self.assertEqual(filtered_target(primary, trend, position, policy="strict"),
                                     expected)

    def test_entry_only_holds_on_trend_reversal_and_exits_on_primary_reversal(self):
        for side, opposite in (("BUY", "SELL"), ("SELL", "BUY")):
            with self.subTest(side=side):
                self.assertEqual(filtered_target(side, opposite, side, policy="entry_only"), side)
                self.assertEqual(filtered_target(side, NEUTRAL, side, policy="entry_only"), side)
                self.assertIsNone(filtered_target(side, opposite, None, policy="entry_only"))
                self.assertIsNone(filtered_target(opposite, side, side, policy="entry_only"))
                self.assertEqual(filtered_target(opposite, opposite, side, policy="entry_only"),
                                 opposite)

    def test_unavailable_input_holds_in_both_policies(self):
        for policy in ("strict", "entry_only"):
            for side in (None, "BUY", "SELL"):
                for missing in (None, "malformed", float("nan")):
                    with self.subTest(policy=policy, side=side, missing=missing):
                        self.assertEqual(filtered_target("SELL", missing, side, policy=policy), side)
                        self.assertEqual(filtered_target(missing, "SELL", side, policy=policy), side)

    def test_consensus_distinguishes_disagreement_neutral_and_absence(self):
        self.assertEqual(combined_trend(("BUY", "BUY")), "BUY")
        self.assertEqual(combined_trend(("SELL", "SELL")), "SELL")
        self.assertEqual(combined_trend(("BUY", "SELL")), NEUTRAL)
        self.assertEqual(combined_trend((NEUTRAL, "SELL")), NEUTRAL)
        self.assertEqual(combined_trend((NEUTRAL, NEUTRAL)), NEUTRAL)
        self.assertIsNone(combined_trend(("BUY", None)))
        self.assertIsNone(combined_trend(("SELL", "invalid", "BUY")))
        self.assertIsNone(combined_trend(()))

    def test_existing_agreement_holds_if_both_reverse(self):
        for old, new in (("BUY", "SELL"), ("SELL", "BUY")):
            self.assertEqual(agreement_target(new, new, old), old)
            self.assertEqual(filtered_target(new, new, old, policy="strict"), new)
            self.assertIsNone(agreement_target(old, new, old))

    def test_manual_hma_modes_match_the_existing_adapter(self):
        candles = samples(130)
        for period in (2, 12, 16, 20, 27):
            values = rolling_signals(candles, period * 3,
                                     lambda p: hma_closes(p, period))
            for side in ("BUY", "SELL"):
                strategy = DirectionStrategy("manual HMA", values, policy=side)
                native = HmaStrategy(period, side)
                for i in range(native.warmup, len(candles) + 1):
                    history = candles[i - native.warmup:i]
                    self.assertEqual(strategy.target(history, None), native.target(history))
        self.assertEqual(hma_signal([1.1] * 48, 16), "SELL")
        self.assertEqual(hma_closes([1.1] * 48, 16, neutral=True), NEUTRAL)


class CandleAvailabilityTests(unittest.TestCase):
    def test_rejects_malformed_prices_and_misaligned_timestamps(self):
        with self.assertRaises(DataError):
            bar(MONDAY + timedelta(minutes=7))
        with self.assertRaises(DataError):
            OHLC(1, 1, 2, 1)
        with self.assertRaises(ValueError):
            OHLC(1, float("nan"), 1, 1)

    def test_no_partial_aggregate_or_unfinished_bucket_in_trend_history(self):
        rows = list(samples(31))
        rows[19] = replace(rows[19], observations=29)
        frame = prepare_frame(rows, "HOUR_4", end=MONDAY + timedelta(hours=15, minutes=30))
        self.assertEqual([c.timestamp.hour for c in frame.observed], [0, 4, 8])
        self.assertEqual([c.timestamp.hour for c in frame.complete], [0, 4])
        self.assertEqual(frame.observed[-1].open_time.hour, 8)

    def test_missing_source_slot_cannot_be_replaced_by_later_slot(self):
        rows = samples(16)
        frame = prepare_frame(rows[:3] + rows[4:], "HOUR_4", end=rows[-1].end)
        self.assertEqual([c.timestamp.hour for c in frame.complete], [4])

    def test_scheduled_weekend_edge_only_requires_open_session(self):
        sunday = datetime(2025, 1, 5, 22, tzinfo=timezone.utc)
        candles = samples(4, sunday)
        frame = prepare_frame(candles, "HOUR_4", end=MONDAY)
        self.assertEqual(len(frame.complete), 1)
        self.assertEqual(frame.complete[0].open_time, sunday)
        self.assertIsNone(Trend("HOUR_4", {}).at(MONDAY))
        self.assertEqual(Trend("HOUR_4", {MONDAY: "BUY"}).at(MONDAY), "BUY")

    def test_trend_uses_expected_boundary_and_does_not_forward_fill_gaps(self):
        stamps = [MONDAY.replace(hour=h) for h in (8, 12, 13, 14, 15, 16)]
        _, noon, one, two, three, four = stamps
        until = two + timedelta(minutes=30)
        self.assertEqual(Trend("HOUR", {one: "BUY", three: "BUY", two: "SELL"}).at(until), "SELL")
        self.assertEqual(Trend("HOUR_4", {noon: "BUY", four: "SELL"}).at(until), "BUY")
        self.assertIsNone(Trend("HOUR_4", {stamps[0]: "BUY", four: "SELL"}).at(until))

    def test_publication_delay_only_advances_on_availability(self):
        one, two = MONDAY.replace(hour=13), MONDAY.replace(hour=14)
        values = {one: "BUY", two: "SELL"}
        immediate = Trend("HOUR", values)
        delay = Trend("HOUR", values, timedelta(seconds=60))
        self.assertEqual(immediate.at(two), "SELL")
        self.assertEqual(delay.at(two), "BUY")
        self.assertEqual(delay.at(two + timedelta(seconds=59)), "BUY")
        self.assertEqual(delay.at(two + timedelta(seconds=60)), "SELL")
        self.assertEqual(delay.at(two + timedelta(minutes=30)), "SELL")
        with self.assertRaises(ValueError):
            Trend("HOUR", values, timedelta(seconds=-1))

    def test_warmup_and_future_mutations_do_not_change_past_decisions_or_fills(self):
        candles = samples(208)
        cutoff = candles[155].end

        def simulate(rows):
            finished = prepare_frame(rows, "HOUR", end=rows[-1].end)
            higher = trend_signals(finished.complete, "hma", 4)
            self.assertEqual(min(higher), MONDAY + 12 * duration("HOUR"))
            trigger = rolling_signals(rows, 12, lambda p: hma_closes(p, 4))
            strategy = DirectionStrategy("fixture", trigger, policy="strict",
                                         trends=(Trend("HOUR", higher, timedelta(seconds=60)),))
            return simulate_window(rows, strategy, CostCase("base"), MONDAY, rows[-1].end)[0]

        original = simulate(candles)
        changed = simulate(tuple(
            c if c.timestamp < cutoff else bar(c.timestamp, price="1.50000") for c in candles
        ))
        decisions = lambda res: [d for d in res.decisions if d["timestamp"] <= cutoff]
        fills = lambda res: [e for e in res.ledger.events if e["timestamp"] < cutoff]
        self.assertTrue(fills(original))
        self.assertEqual(decisions(original), decisions(changed))
        self.assertEqual(fills(original), fills(changed))


class ResearchExecutionTests(unittest.TestCase):
    def test_stale_pending_reversal_is_discarded_at_an_unexpected_primary_gap(self):
        candles = samples(5)
        rows = candles[:2] + candles[3:]
        targets = {candles[0].end: "BUY", candles[1].end: "SELL"}
        strategy = DirectionStrategy("fixture", targets, policy="direct")
        result, _ = simulate_window(
            rows, strategy, CostCase("base"), MONDAY, candles[-1].end,
            policy=replace(RESEARCH_WINDOW, discard_pending_on_active_gap=True),
        )
        self.assertEqual([t["direction"] for t in result.trade_records], ["BUY"])
        self.assertEqual(result.cancelled_gap_entries, 1)

    def test_spread_slippage_and_rollover_reconcile_on_long_and_short(self):
        start = MONDAY.replace(hour=20)
        for side in ("BUY", "SELL"):
            with self.subTest(side=side):
                candles = tuple(bar(start + timedelta(minutes=30 * i), spread=True)
                                for i in range(7))
                targets = {c.end: side for c in candles}
                strategy = DirectionStrategy("fixture", targets, policy="direct")
                case = CostCase("base", financing_rate=Decimal(".05"))
                result, stats = simulate_window(candles, strategy, case, start, candles[-1].end)
                trade, = result.trade_records
                self.assertEqual(trade["direction"], side)
                self.assertEqual(trade["spread_cost"], Decimal(".02"))
                self.assertEqual(trade["slippage_cost"], Decimal(".002"))
                self.assertGreater(trade["financing_cost"], 0)
                self.assertEqual(trade["commission_cost"], 0)
                self.assertEqual(trade["midpoint_gross_pnl"], 0)
                self.assertAlmostEqual(stats["net_pnl"], -trade["total_cost"], places=20)
                self.assertEqual(trade["entry_timestamp"], candles[1].open_time)


if __name__ == "__main__":
    unittest.main()
