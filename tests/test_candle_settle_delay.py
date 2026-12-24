"""Opt-in candle settle delay of the shared execution (issue #17).

Capital.com can serve a just-completed candle without its final ticks for seconds
after its boundary. With ``--candle-settle-delay`` (and ``--hourly-candle-settle-delay``
when an HOUR or longer candle completes) a decision waits once before its reads.

Offline only: the fake DEMO broker, deterministic clock and real engine of
``test_single_position_execution``, and the candle fixtures of
``test_completed_candle_signals``.
"""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
import io
import signal
import unittest
from unittest.mock import patch

import isolated_state  # noqa: F401 (temporary default management store)

from test_completed_candle_signals import build as build_strategy, floor, rows
from test_single_position_execution import BOUNDARY, Broker, Harness, arguments
from trading_bot.api.network_errors import TradingUnavailable
from trading_bot.config import strategy_defaults
from trading_bot.config.trading_config import (
    add_execution_arguments, add_trading_arguments, check_execution_arguments,
)
from trading_bot.execution.single_position import (
    BUY, FLAT, HOLD, SELL, SinglePositionExecution, SinglePositionStrategy,
)
from trading_bot.strategies import ema_hma, hma, moving_average, multiple_hma, sma
from trading_bot.utils.network_recovery import ShutdownRequested

HALF_HOUR = timedelta(minutes=30)
# 22:00 UTC completes MINUTE_30 and HOUR (not HOUR_2 or HOUR_4); 22:30 only MINUTE_30.
HOUR_BOUNDARY, HALF_BOUNDARY = BOUNDARY, BOUNDARY + HALF_HOUR
EVEN_HOUR = BOUNDARY + timedelta(hours=2)  # 00:00 UTC: completes HOUR, HOUR_2 and HOUR_4.


class SettleHarness(Harness):
    """The engine with declared candle timeframes; records when each read happens."""

    def __init__(self, case, signals, *, timeframes=("MINUTE_30",), schedule=(0, 30),
                 sleep=None, **options):
        options.setdefault("boundaries", [BOUNDARY + i * HALF_HOUR for i in range(len(signals))])
        super().__init__(case, signals, **options)
        self.timeframes, self.schedule, self.sleep = timeframes, list(schedule), sleep
        self.read_at = []  # Seconds after the boundary of each signal read.
        self.calls_at = []  # (broker method, seconds after the current boundary).

    def signal(self, api, boundary):
        self.read_at.append((self.clock.now - boundary).total_seconds())
        return super().signal(api, boundary)

    def build(self, *extra):
        self.waits = []
        self.args = arguments(*self.flags, *extra)
        strategy = SinglePositionStrategy(
            key="test", symbol="EURUSD", size=100, schedule=self.schedule, signal=self.signal,
            target=self.target_of, probes=(("MINUTE_30", 48),), days=self.days,
            candle_timeframes=self.timeframes)
        execution = SinglePositionExecution(strategy, self.args, connect=self.connect,
                                            wait=self.wait)
        if self.sleep is not None:
            execution._sleep = lambda seconds: self.sleep(self, seconds)
        boundaries = self.boundaries

        def record(name):
            current = boundaries[len(self.waits) - 1] if self.waits else None
            if current is not None:
                self.calls_at.append((name, (self.clock.now - current).total_seconds()))

        self.broker.hook = record
        return execution


class DefaultTimingTests(unittest.TestCase):
    def test_the_default_keeps_the_original_timing(self):
        self.assertEqual(strategy_defaults.CANDLE_SETTLE_DELAY, 0.0)
        self.assertIsNone(strategy_defaults.HOURLY_CANDLE_SETTLE_DELAY)
        args = arguments()
        self.assertEqual((args.candle_settle_delay, args.hourly_candle_settle_delay), (0.0, None))
        run = SettleHarness(self, [HOLD, HOLD], timeframes=("MINUTE_30", "HOUR_4"))
        run.run()
        # Read when the scheduler returns, two seconds after the boundary, as before.
        self.assertEqual(run.read_at, [2.0, 2.0])
        self.assertNotIn("Candle settle delay", run.output)


class SettledValueTests(unittest.TestCase):
    @staticmethod
    def publishing(run):
        """The broker serves the unsettled close until +20 s, then the final one."""
        def signal(api, boundary):
            run.read_at.append((run.clock.now - boundary).total_seconds())
            run.decisions += 1
            return BUY if run.read_at[-1] < 20 else SELL
        run.signal = signal
        return run

    def test_decisions_use_the_settled_value(self):
        early = self.publishing(SettleHarness(self, [None]))
        early.run()
        self.assertEqual(early.orders, [("open", BUY)])  # Today: decided on unsettled data.
        settled = self.publishing(SettleHarness(self, [None]))
        settled.run("--candle-settle-delay", "30")
        self.assertEqual(settled.read_at, [30.0])
        self.assertEqual(settled.orders, [("open", SELL)])
        self.assertIn("Candle settle delay: reading candles at boundary +30 s (waiting 28.0 s)",
                      settled.output)

    def test_the_real_hma_rule_decides_on_the_settled_candle(self):
        """The broker's candle data itself changes; hma's own signal and target decide."""
        class Publishing(Broker):
            def getHistoricalPrices(self, symbol, timeframe, count):
                self._call("getHistoricalPrices")
                history = rows(timeframe, floor(BOUNDARY, timeframe), count)
                completed = history["prices"][-2]["closePrice"]  # [-1] is still forming.
                previous = history["prices"][-3]["closePrice"]["ask"]
                settled = self.clock.now >= BOUNDARY + timedelta(seconds=20)
                # Unsettled: a final tick is missing and the close is far lower.
                completed["ask"] = previous + 0.5 if settled else previous - 5
                return history, 200

        strategy = build_strategy(hma)  # Defaults: MINUTE_30, direction BUY.

        def decide(*flags):
            run = SettleHarness(self, [None], broker=Publishing(None),
                                timeframes=strategy.candle_timeframes,
                                schedule=strategy.schedule, target=strategy.target)
            run.signal = lambda api, boundary: strategy.signal(api, boundary)
            run.run(*flags)
            return run

        early = decide()
        self.assertEqual([value for value, _ in early.seen], ["SELL"])  # HMA slope down.
        self.assertEqual(early.orders, [])  # Target FLAT: no entry.
        settled = decide("--candle-settle-delay", "30")
        self.assertEqual([value for value, _ in settled.seen], ["BUY"])
        self.assertEqual(settled.orders, [("open", "BUY")])

    def test_session_and_positions_are_read_after_the_wait(self):
        run = SettleHarness(self, [BUY])
        run.run("--candle-settle-delay", "30")
        self.assertEqual(run.orders, [("open", BUY)])
        for name in ("prepare_trading_cycle", "getAllPositionsList", "open"):
            with self.subTest(name=name):
                self.assertGreaterEqual(dict(run.calls_at)[name], 30.0)

    def test_one_wait_per_decision(self):
        sleeps = []

        def sleep(run, seconds):
            sleeps.append(seconds)
            run.clock.advance(seconds)

        run = SettleHarness(self, [HOLD, HOLD, HOLD], sleep=sleep)
        run.run("--candle-settle-delay", "30")
        self.assertEqual(sleeps, [28.0, 28.0, 28.0])
        self.assertEqual(run.read_at, [30.0, 30.0, 30.0])

    def test_a_late_start_does_not_wait_again(self):
        def late(run, index):
            run.clock.advance(40)  # The cycle starts 42 s after its boundary.

        run = SettleHarness(self, [HOLD], on_boundary=late,
                            sleep=lambda run, seconds: self.fail("no wait expected"))
        run.run("--candle-settle-delay", "30")
        self.assertEqual(run.read_at, [42.0])


class TimeframeTests(unittest.TestCase):
    def delays(self, timeframes, boundaries, *flags, schedule=(0, 30)):
        run = SettleHarness(self, [HOLD] * len(boundaries), timeframes=timeframes,
                            schedule=schedule, boundaries=boundaries)
        run.run(*flags)
        return run.read_at

    def test_the_hourly_delay_applies_when_an_hour_or_longer_candle_completes(self):
        flags = ("--candle-settle-delay", "30", "--hourly-candle-settle-delay", "75")
        # multiple-hma defaults: the shared hourly read for both inputs only when HOUR_4
        # completes; MINUTE_30 alone uses the ordinary delay.
        self.assertEqual(
            self.delays(("HOUR_4", "MINUTE_30"), [EVEN_HOUR, EVEN_HOUR + HALF_HOUR,
                                                  EVEN_HOUR + timedelta(hours=1)],
                        *flags), [75.0, 30.0, 30.0])
        self.assertEqual(self.delays(("HOUR",), [HOUR_BOUNDARY], *flags), [75.0])
        # Synthetic HOUR_2 completes only at even hours.
        self.assertEqual(self.delays(("HOUR_2",), [EVEN_HOUR, EVEN_HOUR + timedelta(hours=1)],
                                     *flags), [75.0, 2.0])

    def test_no_wait_where_no_candle_of_the_strategy_completes(self):
        flags = ("--candle-settle-delay", "30")
        # An HOUR strategy polled every 30 minutes: at :30 its newest candle is settled.
        self.assertEqual(self.delays(("HOUR",), [HOUR_BOUNDARY, HALF_BOUNDARY], *flags),
                         [30.0, 2.0])
        # Without declared timeframes the ordinary delay applies at every boundary.
        self.assertEqual(self.delays((), [HOUR_BOUNDARY, HALF_BOUNDARY], *flags), [30.0, 30.0])

    def test_a_smaller_or_zero_hourly_delay_is_honored(self):
        # Review finding P2: an explicit hourly delay replaces the ordinary one for HOUR or
        # longer inputs, also when it is smaller or 0.
        for hourly, expected in (("10", [10.0]), ("0", [2.0])):
            with self.subTest(hourly=hourly):
                self.assertEqual(
                    self.delays(("HOUR",), [HOUR_BOUNDARY], "--candle-settle-delay", "30",
                                "--hourly-candle-settle-delay", hourly), expected)
        # A sub-hour input completing at the same boundary still needs the ordinary delay:
        # the decision reads every input once, after the longest delay one of them needs.
        for hourly in ("10", "0"):
            with self.subTest(mixed=hourly):
                self.assertEqual(
                    self.delays(("HOUR_4", "MINUTE_30"), [EVEN_HOUR, EVEN_HOUR + HALF_HOUR],
                                "--candle-settle-delay", "30",
                                "--hourly-candle-settle-delay", hourly), [30.0, 30.0])

    def test_the_hourly_delay_defaults_to_the_ordinary_one(self):
        self.assertEqual(self.delays(("HOUR",), [HOUR_BOUNDARY], "--candle-settle-delay", "30"),
                         [30.0])
        self.assertEqual(self.delays(("HOUR",), [HOUR_BOUNDARY],
                                     "--hourly-candle-settle-delay", "75"), [75.0])
        self.assertEqual(self.delays(("MINUTE_30",), [HOUR_BOUNDARY],
                                     "--hourly-candle-settle-delay", "75"), [2.0])

    def test_unknown_timeframes_are_refused(self):
        with self.assertRaises(ValueError):
            SinglePositionStrategy("x", "EURUSD", 100, [0], lambda *a: None, lambda *a: HOLD,
                                   candle_timeframes=("WEEK",))


class DeadlineTests(unittest.TestCase):
    def test_a_cycle_that_becomes_stale_while_waiting_reads_and_sends_nothing(self):
        def oversleep(run, seconds):
            run.clock.advance(seconds + 20)  # For example a suspended host.

        run = SettleHarness(self, [BUY], sleep=oversleep)
        run.run("--candle-settle-delay", "30", "--max-signal-delay", "40")
        self.assertEqual(run.decisions, 0)
        self.assertEqual(run.orders, [])
        self.assertNotIn("getAllPositionsList", run.broker.calls)
        self.assertIn("reason=stale_boundary stage=candle_settle; no signal or order", run.output)

    def test_the_deadline_is_still_measured_from_the_boundary(self):
        def slow_session(name):
            if name == "prepare_trading_cycle":
                run.clock.advance(15)

        run = SettleHarness(self, [BUY])
        build = run.build

        def build_with_slow_session(*extra):
            execution = build(*extra)
            run.broker.hook = slow_session
            return execution

        run.build = build_with_slow_session
        run.run("--candle-settle-delay", "30", "--max-signal-delay", "40")
        # 30 s waited plus 15 s of session validation: 45 s after the boundary, stale.
        self.assertEqual(run.decisions, 0)
        self.assertEqual(run.orders, [])
        self.assertIn("reason=stale_boundary stage=signal", run.output)

    def test_impossible_settings_are_refused_before_authentication(self):
        cases = (
            # (flags, schedule, timeframes)
            (("--candle-settle-delay", "60"), list(range(60)), ("MINUTE",)),  # 60 s interval.
            (("--candle-settle-delay", "30", "--hourly-candle-settle-delay", "90",
              "--max-signal-delay", "90"), [0, 30], ("HOUR_4", "MINUTE_30")),
        )
        for flags, schedule, timeframes in cases:
            with self.subTest(flags=flags):
                run = SettleHarness(self, [BUY], schedule=schedule, timeframes=timeframes)
                with self.assertRaises(SystemExit) as raised:
                    run.build(*flags)
                self.assertIn("candle_settle_delay_exceeds_signal_deadline", str(raised.exception))
                self.assertEqual(run.connects, [])
        # An hourly delay that cannot apply to the strategy is not a reason to refuse it.
        run = SettleHarness(self, [HOLD], schedule=list(range(60)), timeframes=("MINUTE",))
        run.run("--candle-settle-delay", "30", "--hourly-candle-settle-delay", "100")
        self.assertEqual(run.read_at, [30.0])
        # Nor is an ordinary delay that an hourly-only strategy never uses (review finding P2).
        flags = ("--candle-settle-delay", "90", "--hourly-candle-settle-delay", "30")
        run = SettleHarness(self, [HOLD], schedule=list(range(60)), timeframes=("HOUR",),
                            boundaries=[HOUR_BOUNDARY])
        run.run(*flags)
        self.assertEqual(run.read_at, [30.0])
        # With a sub-hour input, the same ordinary delay applies and is refused.
        run = SettleHarness(self, [HOLD], schedule=list(range(60)), timeframes=("HOUR", "MINUTE"))
        with self.assertRaises(SystemExit) as raised:
            run.build(*flags)
        self.assertIn("candle_settle_delay_exceeds_signal_deadline", str(raised.exception))

    def test_the_parser_refuses_delays_beyond_the_signal_deadline(self):
        for flags in (("--candle-settle-delay", "120"),
                      ("--hourly-candle-settle-delay", "130"),
                      ("--candle-settle-delay", "-1"),
                      ("--candle-settle-delay", "601", "--max-signal-delay", "900"),
                      ("--candle-settle-delay", "nan")):
            with self.subTest(flags=flags):
                parser = argparse.ArgumentParser()
                add_trading_arguments(parser)
                add_execution_arguments(parser)
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                    check_execution_arguments(parser, parser.parse_args(list(flags)))
                self.assertEqual(raised.exception.code, 2)


class SafetyTests(unittest.TestCase):
    def test_shutdown_during_the_wait_stops_without_a_read_or_order(self):
        def interrupted(run, seconds):
            run.clock.advance(seconds / 2)
            raise ShutdownRequested(signal.SIGTERM)

        run = SettleHarness(self, [BUY], sleep=interrupted)
        stopped = run.run("--candle-settle-delay", "30", expect=SystemExit)
        self.assertEqual(stopped.code, 128 + signal.SIGTERM)
        self.assertEqual(run.decisions, 0)
        self.assertEqual(run.orders, [])
        self.assertIn("Shutdown complete", run.output)

    def test_network_recovery_after_the_wait_is_unchanged(self):
        def outage(run, index):
            if index == 0:
                run.broker.unavailable = "dns_resolution_failed"

        run = SettleHarness(self, [BUY, BUY], on_boundary=outage)
        run.run("--candle-settle-delay", "30")
        # Boundary 0 failed during session validation after its wait; never replayed.
        self.assertEqual(run.broker.recoveries, 1)
        self.assertEqual(run.read_at, [30.0])
        self.assertEqual(run.orders, [("open", BUY)])

    def test_an_unavailable_signal_after_the_wait_keeps_the_position(self):
        run = SettleHarness(self, [BUY, None, FLAT])
        run.run("--candle-settle-delay", "30")
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
        self.assertEqual([side for _, side in run.seen], [None, BUY])

    def test_read_only_diagnostics_never_wait(self):
        run = SettleHarness(self, [None, None],
                            sleep=lambda run, seconds: self.fail("no wait expected"))
        run.run("--read-only", "--candle-settle-delay", "30")
        self.assertEqual(run.broker.orders, [])
        self.assertTrue(run.broker.forbidden)


class PendingConfirmationTests(unittest.TestCase):
    """Review finding P1: the settle wait keeps the scheduler wait's read-only duties.

    An entry acknowledged at 21:56:02, before an HOUR boundary, has its confirmation
    deadline at 22:01:02, inside the wait from 22:00:02 to 22:01:15.
    """

    FLAGS = ("--hourly-candle-settle-delay", "75")

    def pending(self, acknowledged_at, **options):
        broker = Broker(None)
        broker.lag = True  # Confirmation unpublished and the position not yet listed.
        return SettleHarness(self, [BUY, BUY], broker=broker, timeframes=("HOUR",),
                             boundaries=[acknowledged_at, HOUR_BOUNDARY], **options)

    def polls_while_settling(self, run):
        return [at for name, at in run.calls_at
                if name == "getPositionOrderConfirmation" and 2 < at < 75]

    def test_a_confirmation_published_during_the_wait_is_found_in_time(self):
        def sleep(run, seconds):
            run.clock.advance(seconds)
            if run.clock.now >= HOUR_BOUNDARY + timedelta(seconds=40):
                run.broker.release()  # Published 40 s after the boundary.

        run = self.pending(HOUR_BOUNDARY - timedelta(minutes=4), sleep=sleep)
        run.run(*self.FLAGS)
        self.assertIn("Order confirmed operation=open", run.output)
        self.assertEqual(self.polls_while_settling(run), [12.0, 22.0, 32.0, 42.0])
        # The decision still reads only after the full wait, on the reconciled position.
        self.assertEqual(run.read_at, [2.0, 75.0])
        self.assertEqual(run.seen, [(BUY, None), (BUY, BUY)])
        self.assertEqual(run.orders, [("open", BUY)])

    def test_a_confirmation_overdue_during_the_wait_stops_at_its_deadline(self):
        run = self.pending(HOUR_BOUNDARY - timedelta(minutes=4))
        stopped = run.run(*self.FLAGS, expect=TradingUnavailable)
        self.assertEqual(stopped.reason, "order_confirmation_unresolved")
        self.assertTrue(stopped.outcome_uncertain)
        # Stopped at the deadline (boundary +62 s), not after the wait (+75 s).
        self.assertEqual((run.clock.now - HOUR_BOUNDARY).total_seconds(), 62.0)
        self.assertEqual(run.decisions, 1)
        self.assertEqual(run.orders, [("open", BUY)])

    def test_still_pending_after_the_wait_skips_the_decision(self):
        run = self.pending(HOUR_BOUNDARY - timedelta(minutes=2))  # Deadline 22:03:02.
        run.run(*self.FLAGS)
        self.assertEqual(self.polls_while_settling(run),
                         [12.0, 22.0, 32.0, 42.0, 52.0, 62.0, 72.0])
        self.assertIn("reason=order_confirmation_pending", run.output)
        self.assertEqual(run.decisions, 1)  # No signal or order until confirmed.
        self.assertEqual(run.orders, [("open", BUY)])

    def test_the_session_keepalive_runs_during_a_long_wait(self):
        run = SettleHarness(self, [HOLD])
        run.run("--candle-settle-delay", "400", "--max-signal-delay", "500")
        sessions = [at for name, at in run.calls_at if name == "prepare_trading_cycle"]
        self.assertEqual(sessions, [302.0, 400.0])  # Keepalive, then the cycle's own check.


class StrategyDeclarationTests(unittest.TestCase):
    """Every order-capable strategy declares the logical candle timeframes it decides on."""

    @staticmethod
    def build(module, *argv):
        with patch("trading_bot.execution.single_position.run") as run, \
                patch("sys.argv", [module.__name__, *argv]), redirect_stdout(io.StringIO()):
            module.main()
        return run.call_args.args

    def test_candle_timeframes(self):
        cases = (
            (hma, (), ("MINUTE_30",)),
            (hma, ("--time_frame", "HOUR_2", "--schedule-time-frame", "MINUTE_30"), ("HOUR_2",)),
            (ema_hma, (), ("MINUTE_5",)),
            (multiple_hma, (), ("HOUR_4", "MINUTE_30")),
            (sma, (), ("MINUTE",)),
            (moving_average, (), ("MINUTE",)),
        )
        for module, argv, timeframes in cases:
            with self.subTest(module=module.__name__, argv=argv):
                strategy, args = self.build(module, *argv)
                self.assertEqual(strategy.candle_timeframes, timeframes)
                self.assertEqual(args.candle_settle_delay, 0.0)

    def test_every_strategy_accepts_the_settle_options(self):
        for module in (hma, ema_hma, multiple_hma, sma, moving_average):
            with self.subTest(module=module.__name__):
                _, args = self.build(module, "--candle-settle-delay", "30",
                                     "--hourly-candle-settle-delay", "75")
                self.assertEqual((args.candle_settle_delay, args.hourly_candle_settle_delay),
                                 (30.0, 75.0))


if __name__ == "__main__":
    unittest.main()
