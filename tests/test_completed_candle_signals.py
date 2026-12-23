"""Issue #11: ema-hma and multiple-hma online signals use completed candles only.

Capital.com semantics, verified read-only on DEMO for this issue: ``snapshotTimeUTC``
is the interval start in UTC, resolutions up to DAY are UTC epoch-aligned, a response
read just after a boundary ends with the candle that has just started forming, and a
broker HOUR_4 candle is the aggregation of its 30-minute ask candles. The fixtures here
reproduce that shape. Offline only: mocked brokers, no network.
"""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib
import io
import logging
import unittest
from unittest.mock import patch

import isolated_state  # noqa: F401 (temporary default management store)

from test_network_recovery import Broker, FakeClock, assert_redacted, broker_patches
from test_strategy_backtests import (
    TUESDAY, FakeBroker, StopLoop, consecutive, forming_after, forming_aggregate, thirty, walk,
)
from trading_bot.backtesting.calendar import completed_aggregates, slot_expected
from trading_bot.backtesting.strategy import EmaHmaStrategy, MultipleHmaStrategy
from trading_bot.backtesting.timeframes import MINUTES
from trading_bot.strategies import ema_hma, multiple_hma, signals
from trading_bot.strategies.indicators import (
    MULTIPLE_HISTORY, hma_signal, multiple_signal, two_ema_signal,
)
from trading_bot.utils import candles as candle_selection
from trading_bot.utils.candles import completed_closes, expected_start

UTC = timezone.utc
ORIGIN = datetime(2026, 1, 1, tzinfo=UTC)
B = datetime(2026, 11, 17, 10, 30, tzinfo=UTC)  # A Tuesday, 10:30 UTC.
FORMING_CLOSE = 99.0  # The forming candle's close: never in any indicator input.


def step(timeframe):
    return timedelta(minutes=MINUTES[timeframe])


def floor(moment, timeframe):
    return expected_start(timeframe, moment) + step(timeframe)


def tag(start):
    """Each close identifies its candle: its start in hours since ORIGIN."""
    return (start - ORIGIN).total_seconds() / 3600


def rows(timeframe, newest, count, *, forming=True, calendar=False):
    """``count`` broker rows ending with the candle starting at ``newest``. With
    ``forming`` that newest candle is the one still forming (close FORMING_CLOSE).
    With ``calendar`` only slots the FX calendar trades are listed (weekend gaps)."""
    starts, start = [], newest
    while len(starts) < count:
        if not calendar or slot_expected(start, step(timeframe)):
            starts.append(start)
        start -= step(timeframe)
    starts.reverse()
    return {"prices": [{"snapshotTimeUTC": s.replace(tzinfo=None).isoformat(),
                        "snapshotTime": "private-marker-local-time",
                        "closePrice": {"ask": FORMING_CLOSE if forming and s == newest else tag(s)}}
                       for s in starts]}


class Api:
    """Read-only broker stub: ``serve(timeframe, count)`` returns the payload."""

    def __init__(self, serve):
        self.serve, self.reads = serve, []

    def getHistoricalPrices(self, symbol, timeframe, count):
        self.reads.append((symbol, timeframe, count))
        return self.serve(timeframe, count), 200


def at_boundary(boundary, *, forming=True):
    """What Capital.com returns just after ``boundary``: every timeframe ends with its
    candle in progress (forming), or, with ``forming=False``, with the completed one."""
    def serve(timeframe, count):
        newest = floor(boundary, timeframe)
        if not forming:
            newest -= step(timeframe)
        return rows(timeframe, newest, count, forming=forming)
    return serve


def build(module, *argv):
    """The strategy a real ``main()`` hands to the shared engine, without running it."""
    with patch("trading_bot.execution.single_position.run") as run, \
            patch("sys.argv", [module.__name__, *argv]), redirect_stdout(io.StringIO()):
        module.main()
    return run.call_args.args[0]


def evaluate(case, strategy, api, boundary, level="DEBUG"):
    """``strategy.signal`` at ``boundary``; returns (value, joined log output)."""
    with case.assertLogs("trading_bot", level=level) as logs, redirect_stdout(io.StringIO()):
        logging.getLogger("trading_bot.tests").log(logging.getLevelName(level), "evaluate")
        value = strategy.signal(api, boundary)
    return value, "\n".join(logs.output)


def side(target):
    """Online targets as backtest targets: FLAT is no position."""
    return None if target == "FLAT" else target


class CompletedSelectionTests(unittest.TestCase):
    """``completed_closes(..., count=)``: the shared selection both strategies use."""

    def test_count_selects_exactly_the_newest_completed_closes(self):
        for forming in (True, False):
            with self.subTest(forming=forming), self.assertLogs("trading_bot", level="DEBUG") as logs:
                newest = B if forming else B - step("MINUTE_30")
                closes = completed_closes(rows("MINUTE_30", newest, 61, forming=forming),
                                          "MINUTE_30", B, count=60)
            self.assertEqual(closes, [tag(B - i * step("MINUTE_30")) for i in range(60, 0, -1)])
            self.assertNotIn(FORMING_CLOSE, closes)
            self.assertIn(f"forming_excluded={int(forming)} used=60", logs.output[-1])

    def test_selection_evidence_is_logged(self):
        with self.assertLogs("trading_bot", level="DEBUG") as logs:
            completed_closes(rows("HOUR_4", datetime(2026, 11, 17, 8, tzinfo=UTC), 211),
                             "HOUR_4", B, count=210)
        self.assertEqual(logs.output[-1],
                         "DEBUG:trading_bot.utils.candles:"
                         "Completed candles selected timeframe=HOUR_4 boundary_utc=2026-11-17T10:30:00+00:00 "
                         "latest_received_utc=2026-11-17T08:00:00+00:00 "
                         "latest_completed_utc=2026-11-17T04:00:00+00:00 "
                         "expected_completed_utc=2026-11-17T04:00:00+00:00 forming_excluded=1 used=210")
        assert_redacted(self, *logs.output)

    def test_too_few_completed_candles_skip_instead_of_shrinking_the_window(self):
        # 60 rows, one of them forming: 59 completed for a 60-close window.
        with self.assertLogs("trading_bot", level="WARNING") as logs:
            self.assertIsNone(completed_closes(rows("MINUTE_30", B, 60), "MINUTE_30", B, count=60))
        self.assertIn("reason=insufficient_completed_history timeframe=MINUTE_30", logs.output[0])
        self.assertIn("completed_candles=59 required=60", logs.output[0])

    def test_without_count_the_hma_selection_is_unchanged(self):
        with self.assertLogs("trading_bot", level="DEBUG"):
            self.assertEqual(len(completed_closes(rows("MINUTE_30", B, 48), "MINUTE_30", B)), 47)

    def test_a_delayed_response_never_brings_later_candles_into_this_boundary(self):
        on_time = rows("MINUTE_5", B, 201)
        # The response arrived 12 minutes late: two more candles completed after B.
        late = rows("MINUTE_5", B + 2 * step("MINUTE_5"), 203)
        with self.assertLogs("trading_bot", level="DEBUG") as logs:
            expected = completed_closes(on_time, "MINUTE_5", B, count=200)
            self.assertEqual(completed_closes(late, "MINUTE_5", B, count=200), expected)
        self.assertIn("latest_received_utc=2026-11-17T10:40:00+00:00 "
                      "latest_completed_utc=2026-11-17T10:25:00+00:00", logs.output[-1])
        self.assertIn("forming_excluded=3 used=200", logs.output[-1])

    def test_boundary_examples_of_the_default_configuration(self):
        hour = lambda h, m=0: datetime(2026, 11, 17, h, m, tzinfo=UTC)
        self.assertEqual(expected_start("MINUTE_30", hour(10, 30)), hour(10))
        self.assertEqual(expected_start("HOUR_4", hour(10, 30)), hour(4))
        self.assertEqual(expected_start("HOUR_4", hour(11, 30)), hour(4))
        self.assertEqual(expected_start("HOUR_4", hour(12)), hour(8))
        self.assertEqual(expected_start("MINUTE_5", hour(10, 30)), hour(10, 25))

    def test_naive_and_offset_timestamps_are_utc(self):
        payload = rows("MINUTE_30", B, 3)
        payload["prices"][0]["snapshotTimeUTC"] += "+00:00"
        with self.assertLogs("trading_bot", level="DEBUG"):
            self.assertEqual(completed_closes(payload, "MINUTE_30", B.astimezone(timezone(timedelta(hours=8)))),
                             [tag(B - 2 * step("MINUTE_30")), tag(B - step("MINUTE_30"))])


class EmaHmaSignalTests(unittest.TestCase):
    """Default configuration: EMA 200/20 and HMA16 on MINUTE_5."""

    def setUp(self):
        self.strategy = build(ema_hma)

    def inputs(self, api, boundary=B):
        with patch.object(signals, "two_ema_signal", wraps=two_ema_signal) as ema, \
                patch.object(signals, "hma_signal", wraps=hma_signal) as hma:
            value, output = evaluate(self, self.strategy, api, boundary)
        return value, output, ema.call_args.args[0], hma.call_args.args[0]

    def test_forming_candle_is_excluded_from_the_ema_and_the_hma(self):
        api = Api(at_boundary(B))
        value, output, ema, hma = self.inputs(api)
        newest = tag(B - step("MINUTE_5"))  # 10:25-10:30, completed at the boundary.
        self.assertEqual((len(ema), ema[-1], len(hma), hma[-1]), (200, newest, 48, newest))
        self.assertNotIn(FORMING_CLOSE, ema + hma)
        self.assertEqual(ema[-48:], hma)  # Both from one series, aligned to one boundary.
        self.assertEqual(api.reads, [("EURUSD", "MINUTE_5", 201)])  # One read, warm-up + 1.
        self.assertIn("timeframe=MINUTE_5 boundary_utc=2026-11-17T10:30:00+00:00", output)
        self.assertIn("forming_excluded=1 used=200", output)
        self.assertEqual(value, ("BUY", "BUY"))

    def test_a_response_of_completed_candles_only_gives_the_same_inputs(self):
        forming = self.inputs(Api(at_boundary(B)))
        completed = self.inputs(Api(at_boundary(B, forming=False)))
        self.assertEqual((completed[0], completed[2], completed[3]), (forming[0], forming[2], forming[3]))
        self.assertIn("forming_excluded=0 used=200", completed[1])

    def test_missing_expected_candle_skips_the_cycle(self):
        cases = {
            # The broker has not published 10:25-10:30 yet (delayed publication).
            "not_yet_published": lambda tf, n: rows(tf, B - 2 * step(tf), n, forming=False),
            # Only the forming candle follows a gap.
            "gap_before_forming": lambda tf, n: {"prices": rows(tf, B - 2 * step(tf), n - 1, forming=False)
                                                 ["prices"] + rows(tf, B, 1)["prices"]},
        }
        for name, serve in cases.items():
            with self.subTest(case=name):
                value, output = evaluate(self, self.strategy, Api(serve), B)
                self.assertIsNone(value)
                self.assertIn("reason=expected_candle_missing timeframe=MINUTE_5", output)
                self.assertIn("latest_completed_candle_utc=2026-11-17T10:20:00+00:00", output)

    def test_delayed_publication_decides_once_the_candle_is_published(self):
        # A candle whose interval ended by the boundary is complete, however the broker
        # labels it; a delayed publication is one the response does not contain yet.
        lagging = Api(lambda tf, n: rows(tf, B - 2 * step(tf), n, forming=False))
        self.assertIsNone(evaluate(self, self.strategy, lagging, B, "WARNING")[0])
        later = B + step("MINUTE_5")
        value, output, ema, _ = self.inputs(Api(at_boundary(later)), later)
        self.assertEqual(ema[-1], tag(B))
        self.assertIsNotNone(value)

    def test_insufficient_completed_history_skips_the_cycle(self):
        for count, completed in ((200, 199), (150, 149)):
            with self.subTest(rows=count):
                value, output = evaluate(self, self.strategy, Api(lambda tf, n: rows(tf, B, count)), B, "WARNING")
                self.assertIsNone(value)
                self.assertIn(f"completed_candles={completed} required=200", output)

    def test_online_signals_equal_the_backtest_on_identical_completed_candles(self):
        candles = consecutive(walk(700, 41), "MINUTE_5")
        backtest = EmaHmaStrategy()
        decided = differs = 0
        for k in range(backtest.warmup - 1, len(candles) - 1, 3):
            broker = FakeBroker({"MINUTE_5": lambda i: forming_after(candles, i, "MINUTE_5")}, {"k": k})
            with self.assertLogs("trading_bot", level="DEBUG"), redirect_stdout(io.StringIO()):
                value = self.strategy.signal(broker, candles[k].end)
            closes = [float(c.prices.close) for c in candles[:k + 1]]
            # Independent of the shared function: the indicator rules on the windows.
            self.assertEqual(value, (two_ema_signal(closes[-200:], 200, 20), hma_signal(closes[-48:], 16)))
            window = candles[k + 1 - backtest.warmup:k + 1]
            for position in (None, "BUY", "SELL"):
                self.assertEqual(side(ema_hma.target(value, position)), backtest.target(window, position))
            forming = [float(c.prices.close) for c in forming_after(candles, k, "MINUTE_5")]
            differs += value != (two_ema_signal(forming[-200:], 200, 20), hma_signal(forming[-48:], 16))
            decided += 1
        self.assertGreater(decided, 150)
        self.assertGreater(differs, 0)  # The old forming-candle inputs would have differed.


class MultipleHmaSignalTests(unittest.TestCase):
    """Default configuration: HOUR_4 vote, HMA20 on MINUTE_30."""

    def setUp(self):
        self.strategy = build(multiple_hma)

    def inputs(self, api, boundary=B, strategy=None):
        with patch.object(signals, "multiple_signal", wraps=multiple_signal) as vote, \
                patch.object(signals, "hma_signal", wraps=hma_signal) as hma:
            value, output = evaluate(self, strategy or self.strategy, api, boundary)
        return value, output, vote.call_args.args[0], hma.call_args.args[0]

    def test_forming_short_and_long_term_candles_are_excluded(self):
        api = Api(at_boundary(B))
        value, output, vote, hma = self.inputs(api)
        self.assertEqual((len(vote), vote[-1]), (210, tag(datetime(2026, 11, 17, 4, tzinfo=UTC))))
        self.assertEqual((len(hma), hma[-1]), (60, tag(datetime(2026, 11, 17, 10, tzinfo=UTC))))
        self.assertNotIn(FORMING_CLOSE, vote + hma)
        self.assertEqual(api.reads, [("EURUSD", "HOUR_4", 211), ("EURUSD", "MINUTE_30", 61)])
        self.assertIn("timeframe=HOUR_4 boundary_utc=2026-11-17T10:30:00+00:00 "
                      "latest_received_utc=2026-11-17T08:00:00+00:00 "
                      "latest_completed_utc=2026-11-17T04:00:00+00:00", output)
        self.assertEqual(value, ("BUY", "BUY"))

    def test_long_term_candle_is_reused_between_boundaries_and_used_from_its_completion(self):
        hour = lambda h, m=0: datetime(2026, 11, 17, h, m, tzinfo=UTC)
        newest = {}
        for boundary in [hour(8, 30) + i * step("MINUTE_30") for i in range(9)]:  # 08:30 .. 12:30
            for forming in (True, False):
                _, _, vote, hma = self.inputs(Api(at_boundary(boundary, forming=forming)), boundary)
                newest.setdefault(boundary, set()).add(vote[-1])
                self.assertEqual(hma[-1], tag(boundary - step("MINUTE_30")))
        self.assertEqual({b.strftime("%H:%M"): v for b, v in newest.items()}, {
            **{f"{h:02d}:{m:02d}": {tag(hour(4))} for h, m in
               ((8, 30), (9, 0), (9, 30), (10, 0), (10, 30), (11, 0), (11, 30))},
            "12:00": {tag(hour(8))}, "12:30": {tag(hour(8))}})

    def test_delayed_long_term_publication_skips_until_the_candle_is_available(self):
        noon = datetime(2026, 11, 17, 12, tzinfo=UTC)
        # At 12:00 the broker still ends its 4H history with 04:00-08:00 (not published).
        lagging = Api(lambda tf, n: rows(tf, noon - 2 * step(tf), n, forming=False) if tf == "HOUR_4"
                      else at_boundary(noon)(tf, n))
        value, output = evaluate(self, self.strategy, lagging, noon)
        self.assertIsNone(value)
        self.assertIn("reason=expected_candle_missing timeframe=HOUR_4", output)
        self.assertIn("Candle selection failed timeframe=HOUR_4 boundary_utc=2026-11-17T12:00:00", output)
        self.assertEqual([r[1] for r in lagging.reads], ["HOUR_4"])  # Nothing else is read.
        # Published, but no 12:00 candle yet: 08:00-12:00 is the newest and is used.
        _, _, vote, _ = self.inputs(Api(at_boundary(noon, forming=False)), noon)
        self.assertEqual(vote[-1], tag(noon - step("HOUR_4")))

    def test_missing_expected_short_or_long_term_candle_skips_the_cycle(self):
        for missing in ("MINUTE_30", "HOUR_4"):
            serve = lambda tf, n, _m=missing: (rows(tf, floor(B, tf) - 2 * step(tf), n, forming=False)
                                               if tf == _m else at_boundary(B)(tf, n))
            with self.subTest(missing=missing):
                value, output = evaluate(self, self.strategy, Api(serve), B, "WARNING")
                self.assertIsNone(value)
                self.assertIn(f"reason=expected_candle_missing timeframe={missing}", output)

    def test_insufficient_long_term_history_skips_the_cycle(self):
        serve = lambda tf, n: rows(tf, floor(B, tf), 210 if tf == "HOUR_4" else n)
        value, output = evaluate(self, self.strategy, Api(serve), B, "WARNING")
        self.assertIsNone(value)
        self.assertIn("timeframe=HOUR_4", output)
        self.assertIn("completed_candles=209 required=210", output)

    def test_weekend_reopening_waits_for_the_first_completed_long_term_candle(self):
        # Shapes observed on DEMO for 2026-12-06: reopening at 22:00 UTC, and the Sunday
        # 20:00 HOUR_4 candle holds 22:00-24:00. Friday's last 4H candle is 20:00-22:00.
        sunday = datetime(2026, 12, 6, tzinfo=UTC)
        serve = lambda boundary: (lambda tf, n: rows(tf, floor(boundary, tf), n, calendar=True))
        for minute in (30, 60, 90):  # 22:30, 23:00, 23:30: the Sunday 4H candle is forming.
            boundary = sunday + timedelta(hours=22, minutes=minute)
            with self.subTest(boundary=boundary):
                value, output = evaluate(self, self.strategy, Api(serve(boundary)), boundary)
                self.assertIsNone(value)
                self.assertIn("reason=expected_candle_missing timeframe=HOUR_4", output)
                self.assertIn("latest_completed_candle_utc=2026-12-04T20:00:00", output)
        monday = sunday + timedelta(days=1)
        value, _, vote, hma = self.inputs(Api(serve(monday)), monday)
        self.assertEqual(vote[-2:], [tag(sunday - timedelta(hours=28)), tag(sunday + timedelta(hours=20))])
        self.assertEqual(hma[-1], tag(monday - step("MINUTE_30")))
        self.assertIsNotNone(value)

    def test_supported_timeframe_combinations(self):
        for short, long_ in (("MINUTE_30", "HOUR_4"), ("MINUTE_5", "HOUR"), ("MINUTE_15", "HOUR_4"),
                             ("MINUTE_30", "DAY"), ("MINUTE", "MINUTE_15"), ("MINUTE_30", "MINUTE_30")):
            strategy = build(multiple_hma, "--short_term", short, "--long_term", long_)
            start = datetime(2026, 11, 17, 22, tzinfo=UTC) - step(long_)
            boundaries = [start + i * step(short) for i in range(1, 2 * MINUTES[long_] // MINUTES[short] + 2)]
            for boundary in boundaries[::max(1, len(boundaries) // 12)]:
                with self.subTest(short=short, long=long_, boundary=boundary):
                    api = Api(at_boundary(boundary))
                    value, _, vote, hma = self.inputs(api, boundary, strategy)
                    self.assertEqual(vote[-1], tag(expected_start(long_, boundary)))
                    self.assertLessEqual(expected_start(long_, boundary) + step(long_), boundary)
                    self.assertGreater(expected_start(long_, boundary) + 2 * step(long_), boundary)
                    self.assertEqual(hma[-1], tag(boundary - step(short)))
                    self.assertEqual((len(vote), len(hma)), (210, 60))
                    self.assertEqual(api.reads, [("EURUSD", long_, 211), ("EURUSD", short, 61)])

    def test_online_signals_equal_the_backtest_on_identical_completed_candles(self):
        backtest = MultipleHmaStrategy()
        history = thirty(TUESDAY - timedelta(days=50), backtest.warmup + 60)
        decided = 0
        for k in range(backtest.warmup - 1, len(history) - 1, 5):
            frames = {
                "MINUTE_30": lambda i: forming_after(history, i, "MINUTE_30"),
                "HOUR_4": lambda i: completed_aggregates(history[:i + 1], "HOUR_4", as_of=history[i].end)
                + (forming_aggregate(history, i, "HOUR_4"),),
            }
            broker = FakeBroker(frames, {"k": k})
            boundary = history[k].end
            with self.assertLogs("trading_bot", level="DEBUG"), redirect_stdout(io.StringIO()):
                value = self.strategy.signal(broker, boundary)
            window = history[k + 1 - backtest.warmup:k + 1]
            if boundary.weekday() == 6:
                continue  # Reopening boundaries are covered by the weekend test.
            long_term = backtest.long_term_closes(window)
            self.assertEqual(value, (multiple_signal(long_term),
                                     hma_signal([float(c.prices.close) for c in window[-60:]], 20)))
            for position in (None, "BUY", "SELL"):
                self.assertEqual(side(multiple_hma.target(value, position)), backtest.target(window, position))
            decided += 1
        self.assertGreater(decided, 8)


class RawBroker(FakeBroker):
    """FakeBroker serving raw payloads per cycle: ``payloads[k](timeframe, count)``."""

    def __init__(self, payloads, clock, on_read=None):
        super().__init__({}, clock)
        self.payloads, self.on_read = payloads, on_read

    def getHistoricalPrices(self, symbol, timeframe, count):
        self.calls += 1
        self.reads.append((self.clock["k"], timeframe, count))
        if self.on_read:
            self.on_read()
        return self.payloads[self.clock["k"]](timeframe, count), 200


class ExecutionSafetyTests(unittest.TestCase):
    """The real strategy modules through the shared engine."""

    MODULES = {ema_hma: ("MINUTE_5", "ema_hma_signals"), multiple_hma: ("MINUTE_30", "multiple_hma_signals")}

    def drive(self, module, boundaries, payloads, *, pairs=(), late=timedelta(seconds=2), on_read=None):
        clock, now = {"k": -1}, [boundaries[0] - timedelta(minutes=1)]
        broker = RawBroker(payloads, clock, on_read and (lambda: on_read(now)))

        def wait(*args, **kwargs):
            if clock["k"] + 1 >= len(boundaries):
                raise StopLoop
            clock["k"] += 1
            now[0] = boundaries[clock["k"]] + late
            return boundaries[clock["k"]]

        pair = self.MODULES[module][1]
        with ExitStack() as stack:
            stack.enter_context(patch("sys.argv", [module.__name__, "--days", "7"]))
            stack.enter_context(patch.object(module, "create_trading_api", return_value=broker))
            stack.enter_context(patch.object(module, "wait_until_targets", side_effect=wait))
            stack.enter_context(patch("trading_bot.utils.network_recovery._utc_now",
                                      side_effect=lambda: now[0]))
            decisions = stack.enter_context(patch.object(signals, pair, side_effect=list(pairs)))
            stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(io.StringIO()))
            logs = stack.enter_context(self.assertLogs("trading_bot", level="DEBUG"))
            logging.getLogger("trading_bot.tests").info("scenario start")
            with self.assertRaises(StopLoop):
                module.main()
        return broker, decisions, "\n".join(logs.output)

    def boundaries(self, module, count):
        timeframe = self.MODULES[module][0]
        return [B + i * step(timeframe) for i in range(count)]

    def test_invalid_candle_inputs_never_open_close_or_reverse(self):
        def invalid(boundary, kind):
            def serve(tf, n):
                good = at_boundary(boundary)(tf, n)
                if kind == "malformed":
                    good["prices"][-2].pop("closePrice")
                elif kind == "duplicate":
                    good["prices"][-1]["snapshotTimeUTC"] = good["prices"][-2]["snapshotTimeUTC"]
                elif kind == "unordered":
                    good["prices"][-2], good["prices"][-3] = good["prices"][-3], good["prices"][-2]
                elif kind == "non_finite":
                    good["prices"][-2]["closePrice"]["ask"] = float("inf")
                elif kind == "missing":
                    return rows(tf, floor(boundary, tf) - 2 * step(tf), n, forming=False)
                elif kind == "insufficient":
                    return rows(tf, floor(boundary, tf), n // 2)
                elif kind == "empty":
                    return {"prices": []}
                elif kind == "error_body":
                    return {"errorCode": "error.invalid.from"}
                elif kind in ("misaligned_latest", "misaligned_history"):  # Review finding 1.
                    row = good["prices"][-2 if kind == "misaligned_latest" else 5]
                    start = datetime.fromisoformat(row["snapshotTimeUTC"]) - step(tf) / 2
                    row["snapshotTimeUTC"] = start.isoformat()
                return good
            return serve

        kinds = ("malformed", "duplicate", "unordered", "non_finite", "missing", "insufficient",
                 "empty", "error_body", "misaligned_latest", "misaligned_history")
        for module in self.MODULES:
            with self.subTest(strategy=module.__name__):
                boundaries = self.boundaries(module, len(kinds) + 2)
                payloads = ([at_boundary(boundaries[0])]
                            + [invalid(b, kind) for b, kind in zip(boundaries[1:], kinds)]
                            + [at_boundary(boundaries[-1])])
                # Agreement opens BUY; a disagreement would close it, if it were decided.
                broker, decisions, output = self.drive(
                    module, boundaries, payloads, pairs=[("BUY", "BUY"), ("BUY", "SELL")])
                # Only the two valid boundaries decided; the invalid ones changed nothing.
                self.assertEqual(decisions.call_count, 2)
                self.assertEqual([(k, side) for _, k, side in broker.orders],
                                 [(0, "BUY"), (len(kinds) + 1, "CLOSE")])
                self.assertEqual(output.count("Scheduled cycle skipped reason="), len(kinds))
                self.assertEqual(output.count("reason=misaligned_candle_data"), 2)
                self.assertNotIn("Error in main loop", output)

    def test_unavailable_signal_data_never_closes_an_owned_position(self):
        for module in self.MODULES:
            with self.subTest(strategy=module.__name__):
                boundaries = self.boundaries(module, 4)
                lagging = lambda tf, n, _b=boundaries[1]: rows(tf, floor(_b, tf) - 2 * step(tf), n,
                                                              forming=False)
                payloads = [at_boundary(boundaries[0]), lagging, lagging, at_boundary(boundaries[3])]
                broker, decisions, output = self.drive(
                    module, boundaries, payloads, pairs=[("BUY", "BUY"), ("SELL", "SELL")])
                self.assertEqual([side for _, _, side in broker.orders], ["BUY"])
                self.assertEqual(broker.side(), "BUY")  # Agreement on SELL holds, as before.
                self.assertEqual(decisions.call_count, 2)
                self.assertIn("reason=expected_candle_missing", output)

    def test_stale_cycles_read_nothing_and_order_nothing(self):
        for module in self.MODULES:
            with self.subTest(strategy=module.__name__):
                boundaries = self.boundaries(module, 3)
                broker, decisions, output = self.drive(
                    module, boundaries, [at_boundary(b) for b in boundaries],
                    pairs=[("BUY", "BUY")] * 3, late=timedelta(seconds=121))
                self.assertEqual((broker.reads, broker.orders, decisions.call_count), ([], [], 0))
                self.assertEqual(output.count("reason=stale_boundary stage=cycle_start"), 3)

    def test_a_signal_that_becomes_stale_during_a_slow_read_sends_no_order(self):
        def slow(now):
            now[0] += timedelta(seconds=200)  # The broker answers 200 s late.

        for module in self.MODULES:
            with self.subTest(strategy=module.__name__):
                boundaries = self.boundaries(module, 2)
                broker, decisions, output = self.drive(
                    module, boundaries, [at_boundary(b) for b in boundaries],
                    pairs=[("BUY", "BUY")] * 2, on_read=slow)
                self.assertEqual(broker.orders, [])
                # Each boundary decided, then was too late to send its order.
                self.assertEqual(output.count("reason=stale_boundary stage=order"), 2)
                self.assertEqual(decisions.call_count, 2)


class MultipleHmaRecoveryTests(unittest.TestCase):
    """The real client, scheduler and supervisor, with Capital-shaped candles."""

    def test_outage_pauses_recovers_and_never_replays_or_duplicates(self):
        start = datetime(2026, 11, 17, 21, 50, 0)
        at = lambda hour, minute, day=17: datetime(2026, 11, day, hour, minute)
        clock = FakeClock(start)
        broker = Broker(clock)
        broker.outages.append((at(22, 20), at(23, 10)))
        stdout, stderr = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            broker_patches(stack, broker, clock)
            stack.enter_context(patch("sys.argv", [
                "multiple_hma.py", "--verbose", "--network-retry-jitter", "0", "--cycles", "3", "--days", "7",
                "--short_term", "MINUTE_30", "--long_term", "HOUR_4", "--hma_period", "8"]))
            stack.enter_context(redirect_stdout(stdout))
            stack.enter_context(redirect_stderr(stderr))
            logs = stack.enter_context(self.assertLogs("trading_bot", level="DEBUG"))
            logging.getLogger("trading_bot.tests").info("scenario start")
            multiple_hma.main()
        output = "\n".join(logs.output)
        assert_redacted(self, output, stdout.getvalue(), stderr.getvalue())
        boundaries = sorted({t.replace(second=0) for t in broker.times("get", "/api/v1/prices/EURUSD")})
        # 22:30 and 23:00 fell inside the outage and are never replayed.
        self.assertEqual(boundaries, [at(22, 0), at(23, 30), at(0, 0, day=18)])
        self.assertEqual(broker.count("post", "/api/v1/positions"), 1)
        self.assertEqual(len(broker.positions), 1)
        self.assertEqual(output.count("Completed candles selected timeframe=HOUR_4"), 3)
        self.assertIn("forming_excluded=1 used=210", output)
        for event in ("Trading paused reason=dns_resolution_failed", "Scheduled trading resumed",
                      "Order confirmed operation=open", "Position ownership recorded"):
            self.assertIn(event, output)


def stamped(timeframe, starts, *, forming=None):
    """Broker rows at arbitrary ``starts`` (oldest first), plus an optional forming row."""
    starts = list(starts) + ([forming] if forming else [])
    return {"prices": [{"snapshotTimeUTC": s.replace(tzinfo=None).isoformat(),
                        "closePrice": {"ask": FORMING_CLOSE if s == forming else tag(s)}}
                       for s in starts]}


def grid(newest, timeframe, count):
    return [newest - i * step(timeframe) for i in range(count - 1, -1, -1)]


class StrictAlignmentTests(unittest.TestCase):
    """Review finding 1: the fixed-length windows (``aligned=True``) accept only
    candles on their UTC timeframe grid, and the newest must be the expected one."""

    def select(self, payload, timeframe, boundary, count, *, aligned=True):
        with self.assertLogs("trading_bot", level="DEBUG") as logs:
            logging.getLogger("trading_bot.tests").info("select")
            closes = completed_closes(payload, timeframe, boundary, count=count, aligned=aligned)
        return closes, "\n".join(logs.output)

    def test_review_example_at_a_10_30_minute_30_boundary(self):
        half = step("MINUTE_30")
        cases = {  # newest completed candle start -> expected outcome at 10:30
            datetime(2026, 11, 17, 9, 30, tzinfo=UTC): "reason=expected_candle_missing",  # stale
            datetime(2026, 11, 17, 9, 45, tzinfo=UTC): "reason=misaligned_candle_data",
            datetime(2026, 11, 17, 10, 0, tzinfo=UTC): None,  # accepted
        }
        for newest, outcome in cases.items():
            with self.subTest(newest=newest.time()):
                history = grid(newest.replace(minute=0 if newest.minute < 30 else 30) - half, "MINUTE_30", 10)
                starts = [s for s in history if s < newest] + [newest]
                payload = stamped("MINUTE_30", starts, forming=B)  # 10:30-11:00 is forming
                closes, output = self.select(payload, "MINUTE_30", B, 5)
                if outcome:
                    self.assertIsNone(closes)
                    self.assertIn(outcome, output)
                else:
                    self.assertEqual(closes[-1], tag(newest))
                    self.assertNotIn(FORMING_CLOSE, closes)  # forming 10:30 excluded
                    self.assertIn("forming_excluded=1 used=5", output)

    def test_misaligned_latest_is_accepted_only_without_the_strict_policy(self):
        # The pre-review rule (hma, unchanged) accepts 09:45-10:15 at 10:30; strict does not.
        starts = grid(datetime(2026, 11, 17, 9, 0, tzinfo=UTC), "MINUTE_30", 6)
        payload = stamped("MINUTE_30", starts + [datetime(2026, 11, 17, 9, 45, tzinfo=UTC)])
        loose, _ = self.select(payload, "MINUTE_30", B, 5, aligned=False)
        self.assertEqual(loose[-1], tag(datetime(2026, 11, 17, 9, 45, tzinfo=UTC)))
        strict, output = self.select(payload, "MINUTE_30", B, 5)
        self.assertIsNone(strict)
        self.assertIn("reason=misaligned_candle_data timeframe=MINUTE_30", output)
        self.assertIn("Candle selection failed timeframe=MINUTE_30 boundary_utc=2026-11-17T10:30:00+00:00 "
                      "latest_completed_candle_utc=2026-11-17T09:45:00+00:00", output)

    def test_misaligned_candle_inside_the_window_skips_outside_it_does_not_matter(self):
        starts = grid(datetime(2026, 11, 17, 10, 0, tzinfo=UTC), "MINUTE_30", 12)
        for index, inside in ((8, True), (0, False)):  # window = newest 10 of 12 completed
            with self.subTest(index=index):
                shifted = list(starts)
                shifted[index] += timedelta(minutes=10)
                closes, output = self.select(stamped("MINUTE_30", shifted, forming=B), "MINUTE_30", B, 10)
                if inside:
                    self.assertIsNone(closes)
                    self.assertIn("reason=misaligned_candle_data", output)
                else:
                    self.assertEqual(closes, [tag(s) for s in starts[2:]])

    def test_sub_second_and_offset_timestamps(self):
        starts = grid(datetime(2026, 11, 17, 10, 0, tzinfo=UTC), "MINUTE_30", 6)
        payload = stamped("MINUTE_30", starts, forming=B)
        payload["prices"][3]["snapshotTimeUTC"] = (starts[3] + timedelta(milliseconds=500)).replace(
            tzinfo=None).isoformat()
        closes, output = self.select(payload, "MINUTE_30", B, 5)
        self.assertIsNone(closes)
        self.assertIn("reason=misaligned_candle_data", output)
        # An explicit offset that is on the UTC grid is aligned (10:00Z written as 18:00+08:00).
        payload = stamped("MINUTE_30", starts, forming=B)
        payload["prices"][-2]["snapshotTimeUTC"] = "2026-11-17T18:00:00+08:00"
        closes, _ = self.select(payload, "MINUTE_30", B, 5)
        self.assertEqual(len(closes), 5)
        for bad in ("2026-11-17", "not a time", None):
            with self.subTest(bad=bad):
                payload = stamped("MINUTE_30", starts, forming=B)
                payload["prices"][-2]["snapshotTimeUTC"] = bad
                closes, output = self.select(payload, "MINUTE_30", B, 5)
                self.assertIsNone(closes)
                self.assertRegex(output, "reason=(invalid|misaligned)_candle_data")

    def test_exact_higher_timeframe_completion_boundaries(self):
        noon = datetime(2026, 11, 17, 12, tzinfo=UTC)
        eight = datetime(2026, 11, 17, 8, tzinfo=UTC)
        cases = (  # (boundary, newest completed HOUR_4 start, forming start, outcome)
            (noon, eight, noon, eight),                                  # completes exactly at 12:00
            (noon, eight - step("HOUR_4"), None, "expected_candle_missing"),  # 08:00 not yet published
            (noon - timedelta(minutes=30), eight - step("HOUR_4"), eight, eight - step("HOUR_4")),
            (noon, datetime(2026, 11, 17, 6, tzinfo=UTC), None, "misaligned_candle_data"),
        )
        for boundary, newest, forming, outcome in cases:
            with self.subTest(boundary=boundary.time(), newest=newest.time()):
                starts = grid(newest, "HOUR_4", 210) if newest.hour % 4 == 0 else (
                    grid(eight - step("HOUR_4"), "HOUR_4", 209) + [newest])
                closes, output = self.select(stamped("HOUR_4", starts, forming=forming),
                                             "HOUR_4", boundary, 210)
                if isinstance(outcome, str):
                    self.assertIsNone(closes)
                    self.assertIn(f"reason={outcome}", output)
                else:
                    self.assertEqual(closes[-1], tag(outcome))
        # DAY candles start at 00:00 UTC.
        day = datetime(2026, 11, 17, tzinfo=UTC)
        closes, _ = self.select(stamped("DAY", grid(day - step("DAY"), "DAY", 20), forming=day),
                                "DAY", day + timedelta(hours=10), 20)
        self.assertEqual(closes[-1], tag(day - step("DAY")))

    def test_market_closure_gaps_between_aligned_candles_are_legitimate(self):
        monday = datetime(2026, 11, 23, 0, 30, tzinfo=UTC)  # first boundaries after a weekend
        for timeframe, count in (("MINUTE_30", 200), ("MINUTE_5", 400), ("HOUR", 100)):
            with self.subTest(timeframe=timeframe):
                payload = rows(timeframe, floor(monday, timeframe), count + 1, calendar=True)
                starts = [datetime.fromisoformat(r["snapshotTimeUTC"]) for r in payload["prices"]]
                self.assertTrue(any(b - a > timedelta(days=1) for a, b in zip(starts, starts[1:])))
                closes, output = self.select(payload, timeframe, monday, count)
                self.assertEqual(len(closes), count)
                self.assertIn(f"used={count}", output)

    def test_both_strategies_skip_misaligned_inputs_and_accept_aligned_ones(self):
        for module, timeframes in ((ema_hma, ("MINUTE_5",)), (multiple_hma, ("HOUR_4", "MINUTE_30"))):
            strategy = build(module)
            with self.subTest(strategy=module.__name__, case="aligned"):
                value, output = evaluate(self, strategy, Api(at_boundary(B)), B)
                self.assertIsNotNone(value)
                self.assertNotIn("misaligned", output)
            for timeframe in timeframes:
                with self.subTest(strategy=module.__name__, case=f"misaligned {timeframe}"):
                    def serve(tf, n, timeframe=timeframe):
                        payload = at_boundary(B)(tf, n)
                        if tf == timeframe:
                            row = payload["prices"][-2]
                            row["snapshotTimeUTC"] = (datetime.fromisoformat(row["snapshotTimeUTC"])
                                                      - step(tf) / 2).isoformat()
                        return payload
                    value, output = evaluate(self, strategy, Api(serve), B)
                    self.assertIsNone(value)
                    self.assertIn(f"reason=misaligned_candle_data timeframe={timeframe}", output)

    def test_hma_selection_keeps_its_previous_rule(self):
        # hma calls completed_closes without the strict policy: the result is unchanged,
        # including a misaligned newest candle that ended within the last period.
        hma = importlib.import_module("trading_bot.strategies.hma")
        strategy = build(hma)

        def serve(tf, n):
            payload = rows(tf, B - step(tf), n - 1, forming=False)
            payload["prices"].append({"snapshotTimeUTC": "2026-11-17T09:45:00",
                                      "closePrice": {"ask": tag(B - step(tf))}})
            payload["prices"].pop(-2)
            return payload
        value, output = evaluate(self, strategy, Api(serve), B)
        self.assertIn(value, ("BUY", "SELL"))
        self.assertIn("latest_completed_utc=2026-11-17T09:45:00+00:00", output)
        self.assertNotIn("misaligned", output)


class HistoryLimitTests(unittest.TestCase):
    """Review finding 2: one Capital.com price request returns at most 1000 candles;
    the completed history (+1 for the forming candle) is checked before login."""

    def rejected(self, module, *argv):
        """Run the real ``main()``; it must exit with a CLI error before connecting."""
        err = io.StringIO()
        with patch("sys.argv", [module.__name__, *argv]), \
                patch.object(module, "create_trading_api") as connect, \
                patch("trading_bot.execution.single_position.run") as engine, \
                redirect_stdout(io.StringIO()), redirect_stderr(err), \
                self.assertRaises(SystemExit) as raised:
            module.main()
        self.assertEqual(raised.exception.code, 2)
        connect.assert_not_called()  # No authentication, so no broker request or order.
        engine.assert_not_called()
        return err.getvalue()

    def test_the_api_limit_is_the_client_limit(self):
        from trading_bot.api.markets import MAX_HISTORICAL_PRICES, MarketsAPI
        from trading_bot.strategies.indicators import check_completed_history, completed_history_request

        self.assertEqual(MAX_HISTORICAL_PRICES, 1000)
        client = MarketsAPI()
        client._api_call = lambda *a, **k: ({}, 200)
        client.getHistoricalPrices("EURUSD", "MINUTE_5", 1000)  # exactly the limit: allowed
        with self.assertRaises(ValueError):
            client.getHistoricalPrices("EURUSD", "MINUTE_5", 1001)
        for count, allowed in ((500, True), (998, True), (999, True), (1000, False), (5000, False)):
            with self.subTest(count=count):
                self.assertEqual(completed_history_request(count), count + 1)
                if allowed:
                    check_completed_history(count, "test")
                else:
                    with self.assertRaisesRegex(ValueError, "at most 1000 candles per request"):
                        check_completed_history(count, "test")

    def test_defaults_and_largest_valid_configurations_are_accepted(self):
        for module, argv, reads in (
                (ema_hma, [], {("MINUTE_5", 201)}),
                (ema_hma, ["--long_period", "999"], {("MINUTE_5", 1000)}),  # exactly 1000
                (ema_hma, ["--hma_period", "333"], {("MINUTE_5", 1000)}),
                (multiple_hma, [], {("HOUR_4", 211), ("MINUTE_30", 61)}),
                (multiple_hma, ["--hma_period", "333"], {("HOUR_4", 211), ("MINUTE_30", 1000)})):
            with self.subTest(module=module.__name__, argv=argv):
                strategy = build(module, *argv)
                self.assertEqual(set(strategy.probes), reads)
                self.assertTrue(all(n <= 1000 for _, n in strategy.probes))

    def test_excessive_history_is_rejected_before_authentication(self):
        for module, argv, needed in (
                (ema_hma, ["--long_period", "1000"], "needs 1000 completed candles, read as 1001"),
                (ema_hma, ["--long_period", "5000"], "needs 5000 completed candles"),
                (ema_hma, ["--hma_period", "334"], "needs 1002 completed candles"),
                (multiple_hma, ["--hma_period", "334"], "needs 1002 completed candles"),
                (multiple_hma, ["--hma_period", "1000", "--short_term", "MINUTE_5",
                                "--long_term", "HOUR"], "needs 3000 completed candles")):
            for mode in ([], ["--read-only"]):
                with self.subTest(module=module.__name__, argv=argv, mode=mode):
                    message = self.rejected(module, *argv, *mode)
                    self.assertIn(needed, message)
                    self.assertIn("at most 999 completed candles are supported online", message)
                    self.assertRegex(message, "use a smaller --long_period or --hma_period|"
                                              "use --hma_period 333 or less")

    def test_invalid_periods_are_rejected_before_authentication(self):
        for module, argv, message in (
                (ema_hma, ["--long_period", "0"], "EMA long period must be an integer of at least 2"),
                (ema_hma, ["--long_period", "-5"], "EMA long period must be an integer of at least 2"),
                (ema_hma, ["--short_period", "0"], "EMA short period must be an integer of at least 1"),
                (ema_hma, ["--short_period", "200"], "EMA short period must be shorter than the long"),
                (ema_hma, ["--hma_period", "1"], "HMA period must be an integer of at least 2"),
                (ema_hma, ["--hma_period", "0"], "HMA period must be an integer of at least 2"),
                (multiple_hma, ["--hma_period", "1"], "--hma_period must be an integer of at least 2"),
                (multiple_hma, ["--hma_period", "0"], "--hma_period must be an integer of at least 2"),
                (multiple_hma, ["--hma_period", "-3"], "--hma_period must be an integer of at least 2")):
            with self.subTest(module=module.__name__, argv=argv):
                self.assertIn(message, self.rejected(module, *argv))

    def test_live_mode_is_rejected_by_the_same_check_before_any_gate_or_login(self):
        # Parsing only: the error exits before the LIVE gate, credentials or any connection.
        with patch("trading_bot.config.trading_config.create_trading_api") as connect:
            for module in (ema_hma, multiple_hma):
                with self.subTest(module=module.__name__):
                    message = self.rejected(module, "--hma_period", "400", "--REAL")
                    self.assertIn("at most 999 completed candles", message)
        connect.assert_not_called()


class TimeframeCompatibilityTests(unittest.TestCase):
    """Review finding 3: online multiple-hma keeps accepting equal timeframes; the
    backtest requires a long term of at least twice the signal timeframe."""

    def test_online_and_backtest_timeframe_support(self):
        for short, long_, backtest in (("MINUTE_5", "HOUR", True), ("MINUTE_30", "HOUR_4", True),
                                       ("MINUTE_15", "MINUTE_30", True),
                                       ("MINUTE_30", "MINUTE_30", False), ("MINUTE_5", "MINUTE_5", False)):
            with self.subTest(short=short, long=long_):
                strategy = build(multiple_hma, "--short_term", short, "--long_term", long_)
                self.assertEqual({tf for tf, _ in strategy.probes}, {short, long_})
                if backtest:
                    MultipleHmaStrategy(long_term=long_, time_frame=short)
                else:
                    with self.assertRaisesRegex(ValueError, "at least twice"):
                        MultipleHmaStrategy(long_term=long_, time_frame=short)

    def test_equal_timeframes_decide_online_on_completed_candles(self):
        strategy = build(multiple_hma, "--short_term", "MINUTE_30", "--long_term", "MINUTE_30")
        api = Api(at_boundary(B))
        value, output = evaluate(self, strategy, api, B)
        self.assertEqual(sorted(api.reads), [("EURUSD", "MINUTE_30", 61), ("EURUSD", "MINUTE_30", 211)])
        self.assertEqual(value, signals.multiple_hma_signals(
            [tag(B - i * step("MINUTE_30")) for i in range(210, 0, -1)],
            [tag(B - i * step("MINUTE_30")) for i in range(60, 0, -1)], signals.MULTIPLE_HMA_HMA_PERIOD))
        self.assertEqual(output.count("forming_excluded=1"), 2)


class HmaUnchangedTests(unittest.TestCase):
    def test_hma_reads_and_selection_are_unchanged(self):
        strategy = build(importlib.import_module("trading_bot.strategies.hma"))
        api = Api(at_boundary(B))
        with patch.object(candle_selection, "completed_closes", wraps=completed_closes) as selection:
            value, output = evaluate(self, strategy, api, B)
        self.assertEqual(api.reads, [("EURUSD", "MINUTE_30", 48)])
        self.assertEqual(selection.call_args.kwargs, {})  # No fixed-length window.
        self.assertEqual(len(selection.call_args.args), 3)
        self.assertIn("forming_excluded=1 used=47", output)
        self.assertEqual(value, "BUY")
        self.assertEqual(strategy.probes, (("MINUTE_30", 48),))


if __name__ == "__main__":
    unittest.main()
