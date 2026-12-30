"""Terminal output through the actual trading commands, with a fake clock and broker."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from importlib import import_module
from importlib.metadata import distribution
from io import StringIO
import logging
import os
import re
import unittest
from unittest.mock import Mock, patch

import isolated_state  # noqa: F401 (temporary default management store)
from urllib.parse import urlsplit

import requests

from test_execution_assumptions import LiveGateCase
from test_network_recovery import Broker, FakeClock, assert_redacted, broker_patches, client
from trading_bot.strategies import hma
from trading_bot.config.trading_config import create_trading_api
from trading_bot.tools import trade
from trading_bot.utils.colors import colors, paint, paint_signal, supports_color
from trading_bot.utils.network_recovery import configure_runtime_logging


START = datetime(2026, 11, 17, 14, 51, 52)
PRICE_PATH = "/api/v1/prices/EURUSD"
POSITION_PATH = "/api/v1/positions"
STRATEGIES = ("moving-average", "sma", "hma", "ema-hma", "multiple-hma")
BLUE, RED, GREEN, YELLOW = colors.BLUE, colors.RED, colors.GREEN, colors.YELLOW
GRAY, END = colors.DARK_GRAY, colors.ENDC
ANSI = re.compile("\x1b\\[[0-9;]*m")
LOG_TIME = re.compile(r"^((?:\x1b\[\d+m)?)\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", re.MULTILINE)


def without_time(output):
    """Log lines carry the real time, which can differ between two compared runs."""
    return LOG_TIME.sub(r"\1TIME", output)


class Terminal(StringIO):
    def isatty(self):
        return True


def color_environment(**values):
    """The terminal variables of this test only, whatever environment runs the suite."""
    environ = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "TERM")}
    return patch.dict(os.environ, {**environ, "TERM": "xterm-256color", **values}, clear=True)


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


class TradeRunCase(unittest.TestCase):
    def run_demo(self, strategy, *flags, verbose=False, setup=None, start=START, stop=None,
                 stdout=None, stderr=None):
        """Output of one run: one stream for both by default, else stdout then stderr."""
        clock = FakeClock(start)
        broker = OutputBroker(clock)
        if setup is not None:
            setup(broker)
        stdout = StringIO() if stdout is None else stdout
        stderr = stdout if stderr is None else stderr
        with ExitStack() as stack:
            broker_patches(stack, broker, clock)
            now = stack.enter_context(patch("trading_bot.execution.single_position.datetime"))
            now.now.side_effect = clock.local
            stack.enter_context(redirect_stdout(stdout))
            stack.enter_context(redirect_stderr(stderr))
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
        output = stdout.getvalue() + (stderr.getvalue() if stderr is not stdout else "")
        self.assertNotIn("fixture-account-private", output)
        assert_redacted(self, output)
        return output, broker, clock

    def assert_same_requests_and_waits(self, default, verbose):
        _, default_broker, default_clock = default
        _, verbose_broker, verbose_clock = verbose
        self.assertEqual(default_broker.requests, verbose_broker.requests)
        self.assertEqual(default_broker.calls, verbose_broker.calls)
        self.assertEqual(default_clock.sleeps, verbose_clock.sleeps)
        self.assertEqual(default_broker.positions, verbose_broker.positions)


class TradeOutputTests(TradeRunCase):
    def test_flag_on_tb_trade_and_every_strategy_main(self):
        entries = {entry.name: entry for entry in distribution("trading-bot").entry_points}
        tb_trade = entries["tb-trade"].load()
        for strategy in ("moving-average", "sma", "hma", "ema-hma", "multiple-hma"):
            module = import_module(f"trading_bot.strategies.{strategy.replace('-', '_')}")
            for executable, command, args in (
                ("tb-trade", tb_trade, ["--strategy", strategy]),
                (strategy, module.main, []),
            ):
                with self.subTest(strategy=strategy, executable=executable):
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


def buy_then_close(broker):
    """HMA slope up until 14:54, then down: a BUY entry, then its closure."""
    def change_trend(method, path):
        if path == PRICE_PATH:
            broker.trend = 1 if broker.clock.local().minute < 54 else -1
    broker.request_hook = change_trend


class TerminalColorTests(TradeRunCase):
    def setUp(self):
        environment = color_environment()
        environment.start()
        self.addCleanup(environment.stop)

    def assert_color_lines(self, output):
        """Every colored segment is reset on its own line; nothing is left open."""
        for line in output.splitlines():
            self.assertRegex(line, r"\A(?:[^\x1b]|\x1b\[(?:3[1-4]|90)m[^\x1b]+\x1b\[0m)*\Z")

    def line(self, output, text):
        found = [line for line in output.splitlines() if text in line]
        self.assertTrue(found, text)
        return found[0]

    def assert_line_color(self, output, text, color):
        line = self.line(output, text)
        self.assertTrue(line.startswith(color) and line.endswith(END), repr(line))

    def colored_and_plain(self, strategy, *flags, **options):
        """The same run on a terminal and redirected: same text, requests and waits."""
        colored = self.run_demo(strategy, *flags, stdout=Terminal(), **options)
        plain = self.run_demo(strategy, *flags, **options)
        self.assertNotIn("\x1b", plain[0])
        self.assertIn("\x1b", colored[0])
        self.assertEqual(without_time(ANSI.sub("", colored[0])), without_time(plain[0]))
        self.assert_same_requests_and_waits(colored, plain)
        self.assert_color_lines(colored[0])
        return colored[0]

    def test_terminal_detection(self):
        closed = StringIO()
        closed.close()  # isatty() then raises ValueError.
        self.assertTrue(supports_color(Terminal()))
        for stream in (StringIO(), None, object()):
            self.assertFalse(supports_color(stream))
        self.assertFalse(supports_color(closed))
        for values, expected in (({"NO_COLOR": "1"}, False), ({"NO_COLOR": "0"}, False),
                                 ({"NO_COLOR": ""}, True), ({"TERM": "dumb"}, False)):
            with self.subTest(values=values), color_environment(**values):
                self.assertEqual(supports_color(Terminal()), expected)
        master, terminal = os.openpty()
        self.addCleanup(os.close, master)
        with open(terminal, "w") as stream:
            self.assertTrue(supports_color(stream))
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        with open(writer, "w") as stream:
            self.assertFalse(supports_color(stream))

    def test_signal_words_are_colored_individually(self):
        terminal = Terminal()
        for word, color in (("BUY", BLUE), ("LONG", BLUE), ("SELL", RED), ("SHORT", RED),
                            ("HOLD", GRAY), ("NEUTRAL", GRAY), ("Neutral", GRAY), ("FLAT", GRAY)):
            self.assertEqual(paint_signal(word, terminal), f"{color}{word}{END}")
        self.assertEqual(paint_signal("Vote Neutral | HMA trigger SELL", terminal),
                         f"Vote {GRAY}Neutral{END} | HMA trigger {RED}SELL{END}")
        for text in ("BUYER", "SHORT_TERM", "short", "HMA(16)", ""):
            self.assertEqual(paint_signal(text, terminal), text)
        self.assertEqual(paint_signal("BUY", terminal, allowed=False), "BUY")
        self.assertEqual(paint_signal("BUY", StringIO()), "BUY")
        self.assertEqual(paint("text", None, terminal), "text")

    def test_all_strategies_color_signals_without_changing_text_or_requests(self):
        hold = f"Signal: {GRAY}HOLD{END}"
        cases = {
            "moving-average": ([], hold),
            "sma": ([], hold),
            "hma": (["--time-frame", "MINUTE"], f"Signal: {RED}SELL{END}"),
            "ema-hma": (["--long_period", "32", "--short_period", "4", "--hma_period", "8",
                         "--time_frame", "MINUTE"],
                        f"Signal: EMA trend {BLUE}BUY{END} | HMA trigger {RED}SELL{END}"),
            "multiple-hma": (["--long_term", "HOUR", "--short_term", "MINUTE_5", "--hma_period", "8"],
                             f"Signal: Vote {BLUE}BUY{END} | HMA trigger {RED}SELL{END}"),
        }
        self.assertEqual(tuple(cases), STRATEGIES)
        for strategy, (flags, signal) in cases.items():
            for verbose in (False, True):
                with self.subTest(strategy=strategy, verbose=verbose):
                    output = self.colored_and_plain(
                        strategy, *flags, "--cycles", "2", verbose=verbose,
                        setup=lambda broker: setattr(broker, "trend", 0))
                    self.assertIn(signal, output.splitlines())
                    self.assertIn(f"{GREEN}Authenticated DEMO account ****0654{END}",
                                  output.splitlines())
                    self.assertNotIn("\x1b", self.line(output, "Next run: "))
                    self.assertEqual("DEBUG" in output, verbose)
                    if verbose:
                        self.assert_line_color(output, "Action: NO TRADE", GRAY)

    def test_order_events_distinguish_submission_from_confirmation(self):
        for verbose in (False, True):
            with self.subTest(verbose=verbose):
                output = self.colored_and_plain("hma", "--time-frame", "MINUTE", "--cycles", "4",
                                                verbose=verbose, setup=buy_then_close)
                self.assertIn(f"Signal: {BLUE}BUY{END}", output)
                self.assertIn(f"Signal: {RED}SELL{END}", output)
                self.assert_line_color(output, "BUY order submitted", BLUE)
                self.assert_line_color(output, "Order confirmed operation=open", GREEN)
                self.assert_line_color(output, "Position close submitted", YELLOW)
                self.assert_line_color(output, "position closure verified", GREEN)
                self.assert_line_color(output, "Scheduled cycles complete", YELLOW)
        output = self.colored_and_plain("hma", "--time-frame", "MINUTE", "--cycles", "2",
                                        "--direction", "SELL",
                                        setup=lambda broker: setattr(broker, "trend", -1))
        self.assert_line_color(output, "SELL order submitted", RED)

    def test_network_safety_and_uncertain_order_events(self):
        start = datetime(2026, 11, 17, 21, 50)

        def outage(broker):
            broker.outages.append((start + timedelta(minutes=30), start + timedelta(minutes=45)))

        def timeout(broker):
            broker.failures[("post", POSITION_PATH)].append(requests.ReadTimeout("private-marker"))

        def invalid(broker):
            broker.failures[("get", PRICE_PATH)].append(ValueError("private-marker"))

        for verbose in (False, True):
            with self.subTest(verbose=verbose):
                output = self.colored_and_plain("hma", "--cycles", "3", setup=outage, start=start,
                                                verbose=verbose)
                for text, color in (
                    ("API read retry scheduled", YELLOW), ("API read retries exhausted", RED),
                    ("Trading paused", YELLOW), ("Connectivity not yet recovered", YELLOW),
                    ("Session reauthenticated", GREEN), ("Broker state reconciled", GREEN),
                    ("Connectivity recovered", GREEN), ("Scheduled trading resumed", GREEN),
                ):
                    self.assert_line_color(output, text, color)
                output = self.colored_and_plain("hma", "--cycles", "3", setup=timeout, verbose=verbose,
                                                stop="response timed out")
                self.assert_line_color(output, "uncertain outcome", RED)
                output = self.colored_and_plain(
                    "hma", "--cycles", "2", verbose=verbose, stop="confirmation was rejected",
                    setup=lambda broker: setattr(broker, "confirm_status", "REJECTED"))
                self.assert_line_color(output, "BUY order submitted", BLUE)
                self.assert_line_color(output, "confirmation_not_accepted", RED)
                self.assertNotIn("Order confirmed", output)
                output = self.colored_and_plain(
                    "hma", "--cycles", "1", verbose=verbose, stop="HTTP 401",
                    setup=lambda broker: setattr(broker, "login_status", 401))
                self.assert_line_color(output, "Failed to login: HTTP 401", RED)
                self.assert_line_color(output, "authentication_failed_http_401", RED)
                self.assertNotIn("Authenticated", output)
                output = self.colored_and_plain("hma", "--cycles", "1", verbose=verbose, setup=invalid)
                self.assert_line_color(output, "Scheduled cycle failed", RED)
                output = self.colored_and_plain("hma", "--time-frame", "MINUTE", "--cycles", "1",
                                                "--max-signal-delay", "1", verbose=verbose)
                self.assert_line_color(output, "reason=stale_boundary", YELLOW)

        def rejected_recovery(broker):
            outage(broker)

            def reject_login(method, path):
                if broker.clock.local() > start + timedelta(minutes=45):
                    broker.login_status = 403
            broker.request_hook = reject_login

        output = self.colored_and_plain("hma", "--cycles", "3", setup=rejected_recovery, start=start,
                                        stop="HTTP 403")
        self.assert_line_color(output, "Failed to login: HTTP 403", RED)  # The replacement client.
        self.assert_line_color(output, "Recovery stopped", RED)

        # A startup outage: trading starts only after the recovery.
        output = self.colored_and_plain(
            "hma", "--cycles", "1", setup=lambda broker: broker.outages.append(
                (START - timedelta(minutes=1), START + timedelta(minutes=2))))
        self.assert_line_color(output, "Trading started after startup outage", GREEN)

    def test_client_errors_are_colored_only_for_trading_commands(self):
        def print_errors(api):
            api._request = Mock(return_value=Mock(status_code=400))
            api._post_position({})
            api._delete_position("fixture")

        text = "createPosition: HTTP 400\nclosePosition: HTTP 400\n"
        for no_color in (None, False, True):  # None: the client of any other tool.
            with self.subTest(no_color=no_color), redirect_stdout(Terminal()) as output:
                api = client()
                if no_color is not None:
                    args = Mock(real=False, account=None, no_color=no_color)
                    api.createNewSession = Mock()
                    api.verify_account_environment = Mock(return_value={"accountId": "fixture-0654"})
                    api.pin_session_identity = Mock()
                    with patch("trading_bot.api.client.TradingApi", return_value=api):
                        create_trading_api(args)
                    output.seek(output.truncate(0))
                print_errors(api)
                self.assertEqual(ANSI.sub("", output.getvalue()), text)
                self.assertEqual(output.getvalue().count(RED), 2 if no_color is False else 0)

    def test_no_color_flag_and_environment_in_both_modes(self):
        options = {"setup": buy_then_close}
        flags = ("--time-frame", "MINUTE", "--cycles", "4")
        for verbose in (False, True):
            plain = self.run_demo("hma", *flags, verbose=verbose, **options)
            with self.subTest(verbose=verbose, source="flag"):
                result = self.run_demo("hma", *flags, "--no-color", verbose=verbose,
                                       stdout=Terminal(), **options)
                self.assertEqual(without_time(result[0]), without_time(plain[0]))
                self.assert_same_requests_and_waits(result, plain)
            with self.subTest(verbose=verbose, source="environment"), color_environment(NO_COLOR="1"):
                result = self.run_demo("hma", *flags, verbose=verbose, stdout=Terminal(), **options)
                self.assertEqual(without_time(result[0]), without_time(plain[0]))

    def test_stdout_and_stderr_are_detected_independently(self):
        for out, err in ((Terminal(), StringIO()), (StringIO(), Terminal())):
            with self.subTest(stdout=out.isatty()):
                self.run_demo("hma", "--time-frame", "MINUTE", "--cycles", "4",
                              setup=buy_then_close, stdout=out, stderr=err)
                self.assertIn("Signal: ", out.getvalue())
                self.assertIn("BUY order submitted", err.getvalue())
                for stream in (out, err):
                    self.assertEqual("\x1b" in stream.getvalue(), stream.isatty())

    def test_flag_on_tb_trade_and_every_strategy_main(self):
        entries = {entry.name: entry for entry in distribution("trading-bot").entry_points}
        tb_trade = entries["tb-trade"].load()
        for strategy in STRATEGIES:
            module = import_module(f"trading_bot.strategies.{strategy.replace('-', '_')}")
            for executable, command, args in (("tb-trade", tb_trade, ["--strategy", strategy]),
                                              (strategy, module.main, [])):
                for flags in ([], ["--no-color"], ["--verbose"], ["--verbose", "--no-color"]):
                    with self.subTest(executable=executable, strategy=strategy, flags=flags), \
                            patch("sys.argv", [executable, *args, *flags]), \
                            patch("trading_bot.execution.single_position.run") as run:
                        command()
                        parsed = run.call_args.args[1]
                        self.assertEqual((parsed.no_color, parsed.verbose),
                                         ("--no-color" in flags, "--verbose" in flags))
        for option in ("--verbose", "--no-color"):
            with patch("sys.argv", ["hma", "--backtest", option]), \
                    redirect_stderr(StringIO()) as error, self.assertRaises(SystemExit) as stop:
                import_module("trading_bot.strategies.hma").main()
            self.assertEqual(stop.exception.code, 2)
            self.assertIn(f"{option} is available for online trading", error.getvalue())

    def test_every_severity_is_colored_and_records_stay_plain(self):
        logger = logging.getLogger("trading_bot.tests.colors")
        records = []
        logger.addFilter(lambda record: records.append(record) or True)
        with redirect_stderr(Terminal()) as terminal, configure_runtime_logging(verbose=True):
            for level, color in ((logging.DEBUG, GRAY), (logging.WARNING, YELLOW),
                                 (logging.ERROR, RED), (logging.CRITICAL, RED)):
                logger.log(level, "event %s", "BUY")
                self.assert_line_color(terminal.getvalue(), logging.getLevelName(level), color)
            logger.info("Waiting for BUY order submitted")  # Not a known event: not colored.
            self.assertNotIn("\x1b", self.line(terminal.getvalue(), "Waiting for"))
            try:
                raise RuntimeError("fixture")
            except RuntimeError:
                logger.error("failed", exc_info=True)
            self.assertTrue(terminal.getvalue().endswith(f"RuntimeError: fixture{END}\n"))
        self.assertEqual(len(records), 6)
        for record in records:
            self.assertNotIn("\\x1b", repr(vars(record)))

    def test_application_logging_configuration_is_untouched(self):
        class Keep(logging.Handler):
            def __init__(self):
                super().__init__()
                self.lines = []

            def emit(self, record):
                self.lines.append(self.format(record))

        for name in ("trading_bot", None):
            with self.subTest(logger=name or "root"):
                logger, handler = logging.getLogger(name), Keep()
                formatter = handler.formatter
                logger.addHandler(handler)
                self.addCleanup(logger.removeHandler, handler)
                before = (list(logger.handlers), logger.level)
                out, err = Terminal(), Terminal()
                self.run_demo("hma", "--time-frame", "MINUTE", "--cycles", "2",
                              stdout=out, stderr=err)
                self.assertEqual((logger.handlers, logger.level), before)
                self.assertIs(handler.formatter, formatter)
                self.assertEqual(err.getvalue(), "")
                self.assertIn(f"Signal: {BLUE}BUY{END}", out.getvalue())
                self.assertTrue(any("Scheduled cycles complete" in line for line in handler.lines))
                self.assertNotIn("\x1b", "".join(handler.lines))
                logger.removeHandler(handler)

    def test_live_run_is_colored_with_identical_orders(self):
        results = []
        for flags in ([], ["--no-color"]):
            with ExitStack() as stack:
                case = LiveGateCase("setUp")
                stack.callback(case.doCleanups)
                case.setUp()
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
                output = Terminal()
                stack.enter_context(redirect_stdout(output))
                stack.enter_context(redirect_stderr(output))
                trade.main(["--strategy", "hma", "--REAL", "--time-frame", "MINUTE",
                            "--cycles", "2", *flags])
                calls = [(call.args[0], call.kwargs.get("json")) for call in case.send.call_args_list]
                self.assertEqual([method for method, _ in calls], ["post", "delete"])
                results.append((output.getvalue(), calls, clock.sleeps))
        (colored, *behavior), (plain, *plain_behavior) = results
        self.assertEqual(behavior, plain_behavior)
        self.assertNotIn("\x1b", plain)
        self.assertEqual(without_time(ANSI.sub("", colored)), without_time(plain))
        self.assert_line_color(colored, "BUY order submitted", BLUE)
        self.assert_line_color(colored, "Order confirmed operation=open", GREEN)
        self.assert_line_color(colored, "Position close submitted", YELLOW)
        self.assert_line_color(colored, "Order confirmed operation=close", GREEN)

    def test_live_banner_and_remaining_exposure_notice(self):
        for no_color in (False, True):
            with self.subTest(no_color=no_color), ExitStack() as stack:
                case = LiveGateCase("setUp")
                stack.callback(case.doCleanups)
                case.setUp()  # Redirects stdout itself, so it comes first.
                output = stack.enter_context(redirect_stdout(Terminal()))
                args = Mock(real=True, account=None, no_color=no_color)
                api = Mock()
                api.verify_account_environment.return_value = {"accountId": "fixture-private-0654"}
                with patch("trading_bot.api.client.TradingApi", return_value=api):
                    create_trading_api(args, order_execution=False)
                case.gate.args.no_color = no_color
                case.gate.lock, case.gate.pending = Mock(), True
                case.gate.release()
                text = output.getvalue()
                self.assertIn("\n\n", ANSI.sub("", text))
                self.assertNotIn("fixture-private", text)
                if no_color:
                    self.assertNotIn("\x1b", text)
                else:
                    self.assert_line_color(text, "LIVE TRADING", YELLOW)
                    self.assert_line_color(text, "Authenticated LIVE account ****0654", GREEN)
                    self.assert_line_color(text, "LIVE execution stopped", YELLOW)
