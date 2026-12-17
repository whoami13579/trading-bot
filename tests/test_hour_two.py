"""Synthetic UTC two-hour bars through mocked online and historical entry points."""

from bisect import bisect_left
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch
from zoneinfo import ZoneInfo

from test_donchian_cli import fixture
from trading_bot.api.candle_history import (
    MAX_HOUR_TWO_HISTORY, hour_two_request, read_hour_two_closes,
)
from trading_bot.backtesting.calendar import expected_open
from trading_bot.backtesting.cli import main as backtest
from trading_bot.backtesting.data import load_history, load_snapshot, warmup_start
from trading_bot.backtesting.models import Candle, DataError, Dataset, OHLC
from trading_bot.backtesting.providers.yahoo import YahooProvider
from trading_bot.backtesting.runner import BacktestRequest, execute, plan, run_backtest
from trading_bot.backtesting.strategy import MultipleHmaStrategy
from trading_bot.backtesting.study_data import END, FETCH_START, START, write_snapshot
from trading_bot.backtesting.timeframes import HOUR_2, duration, resample
from trading_bot.strategies.indicators import completed_history
from trading_bot.strategies.signals import multiple_hma_signals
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


def session_hours(start, end, *, closed=()):
    """Starts of the hours in the New York trading week, without ``closed`` dates."""
    hours = (start + i * HOUR for i in range(int((end - start) / HOUR)))
    return [t for t in hours if expected_open(t, "dukascopy") and t.date() not in closed]


def session_candles(stamps, *, source="capital", timeframe="HOUR"):
    """Candles at ``stamps`` with a distinct close each and a rising price."""
    result = []
    for index, stamp in enumerate(stamps):
        price = 1 + index / 10000
        bid = OHLC(price, price + 0.0002, price - 0.0001, price + 0.00005)
        ask = OHLC(price + 0.0001, price + 0.0003, price, price + 0.00015)
        result.append(Candle(stamp, ask, "EURUSD", timeframe, source, bid, ask))
    return tuple(result)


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
        self.assertEqual(api.getHistoricalPrices.call_args_list, [call("EURUSD", "HOUR", 16)] * 2)

    def test_latest_pair_can_still_leave_insufficient_warmup(self):
        api = Mock()
        api.getHistoricalPrices.return_value = (broker_rows(bars(4)[1:]), 200)
        with self.assertLogs("trading_bot", level="WARNING") as logs:
            self.assertIsNone(completed_history(api, "EURUSD", HOUR_2, 2, START_UTC + 4 * HOUR))
        self.assertIn("completed_candles=1 required=2", logs.output[0])
        api.getHistoricalPrices.assert_called_once()

    def test_limits_and_explicit_schedule_are_checked_before_execution(self):
        self.assertEqual(hour_two_request(486), ("HOUR", 1000))
        with self.assertRaisesRegex(ValueError, "between 1 and 486 .* at most 1000"):
            hour_two_request(487)
        cases = [
            (("hma", "--time-frame", HOUR_2), "requires --schedule-time-frame"),
            (("hma", "--time-frame", HOUR_2, "--schedule-time-frame", HOUR_2), "invalid choice"),
            (("hma", "--time-frame", HOUR_2, "--schedule-time-frame", "MINUTE_30",
              "--hma-period", "163"), "at most 1000"),
            (("ema-hma", "--time_frame", HOUR_2, "--schedule-time-frame", "MINUTE_30",
              "--long_period", "487"), "at most 1000"),
            (("multiple-hma", "--short_term", HOUR_2, "--schedule-time-frame", "MINUTE_30",
              "--hma_period", "163"), "use --hma_period 162 or less"),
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

    def test_the_largest_accepted_periods_request_one_full_response(self):
        for key, flags in (("hma", ["--time-frame", HOUR_2, "--hma-period", "162"]),
                           ("ema-hma", ["--time_frame", HOUR_2, "--long_period", "486"]),
                           ("multiple-hma", ["--short_term", HOUR_2, "--hma_period", "162"])):
            with self.subTest(key=key):
                strategy = trading_strategy("--strategy", key, *flags,
                                            "--schedule-time-frame", "MINUTE_30")
                self.assertEqual(strategy.probes[-1], ("HOUR", 1000))

    def test_accepted_windows_fit_one_request_in_every_season_and_around_holidays(self):
        # Two years cover both DST transitions. Every 2H boundary is checked with the
        # next hour forming, and one hour later with a second newer row.
        holidays = {datetime(year, month, day).date() for year in (2025, 2026)
                    for month, day in ((1, 1), (12, 25))}
        hours = session_hours(datetime(2025, 1, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC),
                              closed=holidays)
        pairs = [i for i, t in enumerate(hours[:-1])
                 if t.hour % 2 == 0 and hours[i + 1] == t + HOUR]
        for count in (1, 2, 6, 48, 60, 200, 210, MAX_HOUR_TWO_HISTORY):
            _, rows = hour_two_request(count)
            checked = 0
            for done, index in enumerate(pairs, start=1):
                for newest in (index + 2, index + 3):
                    if newest - rows + 1 < 0 or newest >= len(hours):
                        continue
                    available = done - bisect_left(pairs, newest - rows + 1)
                    self.assertGreaterEqual(available, count, hours[index])
                    checked += 1
            self.assertGreater(checked, 5000)

    def test_largest_window_is_read_complete_across_unmatched_session_hours(self):
        # Late August: nine weekends in the response, each with two unmatched hours.
        boundary = datetime(2026, 8, 31, 10, tzinfo=UTC)
        hours = session_hours(datetime(2026, 6, 1, tzinfo=UTC), boundary + HOUR)
        rows = session_candles(hours)[-1000:]
        api = Mock()
        api.getHistoricalPrices.return_value = (broker_rows(rows), 200)
        closes = read_hour_two_closes(api, "EURUSD", MAX_HOUR_TWO_HISTORY, boundary)
        expected = resample(rows, HOUR_2, completed_before=boundary)
        self.assertLess(len(expected), 499)
        self.assertEqual(closes, [float(c.ask.close) for c in expected[-486:]])
        api.getHistoricalPrices.assert_called_once_with("EURUSD", "HOUR", 1000)

    def test_short_broker_history_and_excess_unpaired_hours_are_reported_apart(self):
        boundary = datetime(2026, 11, 20, 8, tzinfo=UTC)
        hours = session_hours(datetime(2026, 11, 16, tzinfo=UTC), boundary)
        candles = session_candles(hours)
        _, rows = hour_two_request(20)
        # Every other pair before the newest one has lost an hour.
        sparse = [c for c in candles if c.timestamp.hour % 4 != 0 or c.end > boundary - 4 * HOUR]
        api = Mock()
        for response, reason in ((candles[-30:], "insufficient_completed_history"),
                                 (sparse[-rows:], "unpaired_source_history")):
            with self.subTest(reason=reason), \
                    self.assertLogs("trading_bot", level="WARNING") as logs:
                api.getHistoricalPrices.return_value = (broker_rows(response), 200)
                self.assertIsNone(read_hour_two_closes(api, "EURUSD", 20, boundary))
                self.assertEqual(len(logs.output), 1)
                self.assertIn(f"reason={reason} timeframe=HOUR_2", logs.output[0])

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


class HourTwoSignalLongTermTests(unittest.TestCase):
    """HOUR_2 signals with a longer vote timeframe, whose session-edge hours have no pair."""

    @classmethod
    def setUpClass(cls):
        # Both DST transitions and every weekend of two years.
        cls.hourly = session_candles(session_hours(datetime(2025, 1, 1, tzinfo=UTC),
                                                   datetime(2026, 12, 1, tzinfo=UTC)))
        cls.pairs = resample(cls.hourly, HOUR_2, completed_before=cls.hourly[-1].end)

    def provider(self, hourly=None):
        hourly = session_candles([c.timestamp for c in self.hourly], source="dukascopy") \
            if hourly is None else hourly
        source = Mock()
        source.fetch.side_effect = lambda symbol, timeframe, start, end: Dataset(
            tuple(c for c in hourly if start <= c.timestamp and c.end <= end), start, end,
            "dukascopy", symbol, timeframe,
            {"source_resolution": "HOUR", "complete_provider_buckets": True})
        return patch("trading_bot.backtesting.data.provider", return_value=source), source

    def test_every_window_supplies_the_same_vote_history_as_native_online_candles(self):
        edges = {(6, h) for h in (21, 22, 23)} | {(0, h) for h in (0, 2, 4)} | {(4, 18), (4, 20), (4, 22)}
        for long_term in ("HOUR_4", "DAY"):
            strategy = MultipleHmaStrategy(long_term=long_term, time_frame=HOUR_2)
            bound = strategy.with_source(self.hourly)
            native = resample(self.hourly, long_term, completed_before=self.hourly[-1].end)
            ends = [c.end for c in native]
            compared = 0
            for k in range(strategy.warmup, len(self.pairs) + 1):
                window = self.pairs[k - strategy.warmup:k]
                boundary = window[-1].end
                closes = bound.long_term_closes(window)
                self.assertEqual(len(closes), 210, boundary)
                if (boundary.weekday(), boundary.hour) not in edges:
                    continue
                done = bisect_left(ends, boundary + HOUR / 60)
                api = Mock()
                api.getHistoricalPrices.return_value = (broker_rows(native[done - 211:done]), 200)
                self.assertEqual(completed_history(api, "EURUSD", long_term, 210, boundary), closes)
                compared += 1
            self.assertGreater(compared, 100)

    def test_only_source_hours_inside_the_window_and_before_the_decision_count(self):
        strategy = MultipleHmaStrategy(long_term="HOUR_4", time_frame=HOUR_2)
        window = self.pairs[1000:1000 + strategy.warmup]
        expected = strategy.with_source(self.hourly).long_term_closes(window)
        inside = [c for c in self.hourly
                  if window[0].timestamp <= c.timestamp and c.end <= window[-1].end]
        self.assertEqual(strategy.with_source(inside).long_term_closes(window), expected)
        with self.assertRaisesRegex(DataError, "need their completed HOUR candles"):
            strategy.long_term_closes(window)
        with self.assertRaisesRegex(DataError, "need their completed HOUR candles"):
            strategy.with_source(inside[:-1]).long_term_closes(window)

    def test_downloads_cover_the_warmup_from_every_start_date(self):
        ends = [c.end for c in self.pairs]
        starts = [c.timestamp for c in self.pairs]
        for long_term in ("HOUR_4", "DAY"):
            warmup = MultipleHmaStrategy(long_term=long_term, time_frame=HOUR_2).warmup
            day = datetime(2026, 1, 1, tzinfo=UTC)
            while day < datetime(2026, 12, 1, tzinfo=UTC):
                first = bisect_left(starts, warmup_start(day, HOUR_2, warmup))
                self.assertGreaterEqual(bisect_left(ends, day + HOUR / 60) - first, warmup, day)
                day += timedelta(days=1)

    def test_summer_backtest_reaches_a_decision_at_every_signal_close(self):
        start, end = datetime(2026, 8, 3, tzinfo=UTC), datetime(2026, 8, 12, tzinfo=UTC)
        patched, source = self.provider()
        with TemporaryDirectory() as tmp, patched, patch(
                "trading_bot.strategies.signals.multiple_hma_signals",
                wraps=multiple_hma_signals) as decide:
            report = run_backtest(BacktestRequest(
                strategy="multiple-hma", parameters={"long_term": "HOUR_4"}, time_frame=HOUR_2,
                start=start, end=end, cache_dir=Path(tmp)), now=end)
        self.assertEqual(source.fetch.call_args.args[1], "HOUR")
        # Plus the decision primed at the last warm-up close.
        self.assertEqual(decide.call_count, len(report["decisions"]) + 1)
        self.assertEqual({d["target"] for d in report["decisions"]}, {"BUY"})
        self.assertEqual(len(report["open_positions"]), 1)
        record = report["reproducibility"]["configuration"]
        self.assertEqual(record["source_data_sha256"],
                         report["data"]["signal_source"]["data_sha256"])
        self.assertEqual(report["data"]["signal_source"]["timeframe"], "HOUR")

    def test_snapshot_backtest_reaches_a_decision_at_every_signal_close(self):
        start, end = datetime(2026, 8, 3, tzinfo=UTC), datetime(2026, 8, 5, tzinfo=UTC)
        hours = session_hours(datetime(2026, 6, 1, tzinfo=UTC), end)
        stamps = [FETCH_START, *(t + i * HOUR / 2 for t in hours for i in (0, 1)),
                  END - timedelta(days=2)]
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "snapshot.json.gz"
            write_snapshot(path, session_candles(stamps, source="fixture", timeframe="MINUTE_30"),
                           {"source": "fixture"})
            for execution in ("continuous", "research"):
                with self.subTest(execution=execution):
                    prepared = plan(BacktestRequest(
                        strategy="multiple-hma", parameters={"long_term": "HOUR_4"},
                        time_frame=HOUR_2, data_source="snapshot", snapshot=path,
                        execution=execution, start=start, end=end), now=END)
                    with patch("trading_bot.strategies.signals.multiple_hma_signals",
                               return_value=("BUY", "BUY")) as decide:
                        report = execute(prepared)
                    self.assertEqual(decide.call_count,
                                     len(report["decisions"]) + (execution == "continuous"))
                    self.assertGreaterEqual(len(report["decisions"]), 23)
            plain = load_snapshot(path, "EURUSD", HOUR_2, start, end, 48)
            self.assertEqual(plain.source_candles, ())

    def test_a_missing_session_edge_hour_is_audited_although_no_pair_contains_it(self):
        start, end = datetime(2026, 8, 3, tzinfo=UTC), datetime(2026, 8, 12, tzinfo=UTC)
        lost = datetime(2026, 7, 31, 20, tzinfo=UTC)  # The last hour of a summer week.
        hourly = session_candles([c.timestamp for c in self.hourly if c.timestamp != lost],
                                 source="dukascopy")
        patched, _ = self.provider(hourly)
        warmup = MultipleHmaStrategy(long_term="HOUR_4", time_frame=HOUR_2).warmup
        options = dict(now=end, source_timeframe="HOUR")
        with patched:
            cache = Mock(get=Mock(return_value=None))
            with self.assertRaisesRegex(DataError, "2026-07-31T20:00"):
                load_history("dukascopy", "EURUSD", HOUR_2, start, end, warmup, cache, **options)
            dataset = load_history("dukascopy", "EURUSD", HOUR_2, start, end, warmup, cache,
                                   allow_gaps=True, **options)
        self.assertEqual(dataset.metadata["missing_intervals"], 0)
        self.assertEqual(dataset.metadata["signal_source"]["missing_timestamps"],
                         [lost.isoformat()])
        self.assertEqual(dataset.source_candles[0].timestamp, dataset.candles[0].timestamp)


if __name__ == "__main__":
    unittest.main()
