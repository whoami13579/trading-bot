"""Terminal output through the actual trading commands, with a fake clock and broker."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from importlib.metadata import distribution
from io import StringIO
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import requests

from test_execution_assumptions import LiveGateCase
from test_network_recovery import Broker, FakeClock, assert_redacted, broker_patches
from trading_bot.strategies import hma
from trading_bot.tools import trade


START = datetime(2026, 11, 17, 14, 51, 52)
PRICE_PATH = "/api/v1/prices/EURUSD"
POSITION_PATH = "/api/v1/positions"


class OutputBroker(Broker):
    def __init__(self, clock):
        super().__init__(clock)
        self.requests = []
        self.account_id = "fixture-account-private-0654"

    def request(self, method, url, **kwargs):
        self.requests.append((method, urlsplit(url).path, kwargs.get("params"), kwargs.get("json")))
        return super().request(method, url, **kwargs)

    def candles(self, resolution, count):
        rows = super().candles(resolution, count)
        for row in rows:
            row["openPrice"] = {"ask": row["closePrice"]["ask"]}
            row["snapshotTime"] = "private-marker"
        return rows


class TradeOutputTests(unittest.TestCase):
    def run_demo(self, strategy, *flags, verbose=False, setup=None, start=START, stop=None):
        clock = FakeClock(start)
        broker = OutputBroker(clock)
        if setup is not None:
            setup(broker)
        output = StringIO()
        with ExitStack() as stack:
            broker_patches(stack, broker, clock)
            now = stack.enter_context(patch("trading_bot.execution.single_position.datetime"))
            now.now.side_effect = clock.local
            stack.enter_context(redirect_stdout(output))
            stack.enter_context(redirect_stderr(output))
            args = ["--strategy", strategy, "--network-retry-jitter", "0", *flags]
            if verbose:
                args.append("--verbose")
            if stop is None:
                self.assertIn(trade.main(args), (0, None))
            else:
                with self.assertRaises(SystemExit) as stopped:
                    trade.main(args)
                self.assertIn(stop, str(stopped.exception))
                print(stopped.exception)
        self.assertNotIn("fixture-account-private", output.getvalue())
        assert_redacted(self, output.getvalue())
        return output.getvalue(), broker, clock

    def assert_same_requests_and_waits(self, default, verbose):
        _, default_broker, default_clock = default
        _, verbose_broker, verbose_clock = verbose
        self.assertEqual(default_broker.requests, verbose_broker.requests)
        self.assertEqual(default_broker.calls, verbose_broker.calls)
        self.assertEqual(default_clock.sleeps, verbose_clock.sleeps)
        self.assertEqual(default_broker.positions, verbose_broker.positions)

    def test_flag_on_every_installed_entry_point(self):
        entries = {entry.name: entry for entry in distribution("trading-bot").entry_points}
        for strategy in ("moving-average", "sma", "hma", "ema-hma", "multiple-hma"):
            for executable, args in (
                ("tb-trade", ["--strategy", strategy]),
                (f"trading-bot-{strategy}", []),
            ):
                with self.subTest(strategy=strategy, executable=executable):
                    command = entries[executable].load()
                    with patch("sys.argv", [executable, *args, "--verbose", "--help"]), \
                            redirect_stdout(StringIO()) as help_text, self.assertRaises(SystemExit) as stop:
                        command()
                    self.assertEqual(stop.exception.code, 0)
                    self.assertIn("--verbose", help_text.getvalue())
                    with patch("sys.argv", [executable, *args, "--verbose", "--cycles", "1"]), \
                            patch("trading_bot.execution.single_position.run") as run:
                        command()
                    self.assertTrue(run.call_args.args[1].verbose)

    def test_concise_default_hma_output_repeats_signal_without_orders(self):
        def declining(broker):
            broker.trend = -1

        output, broker, _ = self.run_demo("hma", "--time-frame", "MINUTE", "--cycles", "2", setup=declining)
        # The finite-run shutdown report follows the two normal cycle blocks.
        lines = output.splitlines()
        self.assertEqual(lines[:-1], [
            "Authenticated DEMO account ****0654",
            "Next run: 14:52:00", "", "HMA(16) | MINUTE", "Signal: SELL",
            "Next run: 14:53:00", "", "HMA(16) | MINUTE", "Signal: SELL",
        ])
        self.assertIn("Scheduled cycles complete", lines[-1])
        self.assertEqual(broker.orders, 0)

    def test_all_strategy_labels_signals_indicators_and_transport_match(self):
        cases = (
            ("moving-average", [], "Moving Average(20) | MINUTE", "HOLD", "Moving average:"),
            ("sma", [], "SMA(9/21) | MINUTE", "HOLD", "SMA(9):"),
            ("hma", ["--hma-period", "9", "--time-frame", "MINUTE_5", "--schedule-time-frame", "MINUTE"],
             "HMA(9) | MINUTE_5", "SELL", "HMA(9) previous:"),
            ("ema-hma", ["--long_period", "32", "--short_period", "4", "--hma_period", "8",
                         "--time_frame", "MINUTE"],
             "EMA(4/32) + HMA(8) | MINUTE", "EMA trend BUY | HMA trigger SELL", "EMA(4):"),
            ("multiple-hma", ["--long_term", "HOUR", "--short_term", "MINUTE_5", "--hma_period", "8"],
             "Multiple-HMA | 13-indicator vote: HOUR | HMA(8): MINUTE_5",
             "Vote BUY | HMA trigger SELL", "Vote score:"),
        )
        for strategy, flags, label, signal, indicator in cases:
            with self.subTest(strategy=strategy):
                modes = [self.run_demo(strategy, *flags, "--cycles", "3", verbose=verbose,
                                       setup=lambda broker: setattr(broker, "trend", 0))
                         for verbose in (False, True)]
                self.assert_same_requests_and_waits(*modes)
                for index, (output, broker, _) in enumerate(modes):
                    self.assertIn(label, output)
                    expected_cycles = 2 if strategy == "moving-average" else 3
                    self.assertEqual(output.count(f"Signal: {signal}"), expected_cycles)
                    self.assertEqual(broker.orders, 0)
                    for detail in (indicator, "Current execution time:", "Symbol: EURUSD",
                                   "Current strategy-owned position: FLAT", "Target: FLAT",
                                   "Action: NO TRADE", "seconds)"):
                        self.assertEqual(detail in output, bool(index), detail)
                    candle_detail = ("Newest candle opens selected" if strategy in ("moving-average", "sma")
                                     else "Completed candles selected")
                    self.assertEqual(candle_detail in output, bool(index))
                    if strategy == "moving-average":
                        self.assertIn("waiting_for_startup_cross", output)
                    if index and strategy == "hma":
                        self.assertIn("Schedule timeframe: MINUTE", output)
                    if index and strategy == "multiple-hma":
                        self.assertIn("Completed candles selected timeframe=HOUR", output)
                        self.assertIn("Completed candles selected timeframe=MINUTE_5", output)

    def test_repeated_buy_close_and_skipped_history_preserve_timing_and_payloads(self):
        def setup(broker):
            def change_candles(method, path):
                if path == PRICE_PATH:
                    minute = broker.clock.local().minute
                    broker.trend = 1 if minute < 54 else -1
                    broker.candle_lag = timedelta(minutes=2 if minute == 56 else 0)
            broker.request_hook = change_candles

        modes = [self.run_demo("hma", "--time-frame", "MINUTE", "--cycles", "5", "--size", "123",
                               verbose=verbose, setup=setup) for verbose in (False, True)]
        self.assert_same_requests_and_waits(*modes)
        for output, broker, _ in modes:
            events = ("Signal: BUY", "BUY order submitted", "Order confirmed operation=open",
                      "Signal: SELL", "Position close submitted", "Order confirmed operation=close")
            self.assertEqual([output.index(event) for event in events],
                             sorted(output.index(event) for event in events))
            self.assertEqual(output.count("Signal: BUY"), 2)
            self.assertEqual(output.count("Signal: SELL"), 2)
            self.assertEqual(output.count("order submitted"), 1)
            self.assertIn("position closure verified", output)
            self.assertIn("reason=expected_candle_missing", output)
            self.assertIn("Next run: 14:56:00", output)
            self.assertNotIn("SELL order submitted", output)
            self.assertEqual(
                [request for request in broker.requests if request[1].startswith(POSITION_PATH)
                 and request[0] != "get"],
                [("post", POSITION_PATH, None,
                  {"epic": "EURUSD", "direction": "BUY", "size": 123, "guaranteedStop": False}),
                 ("delete", POSITION_PATH + "/fixture-deal-private-1", None, None)],
            )
        detailed = modes[1][0]
        self.assertNotIn("boundary_utc=", modes[0][0])
        self.assertNotIn("latest_completed_candle_utc=", modes[0][0])
        for text in ("boundary_utc=", "latest_received_utc=", "latest_completed_utc=",
                     "expected_completed_utc=", "forming_excluded=1", "used=47",
                     "Current strategy-owned position: BUY | Target: FLAT", "Action: CLOSE"):
            self.assertIn(text, detailed)

    def test_network_errors_recovery_and_uncertain_orders_in_both_modes(self):
        start = datetime(2026, 11, 17, 21, 50)

        def outage(broker):
            broker.outages.append((start + timedelta(minutes=30), start + timedelta(minutes=45)))

        modes = [self.run_demo("hma", "--cycles", "3", setup=outage, start=start, verbose=verbose)
                 for verbose in (False, True)]
        self.assert_same_requests_and_waits(*modes)
        for output, broker, _ in modes:
            for event in ("dns_resolution_failed", "Trading paused", "Session reauthenticated",
                          "Broker state reconciled", "Connectivity recovered", "Scheduled trading resumed"):
                self.assertIn(event, output)
            self.assertEqual(broker.orders, 1)

        for verbose in (False, True):
            with self.subTest(verbose=verbose):
                def timeout(broker):
                    broker.failures[("post", POSITION_PATH)].append(requests.ReadTimeout("private-marker"))

                output, broker, _ = self.run_demo("hma", "--cycles", "3", verbose=verbose, setup=timeout,
                                                  stop="response timed out")
                self.assertIn("read_timeout", output)
                self.assertIn("uncertain outcome", output)
                self.assertIn("Signal: BUY", output)
                self.assertNotIn("Order confirmed", output)
                self.assertNotIn("order submitted", output)
                self.assertEqual(broker.count("post", POSITION_PATH), 1)

    def test_authentication_rejection_and_safe_unexpected_errors(self):
        for verbose in (False, True):
            with self.subTest(verbose=verbose):
                output, broker, _ = self.run_demo("hma", "--cycles", "1", verbose=verbose,
                                                  setup=lambda b: setattr(b, "login_status", 401),
                                                  stop="HTTP 401")
                self.assertIn("HTTP 401", output)
                self.assertNotIn("Signal:", output)
                self.assertEqual(broker.orders, 0)

                output, broker, _ = self.run_demo("hma", "--cycles", "2", verbose=verbose,
                                                  setup=lambda b: setattr(b, "confirm_status", "REJECTED"),
                                                  stop="confirmation was rejected")
                self.assertIn("confirmation_not_accepted", output)
                self.assertIn("BUY order submitted", output)
                self.assertNotIn("Order confirmed", output)
                self.assertEqual(broker.orders, 1)

                def invalid(broker):
                    broker.failures[("get", PRICE_PATH)].append(ValueError("private-marker"))

                output, broker, _ = self.run_demo("hma", "--cycles", "1", verbose=verbose, setup=invalid)
                self.assertIn("ERROR", output)
                self.assertIn("cycle skipped", output)
                self.assertNotIn("Signal:", output)
                self.assertEqual(broker.orders, 0)

    def test_read_only_keeps_reporting_history_without_signals_or_position_reads(self):
        modes = [self.run_demo("hma", "--read-only", "--cycles", "1", verbose=verbose)
                 for verbose in (False, True)]
        self.assert_same_requests_and_waits(*modes)
        for output, broker, _ in modes:
            self.assertIn("DEMO read-only cycle 1: MINUTE_30 history HTTP 200; 48 prices", output)
            self.assertNotIn("Signal:", output)
            self.assertEqual(broker.count("get", POSITION_PATH), 0)
            self.assertEqual(broker.orders, 0)

    def test_stale_cycles_and_pending_confirmation_report_skips_without_signals(self):
        for verbose in (False, True):
            with self.subTest(verbose=verbose):
                output, broker, _ = self.run_demo("hma", "--time-frame", "MINUTE", "--cycles", "2",
                                                  "--max-signal-delay", "1", verbose=verbose)
                self.assertEqual(output.count("reason=stale_boundary stage=cycle_start"), 2)
                self.assertNotIn("Signal:", output)
                self.assertEqual(broker.count("get", PRICE_PATH), 0)

                output, broker, _ = self.run_demo("hma", "--time-frame", "MINUTE", "--cycles", "2",
                                                  verbose=verbose, setup=lambda b: setattr(b, "lag", True))
                self.assertIn("reason=order_confirmation_pending", output)
                self.assertEqual(output.count("Signal: BUY"), 1)
                self.assertEqual(broker.count("get", PRICE_PATH), 1)
                self.assertIn("BUY order submitted", output)
                self.assertNotIn("Order confirmed", output)

    def test_live_gate_reports_confirmation_and_enforces_same_budget_and_payloads(self):
        results = []
        for verbose in (False, True):
            with self.subTest(verbose=verbose), ExitStack() as stack:
                case = LiveGateCase("setUp")
                stack.callback(case.doCleanups)
                case.setUp()
                case.gate.args.max_orders = 1
                case.gate.arm()
                clock = FakeClock(START)
                broker = OutputBroker(clock)
                broker_patches(stack, broker, clock)

                def history(symbol, timeframe, count):
                    broker.trend = -1 if clock.local().minute == 53 else 1
                    return {"prices": broker.candles(timeframe, count)}, 200

                case.api.getHistoricalPrices = Mock(side_effect=history)
                case.api.prepare_trading_cycle = Mock(return_value=False)
                stack.enter_context(patch.object(hma, "create_trading_api", return_value=case.api))
                output = StringIO()
                stack.enter_context(redirect_stdout(output))
                stack.enter_context(redirect_stderr(output))
                with self.assertRaises(SystemExit) as stopped:
                    trade.main(["--strategy", "hma", "--REAL", "--time-frame", "MINUTE",
                                "--cycles", "3", *(["--verbose"] if verbose else [])])
                self.assertIn("live_open_order_limit_reached", str(stopped.exception))
                self.assertFalse(case.positions)
                self.assertEqual(case.gate.open_count, 1)
                events = ("BUY order submitted", "Order confirmed operation=open", "Position close submitted",
                          "Order confirmed operation=close")
                report = output.getvalue()
                self.assertEqual([report.index(event) for event in events],
                                 sorted(report.index(event) for event in events))
                self.assertEqual(report.count("BUY order submitted"), 1)
                self.assertNotIn("account-1234", report)
                self.assertNotIn("open-ref", report)
                network_calls = [(call.args[0], call.kwargs.get("json")) for call in case.send.call_args_list]
                self.assertEqual(network_calls, [
                    ("post", {"epic": "EURUSD", "direction": "BUY", "size": 100,
                              "guaranteedStop": False, "stopDistance": 0.001}),
                    ("delete", None),
                ])
                results.append((network_calls, case.api.getHistoricalPrices.call_args_list,
                                case.api.getPositionOrderConfirmation.call_args_list, clock.sleeps))
        self.assertEqual(*results)
