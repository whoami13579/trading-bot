"""Synthetic UTC two-hour bars through mocked online and historical entry points."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch
from zoneinfo import ZoneInfo

from test_donchian_cli import fixture
from trading_bot.api.candle_history import hour_two_request
from trading_bot.backtesting.cli import main as backtest
from trading_bot.backtesting.models import Candle, DataError, OHLC
from trading_bot.backtesting.providers.yahoo import YahooProvider
from trading_bot.backtesting.strategy import MultipleHmaStrategy
from trading_bot.backtesting.study_data import START
from trading_bot.backtesting.timeframes import HOUR_2, duration, resample
from trading_bot.strategies.indicators import completed_history
from trading_bot.tools.trade import main as trade
from trading_bot.utils.candles import hour_two_candles

UTC = timezone.utc
START_UTC = datetime(2026, 11, 17, tzinfo=UTC)
HOUR = timedelta(hours=1)


def bars(count, *, start=START_UTC, timeframe="HOUR"):
    result = []
    for index in range(count):
        price = 20 + index / 2
        bid = OHLC(price, price + 1, price - 2, price + 0.5)
        ask = OHLC(price + 0.5, price + 2, price - 1, price + 1)
        result.append(Candle(start + index * duration(timeframe), ask, "EURUSD",
                             timeframe, "capital", bid, ask))
    return result


def broker_rows(candles, tz=UTC):
    return {"prices": [
        {
            "snapshotTimeUTC": candle.timestamp.astimezone(tz).isoformat(),
            "snapshotTime": "ignored-local-timestamp",
            "lastTradedVolume": 123,
            **{f"{field}Price": {"bid": float(getattr(candle.bid, field)),
                                 "ask": float(getattr(candle.ask, field))}
               for field in ("open", "high", "low", "close")},
        }
        for candle in candles
    ]}


def trading_strategy(*args):
    with patch("trading_bot.execution.single_position.run") as run:
        trade(list(args))
    return run.call_args.args[0]


class HourTwoAggregationTests(unittest.TestCase):
    def test_independent_ohlc_and_equal_online_and_backtest_candles(self):
        hourly = bars(5)
        boundary = START_UTC + 4 * HOUR
        online = hour_two_candles(broker_rows(hourly), "EURUSD", boundary)
        self.assertEqual(online, resample(hourly, HOUR_2, completed_before=boundary))
        self.assertEqual([c.timestamp for c in online], [START_UTC, START_UTC + 2 * HOUR])
        self.assertEqual(online[0].bid, OHLC(20, 21.5, 18, 21))
        self.assertEqual(online[0].ask, OHLC(20.5, 22.5, 19, 21.5))
        self.assertEqual(online[0].prices, online[0].ask)
        self.assertEqual(online[0].observations, 2)

    def test_utc_even_hours_at_midnight_and_during_both_dst_transitions(self):
        ny = ZoneInfo("America/New_York")
        for start in (datetime(2026, 3, 8, 5, tzinfo=UTC),
                      datetime(2026, 11, 1, 3, tzinfo=UTC),
                      datetime(2026, 12, 31, 21, tzinfo=UTC)):
            with self.subTest(start=start):
                boundary = start + 6 * HOUR
                hourly = bars(7, start=start)
                online = hour_two_candles(broker_rows(hourly, ny), "EURUSD", boundary)
                self.assertEqual([c.timestamp for c in online], [start + HOUR, start + 3 * HOUR])
                self.assertEqual(online, resample(hourly, HOUR_2, completed_before=boundary))

    def test_weekend_holiday_and_session_edges_cannot_create_partial_pairs(self):
        friday = datetime(2026, 7, 3, 18, tzinfo=UTC)
        sunday = datetime(2026, 7, 5, 21, tzinfo=UTC)
        reopened = datetime(2026, 7, 7, 1, tzinfo=UTC)
        hourly = bars(3, start=friday) + bars(1, start=sunday) + bars(3, start=reopened)
        boundary = reopened + 3 * HOUR
        candles = hour_two_candles(broker_rows(hourly), "EURUSD", boundary)
        self.assertEqual([c.timestamp for c in candles], [friday, reopened + HOUR])
        self.assertEqual(candles, resample(hourly, HOUR_2, completed_before=boundary))

    def test_invalid_duplicate_and_conflicting_source_data_are_rejected(self):
        boundary = START_UTC + 4 * HOUR
        for field, value in (("snapshotTimeUTC", "invalid"),
                             ("snapshotTimeUTC", "2026-11-17T00:00:01Z"),
                             ("highPrice", {"bid": 10, "ask": 11}),
                             ("closePrice", {"bid": 21, "ask": float("nan")}),
                             ("lowPrice", {"ask": 19}),
                             ("openPrice", {"bid": 20.75, "ask": 20.5})):
            with self.subTest(field=field, value=value), self.assertRaises(DataError):
                payload = broker_rows(bars(4))
                payload["prices"][0][field] = value
                hour_two_candles(payload, "EURUSD", boundary)
        for conflicting in (False, True):
            with self.subTest(conflicting=conflicting), self.assertRaises(DataError):
                payload = broker_rows(bars(4))
                duplicate = dict(payload["prices"][0])
                if conflicting:
                    duplicate["closePrice"] = {"bid": 20, "ask": 20.5}
                payload["prices"].insert(1, duplicate)
                hour_two_candles(payload, "EURUSD", boundary)

    def test_finer_bars_need_every_slot_of_both_hours(self):
        finer = bars(8, timeframe="MINUTE_30")
        boundary = finer[-1].end
        expected = resample(resample(finer, "HOUR", completed_before=boundary),
                            HOUR_2, completed_before=boundary)
        self.assertEqual(resample(finer, HOUR_2, completed_before=boundary), expected)
        missing = finer[:1] + finer[2:]
        self.assertEqual(resample(missing, HOUR_2, completed_before=boundary), expected[1:])


class HourTwoOnlineTests(unittest.TestCase):
    def test_delayed_hour_skips_then_becomes_available_at_a_later_boundary(self):
        hourly = bars(5)
        first = START_UTC + 4 * HOUR
        api = Mock()
        api.getHistoricalPrices.side_effect = [
            (broker_rows(hourly[:3] + hourly[4:]), 200),  # 03:00 is still unavailable.
            (broker_rows(hourly), 200),
        ]
        with self.assertLogs("trading_bot", level="WARNING") as logs:
            self.assertIsNone(completed_history(api, "EURUSD", HOUR_2, 2, first))
        self.assertIn("expected_candle_missing", logs.output[0])
        self.assertEqual(completed_history(api, "EURUSD", HOUR_2, 2, first + HOUR / 2),
                         [21.5, 22.5])
        self.assertEqual(api.getHistoricalPrices.call_args_list, [call("EURUSD", "HOUR", 7)] * 2)

    def test_latest_pair_can_still_leave_insufficient_warmup(self):
        api = Mock()
        api.getHistoricalPrices.return_value = (broker_rows(bars(4)[1:]), 200)
        with self.assertLogs("trading_bot", level="WARNING") as logs:
            self.assertIsNone(completed_history(api, "EURUSD", HOUR_2, 2, START_UTC + 4 * HOUR))
        self.assertIn("completed_candles=1 required=2", logs.output[0])
        api.getHistoricalPrices.assert_called_once()

    def test_limits_and_explicit_schedule_are_checked_before_execution(self):
        self.assertEqual(hour_two_request(499), ("HOUR", 1000))
        with self.assertRaisesRegex(ValueError, "at most 1000"):
            hour_two_request(500)
        cases = [
            (("hma", "--time-frame", HOUR_2), "requires --schedule-time-frame"),
            (("hma", "--time-frame", HOUR_2, "--schedule-time-frame", HOUR_2), "invalid choice"),
            (("hma", "--time-frame", HOUR_2, "--schedule-time-frame", "MINUTE_30",
              "--hma-period", "167"), "at most 1000"),
            (("ema-hma", "--time_frame", HOUR_2, "--schedule-time-frame", "MINUTE_30",
              "--long_period", "500"), "at most 1000"),
            (("multiple-hma", "--short_term", HOUR_2), "requires --schedule-time-frame"),
        ]
        for args, message in cases:
            with self.subTest(args=args), redirect_stderr(StringIO()) as stderr, \
                    patch("trading_bot.execution.single_position.run") as run:
                with self.assertRaises(SystemExit) as error:
                    trade(["--strategy", *args])
                self.assertEqual(error.exception.code, 2)
                self.assertIn(message, stderr.getvalue())
                run.assert_not_called()

    def test_trading_strategies_send_native_probes_and_use_a_minute_schedule(self):
        for key, flags, probes in (
            ("hma", ["--time-frame", HOUR_2], (("HOUR", 122),)),
            ("ema-hma", ["--time_frame", HOUR_2], (("HOUR", 502),)),
            ("multiple-hma", ["--short_term", HOUR_2], (("HOUR_4", 211), ("HOUR", 152))),
        ):
            with self.subTest(key=key):
                strategy = trading_strategy("--strategy", key, *flags,
                                            "--schedule-time-frame", "MINUTE_30")
                self.assertEqual(strategy.schedule, [0, 30])
                self.assertEqual(strategy.probes, probes)

    def test_multiple_hma_uses_the_same_long_term_closes_online_and_in_backtest(self):
        online = trading_strategy("--strategy", "multiple-hma", "--short_term", "MINUTE_30",
                                  "--long_term", HOUR_2)
        historical = MultipleHmaStrategy(long_term=HOUR_2, time_frame="MINUTE_30")
        finer = bars(842, timeframe="MINUTE_30")
        # 840 half-hour bars give 210 complete pairs. The next hour is still forming.
        boundary = finer[-1].end - HOUR / 2
        hourly = resample(finer, "HOUR", completed_before=boundary + HOUR)
        api = Mock()
        api.getHistoricalPrices.side_effect = [
            (broker_rows(hourly), 200), (broker_rows(finer[-61:]), 200),
        ]
        with patch("trading_bot.strategies.signals.multiple_hma_signals",
                   return_value=("BUY", "BUY")) as calculate:
            self.assertEqual(online.signal(api, boundary), ("BUY", "BUY"))
        self.assertEqual(calculate.call_args.args[0], historical.long_term_closes(finer[:-1]))
        self.assertEqual(len(calculate.call_args.args[0]), 210)
        self.assertEqual(api.getHistoricalPrices.call_args_list,
                         [call("EURUSD", "HOUR", 527), call("EURUSD", "MINUTE_30", 61)])
        # The old pair is stale when the next pair is due but has a missing constituent.
        later = bars(1, start=boundary + HOUR, timeframe="MINUTE_30")
        self.assertEqual(historical.long_term_closes(finer + later), [])


class HourTwoBacktestTests(unittest.TestCase):
    def test_yahoo_reads_hourly_and_does_not_fabricate_quotes(self):
        import pandas as pd

        stamps = [START_UTC + i * HOUR for i in (0, 1, 2, 4, 5)]
        ticker = Mock()
        ticker.history.return_value = pd.DataFrame({
            "Open": [20, 21, 22, 24, 25], "High": [21, 22, 23, 25, 26],
            "Low": [19, 20, 21, 23, 24], "Close": [20, 21, 22, 24, 25],
        }, index=pd.DatetimeIndex(stamps))
        end = START_UTC + 6 * HOUR
        result = YahooProvider(Mock(), now=end, ticker_factory=Mock(return_value=ticker)).fetch(
            "EURUSD", HOUR_2, START_UTC, end
        )
        self.assertEqual(ticker.history.call_args.kwargs["interval"], "1h")
        self.assertEqual([c.timestamp for c in result.candles], [stamps[0], stamps[3]])
        self.assertEqual(result.candles[0].prices, OHLC(20, 22, 19, 21))
        self.assertTrue(all(c.bid is None and c.ask is None for c in result.candles))

    def test_backtest_cli_runs_hma_from_a_verified_snapshot(self):
        with TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as stdout:
            path = Path(tmp) / "fixture.json.gz"
            fixture(path)
            status = backtest(["--strategy", "hma", "--time-frame", HOUR_2, "--hma-period", "2",
                               "--data-source", "snapshot", "--snapshot", str(path),
                               "--start", START.date().isoformat(),
                               "--end", (START + timedelta(days=1)).date().isoformat(),
                               "--output-dir", tmp])
            self.assertEqual(status, 0)
            self.assertIn("HOUR_2 (2H)", stdout.getvalue())
            self.assertTrue(list(Path(tmp).rglob("report.json")))
