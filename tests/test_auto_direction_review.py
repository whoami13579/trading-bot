"""Matched controls and artifact validation for the Issue #24 review supplement."""

import csv
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import gzip
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from trading_bot.backtesting.auto_direction import NEUTRAL, DirectionStrategy, Trend
from trading_bot.backtesting.models import Candle, DataError, OHLC
from trading_bot.backtesting.strategy import EmaHmaStrategy

RESEARCH_PATH = Path(__file__).resolve().parents[1] / "research" / "auto-direction"
with patch.object(sys, "path", [str(RESEARCH_PATH), *sys.path]):
    import artifacts
    import regimes
    import run as study
    import supplement

MONDAY = datetime(2025, 1, 6, tzinfo=timezone.utc)


def candle(end, *, price="1.1", observations=5, timeframe="MINUTE_5"):
    minutes = 5 if timeframe == "MINUTE_5" else 30
    return Candle(end - timedelta(minutes=minutes), OHLC(*[price] * 4), "EURUSD",
                  timeframe, "dukascopy", observations=observations)


class EmaMatchedTests(unittest.TestCase):
    def setUp(self):
        self.specs = {s.id: s for s in supplement.diagnostic_specs()}
        self.moment = MONDAY.replace(hour=18)
        self.candles = tuple(
            candle(self.moment - timedelta(minutes=5 * (199 - i)),
                   price=Decimal("1.1") + Decimal("0.0001") * i)
            for i in range(200)
        )

    def build_pair(self, *, ends, trend):
        with (patch.object(study, "complete_ends", return_value=ends),
              patch.object(study, "trend_values", return_value=trend)):
            return [supplement.diagnostic_strategy(self.specs[sid])
                    for sid in ("ema-hma-matched", "ema-hma-gate")]

    def test_incomplete_latest_primary_skips_both_matched_configs(self):
        matched, gated = self.build_pair(ends={self.candles[-2].end},
                                         trend={self.moment: "BUY"})
        history = (*self.candles[:-1], replace(self.candles[-1], observations=4))
        for strategy in (matched, gated):
            self.assertEqual(strategy.target(history, "SELL"), "SELL")
            self.assertIsNone(strategy.target(history, None))
            self.assertEqual(strategy.skipped, 2)

    def test_native_baseline_still_decides_on_sparse_primary(self):
        baseline = study.build(self.specs["ema-hma-original"])
        history = (*self.candles[:-1], replace(self.candles[-1], observations=4))
        self.assertEqual(baseline.target(history, None), "BUY")
        self.assertEqual(baseline.target(history, None), EmaHmaStrategy().target(history, None))
        self.assertEqual(baseline.skipped, 0)

    def test_only_external_trend_changes_the_matched_native_target(self):
        ends = {self.moment}
        history = (replace(self.candles[0], observations=4), *self.candles[1:])
        with patch.object(study.signals, "ema_hma_signals",
                          wraps=study.signals.ema_hma_signals) as primary:
            matched, gated = self.build_pair(ends=ends, trend={self.moment: "BUY"})
            self.assertEqual(matched.warmup, gated.warmup)
            self.assertEqual(matched.target(history, None), gated.target(history, None))
            self.assertEqual(primary.call_args_list[0], primary.call_args_list[1])
            self.assertEqual(len(primary.call_args.args[0]), 200)
        matched, against = self.build_pair(ends=ends, trend={self.moment: "SELL"})
        self.assertEqual(matched.target(history, "BUY"), "BUY")
        self.assertIsNone(against.target(history, "BUY"))

    def test_unavailable_trend_holds_instead_of_flattening_as_neutral(self):
        matched, missing = self.build_pair(ends={self.moment}, trend={})
        _, neutral = self.build_pair(ends={self.moment}, trend={self.moment: NEUTRAL})
        self.assertEqual(matched.target(self.candles, "BUY"), "BUY")
        self.assertEqual(missing.target(self.candles, "BUY"), "BUY")
        self.assertEqual(missing.skipped, 1)
        self.assertIsNone(neutral.target(self.candles, "BUY"))
        self.assertEqual(neutral.skipped, 0)


class HmaAvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.now = MONDAY.replace(hour=16)
        self.history = (candle(self.now, timeframe="MINUTE_30", observations=30),)

    def strategy(self, hourly, four_hour, *, policy="direct", match=True, delay=timedelta(0)):
        trends = (Trend("HOUR", hourly, delay), Trend("HOUR_4", four_hour, delay))
        inner = DirectionStrategy("control", {self.now: "BUY"}, policy=policy, trends=trends)
        return supplement.AvailabilityDiagnostic(
            inner, {self.now}, {"HOUR": set(hourly), "HOUR_4": set(four_hour)},
            availability_only=match,
        )

    def test_both_controls_share_the_same_unavailable_gate_as_strict(self):
        future = self.now + timedelta(hours=4)
        for policy in ("BUY", "direct", "strict"):
            case = self.strategy({self.now: "BUY"}, {future: "BUY"},
                                 policy=policy, match=policy != "strict")
            self.assertEqual(case.target(self.history, "SELL"), "SELL")
            self.assertEqual(case.reasons, {"missing_hour_4": 1})

    def test_available_controls_ignore_direction_and_accept_valid_neutral(self):
        for hourly, four_hour in (("SELL", "SELL"), ("SELL", "BUY"), (NEUTRAL, NEUTRAL)):
            with self.subTest(trends=(hourly, four_hour)):
                for policy in ("BUY", "direct"):
                    case = self.strategy({self.now: hourly}, {self.now: four_hour}, policy=policy)
                    self.assertEqual(case.target(self.history, None), "BUY")
                    self.assertEqual(case.skipped, 0)
                gate = self.strategy({self.now: hourly}, {self.now: four_hour},
                                     policy="strict", match=False)
                self.assertIsNone(gate.target(self.history, "BUY"))

    def test_separates_publication_delay_from_missing_signal(self):
        hourly = {self.now - timedelta(hours=1): "SELL", self.now: "BUY"}
        higher = {self.now: "BUY"}
        delayed = self.strategy(hourly, higher, delay=timedelta(minutes=1))
        self.assertEqual(delayed.target(self.history, "SELL"), "SELL")
        self.assertEqual(delayed.reasons, {"publication_delay": 1})
        available = self.strategy(hourly, higher)
        self.assertEqual(available.target(self.history, "SELL"), "BUY")


def summary(*, count=1, net="0.08", costs="0.02"):
    return {"id": "fixture", "window": "holdout", "start": "2026-01-01",
            "end": "2026-11-01", "total_trades": count, "net_pnl": net, "modeled_costs": costs}


def trade():
    opening = datetime(2026, 1, 6, 17, tzinfo=timezone.utc)
    closing = datetime(2026, 11, 1, tzinfo=timezone.utc)
    return dict(entry_timestamp=opening, exit_timestamp=closing, direction="BUY", size=100,
                entry_price="1.10", exit_price="1.101", gross_pnl="0.10", costs="0.02",
                net_pnl="0.08", balance_after_closing="1000.08", entry_signal_time=opening,
                exit_signal_time=None, boundary_exit=True, midpoint_gross_pnl="0.10",
                spread_cost=0, slippage_cost=0, financing_cost="0.02", commission_cost=0,
                total_cost="0.02")


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.output = Path(temp)
        (self.output / "details").mkdir()
        self.ledger = self.output / "details" / "fixture-trades.csv.gz"
        self.summaries = self.output / "holdout.csv"

    def write_ledger(self, rows):
        artifacts.write_csv(self.ledger, rows, fieldnames=artifacts.TRADE_FIELDS)

    def report(self):
        start = date(2023, 11, 1)
        daily = {start + timedelta(days=i): 1.1 + (i % 17) / 1000 for i in range(1100)}
        regimes.generate_report(daily, self.output, ids=("fixture",))

    def test_missing_trade_file_fails_before_emitting_report(self):
        artifacts.write_csv(self.summaries, [summary(count=0, net="0", costs="0")])
        with self.assertRaisesRegex(DataError, "fixture-trades.*missing required"):
            self.report()
        self.assertFalse((self.output / "regimes.csv").exists())

    def test_header_only_zero_trade_artifact_is_valid(self):
        self.write_ledger([])
        zero = summary(count=0, net="0", costs="0")
        artifacts.write_csv(self.summaries, [zero])
        self.assertEqual(artifacts.load_trades(self.ledger, zero), [])
        self.report()
        with (self.output / "regimes.csv").open() as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(r["exit_trade_count"] == "0" and r["net_usd"] == "0" for r in rows))

    def test_malformed_csv_is_rejected(self):
        with gzip.open(self.ledger, "wt") as out:
            out.write(",".join(artifacts.TRADE_FIELDS) + '\n"unterminated')
        with self.assertRaisesRegex(DataError, "malformed or unreadable CSV"):
            artifacts.load_trades(self.ledger, summary())

    def test_truncated_or_non_gzip_ledger_is_rejected(self):
        self.write_ledger([trade()])
        self.ledger.write_bytes(self.ledger.read_bytes()[:-4])
        with self.assertRaisesRegex(DataError, "malformed or unreadable CSV"):
            artifacts.load_trades(self.ledger, summary())
        self.ledger.write_text("corrupt")
        with self.assertRaisesRegex(DataError, "malformed or unreadable CSV"):
            artifacts.load_trades(self.ledger, summary())

    def test_missing_required_header_and_field_are_rejected(self):
        record = trade()
        del record["net_pnl"]
        artifacts.write_csv(self.ledger, [record])
        with self.assertRaisesRegex(DataError, "missing fields: net_pnl"):
            artifacts.load_trades(self.ledger, summary())
        self.write_ledger([record])
        with self.assertRaisesRegex(DataError, "invalid trade record"):
            artifacts.load_trades(self.ledger, summary())

    def test_trade_count_and_net_must_reconcile(self):
        self.write_ledger([trade()])
        with self.assertRaisesRegex(DataError, "trade count mismatch"):
            artifacts.load_trades(self.ledger, summary(count=2))
        with self.assertRaisesRegex(DataError, "net P&L mismatch"):
            artifacts.load_trades(self.ledger, summary(net="0.09"))
        with self.assertRaisesRegex(DataError, "transaction costs mismatch"):
            artifacts.load_trades(self.ledger, summary(costs="0.03"))

    def test_incomplete_summary_fails_even_with_valid_ledger(self):
        self.write_ledger([trade()])
        with self.assertRaisesRegex(DataError, "holdout.csv.*missing required"):
            self.report()
        artifacts.write_csv(self.summaries, [], fieldnames=artifacts.SUMMARY_FIELDS)
        with self.assertRaisesRegex(DataError, "missing completed holdout summaries"):
            self.report()

    def test_valid_report_reconciles_and_attributes_terminal_boundary(self):
        self.write_ledger([trade()])
        artifacts.write_csv(self.summaries, [summary()])
        self.report()
        with (self.output / "regimes.csv").open() as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(sum(int(r["exit_trade_count"]) for r in rows), 1)
        self.assertEqual(sum(Decimal(r["net_usd"]) for r in rows), Decimal("0.08"))
        self.assertEqual(rows[-1]["exit_trade_count"], "1")


if __name__ == "__main__":
    unittest.main()
