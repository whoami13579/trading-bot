"""Run the frozen Issue #24 public-history study in development and holdout stages."""

import argparse
from bisect import bisect_right
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
import gzip
from importlib.metadata import version
import json
from math import sqrt
from multiprocessing import get_context
from pathlib import Path
import platform
from statistics import mean, stdev

from acquire import DEFAULT_DATA, FINE_END, FINE_START, read_main
from artifacts import TRADE_FIELDS, load_trades, write_csv
from trading_bot.backtesting.auto_direction import (
    NEUTRAL, DirectionStrategy, Trend, combined_trend, filtered_target, hma_closes, prepare_frame,
    rolling_signals, trend_signals,
)
from trading_bot.backtesting.calendar import active_gap, completed_groups
from trading_bot.backtesting.engine import RESEARCH_WINDOW
from trading_bot.backtesting.evaluation import StageRegistry, canonical_sha256, sha256_file
from trading_bot.backtesting.models import Candle, DataError, json_value
from trading_bot.backtesting.strategy import EmaHmaStrategy, MultipleHmaStrategy
from trading_bot.backtesting.study_engine import CostCase, simulate_window
from trading_bot.backtesting.timeframes import duration, floor_time
from trading_bot.config.strategy_defaults import SIZE
from trading_bot.strategies import signals
from trading_bot.strategies.indicators import MULTIPLE_HISTORY, multiple_signal

ROOT = Path(__file__).resolve().parent
MAIN_TF = "MINUTE_30"
NINE = ("A-B", "C", "D", "E-strict", "E-entry", "F-strict", "F-entry", "G-strict", "G-entry")
COSTS = {
    "base": CostCase("base", financing_rate=Decimal("0.05")),
    "stress": CostCase("stress", Decimal("2"), Decimal("0.5"), Decimal("0.08")),
}
POLICY = replace(RESEARCH_WINDOW, discard_pending_on_active_gap=True)
FINE_HASH = "ffb6508626006934c8edaf3aaa62a0cded7dc4c132c77b7a969b5471c79a6014"
FRAMES = {}
FREEZE_INPUTS = (("study_sha", "study.json"), ("development_sha", "development.csv"))


def utc_date(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


WINDOWS = {
    "main": [
        ("training", "2023-11-01", "2025-01-01"),
        ("validation_1", "2025-01-01", "2025-07-01"),
        ("validation_2", "2025-07-01", "2026-01-01"),
        ("holdout", "2026-01-01", "2026-11-01"),
    ],
    "fine": [
        ("training", "2025-10-01", "2025-11-15"),
        ("validation_1", "2025-11-15", "2026-01-01"),
        ("holdout", "2026-01-01", "2026-03-01"),
    ],
}


@dataclass(frozen=True)
class Spec:
    id: str
    timeframe: str = MAIN_TF
    policy: str = "direct"
    trends: tuple = ()
    indicator: str = "hma"
    trend_period: int = 16
    primary_period: int = 16
    delay_seconds: int = 0
    cost: str = "base"
    strategy: str = "hma"
    dataset: str = "main"
    panel: str = "primary"


def specifications():
    yield Spec("A-B", policy="BUY")
    yield Spec("C", policy="SELL")
    yield Spec("D")
    for label, trends in (("E", ("HOUR",)), ("F", ("HOUR_4",)), ("G", ("HOUR", "HOUR_4"))):
        for suffix, policy in (("strict", "strict"), ("entry", "entry_only")):
            spec = Spec(f"{label}-{suffix}", policy=policy, trends=trends)
            yield spec
            for delay in (60, 1800):
                yield replace(spec, id=f"{spec.id}-delay-{delay}", delay_seconds=delay, panel="delay")
            if label != "G" and suffix == "strict":
                for period in (12, 20):
                    yield replace(spec, id=f"{spec.id}-primary-{period}",
                                  primary_period=period, panel="parameters")
                    yield replace(spec, id=f"{spec.id}-trend-{period}",
                                  trend_period=period, panel="parameters")
    for kind in ("ema", "sma", "price_sma", "vote"):
        yield Spec(f"F-strict-{kind}", policy="strict", trends=("HOUR_4",),
                   indicator=kind, panel="indicators")
    for primary, trends in (
        ("MINUTE", ("MINUTE_5", "MINUTE_15")),
        ("MINUTE_5", ("MINUTE_15", "MINUTE_30", "HOUR")),
        ("MINUTE_15", ("MINUTE_30", "HOUR", "HOUR_4")),
        ("HOUR", ("HOUR_4", "DAY")),
        ("HOUR_4", ("DAY",)),
    ):
        dataset = "fine" if primary.startswith("MINUTE") else "main"
        for policy in ("BUY", "SELL", "direct"):
            yield Spec(f"{primary}-{policy}", timeframe=primary, policy=policy,
                       dataset=dataset, panel="timeframes")
        for trend in trends:
            yield Spec(f"{primary}-{trend}", timeframe=primary, policy="strict",
                       trends=(trend,), dataset=dataset, panel="timeframes")
    for strategy, timeframe, trend in (
        ("moving-average", "MINUTE", "MINUTE_15"),
        ("sma", "MINUTE", "MINUTE_15"),
        ("ema-hma", "MINUTE_5", "HOUR"),
    ):
        spec = Spec(f"{strategy}-original", timeframe=timeframe, strategy=strategy,
                    dataset="fine", panel="other")
        yield spec
        yield replace(spec, id=f"{strategy}-gate", trends=(trend,))
        if strategy == "ema-hma":
            yield replace(spec, id=f"{strategy}-reverse", policy="reverse")
    for policy in ("original", "reverse"):
        yield Spec(f"multiple-hma-{policy}", strategy="multiple-hma", policy=policy, panel="other")


def manifest():
    registered = list(specifications())
    registered += [replace(s, id=f"{s.id}-stress", cost="stress", panel="costs")
                   for s in registered if s.id in NINE]
    return registered


def read_fine(path):
    with gzip.open(path, "rt") as f:
        snapshot = json.load(f)
    rows, metadata = snapshot["candles"], snapshot["metadata"]
    if (canonical_sha256(rows) != FINE_HASH or metadata["candles_sha256"] != FINE_HASH
            or metadata["source"] != "dukascopy"):
        raise DataError("Fine sample fingerprint does not match the registered source")
    candles = tuple(Candle.from_dict(row) for row in rows)
    if not all(FINE_START <= c.timestamp < FINE_END and c.symbol == "EURUSD"
               and c.timeframe == "MINUTE" and c.source == "dukascopy" and c.ask
               for c in candles):
        raise DataError("Unexpected candle in fine sample")
    return candles, metadata


def prepare(data, specs):
    audit = {}
    for name, loader, file in (("main", read_main, "eurusd-30m.json.gz"),
                               ("fine", read_fine, "eurusd-1m.json.gz")):
        source, metadata = loader(data / file)
        end = utc_date(WINDOWS[name][-1][-1])
        frames = {}
        relevant = (s for s in specs if s.dataset == name)
        for tf in sorted({tf for s in relevant for tf in (s.timeframe, *s.trends)}):
            frames[tf] = prepare_frame(source, tf, end=end)
        FRAMES[name] = frames
        audit[name] = {
            "metadata": metadata,
            "frames": {k: {
                "observed": len(v.observed), "complete": len(v.complete),
                "first_complete": v.complete[0].timestamp,
                "last_complete_end": v.complete[-1].end,
                "unexpected_observed_gap_events": sum(
                    active_gap(a.end, b.timestamp, k) for a, b in zip(v.observed, v.observed[1:])),
            } for k, v in frames.items()},
        }
    return audit


@lru_cache(maxsize=None)
def trigger(dataset, timeframe, period):
    candles = FRAMES[dataset][timeframe].complete
    return rolling_signals(candles, 3 * period, lambda prices: hma_closes(prices, period))


@lru_cache(maxsize=None)
def trend_values(dataset, timeframe, kind, period):
    return trend_signals(FRAMES[dataset][timeframe].complete, kind, period)


@lru_cache(maxsize=None)
def multiple_inputs():
    """Memoize the existing adapter's same H4 vote over its exact trailing history."""
    native = MultipleHmaStrategy()
    observed = FRAMES["main"][MAIN_TF].observed
    groups = completed_groups(observed, native.long_term, as_of=observed[-1].end)
    ends = [floor_time(group[0].timestamp, native.long_term) + duration(native.long_term)
            for group in groups]
    starts = [group[0].timestamp for group in groups]
    closes = [float(group[-1].prices.close) for group in groups]
    votes = {i: multiple_signal(closes[i - MULTIPLE_HISTORY:i])
             for i in range(MULTIPLE_HISTORY, len(closes) + 1)}
    return starts, ends, votes


@lru_cache(maxsize=None)
def complete_ends(dataset, timeframe):
    return {c.end for c in FRAMES[dataset][timeframe].complete}


class NativeAgreement:
    position_aware = True

    def __init__(self, spec, trends, *, primary_ends=None):
        self.name = spec.id
        self.trends = trends
        self.primary_ends = primary_ends
        self.reverse = spec.policy == "reverse"
        self.skipped = 0
        self.multiple = spec.strategy == "multiple-hma"
        self.native = MultipleHmaStrategy() if self.multiple else EmaHmaStrategy()
        self.warmup = self.native.warmup

    def target(self, candles, position):
        moment = candles[-1].end
        if self.primary_ends is not None and moment not in self.primary_ends:
            self.skipped += 1
            return position
        if self.multiple:
            starts, ends, votes = multiple_inputs()
            count = bisect_right(ends, moment)
            if count < MULTIPLE_HISTORY or starts[count - MULTIPLE_HISTORY] < candles[0].timestamp:
                self.skipped += 1
                return position
            internal = votes[count]
            primary = hma_closes([float(c.prices.close) for c in candles[-3 * self.native.hma_period:]],
                                 self.native.hma_period)
        else:
            internal, primary = signals.ema_hma_signals(
                [float(c.prices.close) for c in candles], self.native.long_period,
                self.native.short_period, self.native.hma_period)
        target = (filtered_target(primary, internal, position, policy="strict") if self.reverse
                  else signals.agreement_target(internal, primary, position))
        if self.trends:
            trend = combined_trend(source.at(moment) for source in self.trends)
            if trend is None:
                self.skipped += 1
                return position
            return filtered_target(target or NEUTRAL, trend, position, policy="strict")
        return target


@lru_cache(maxsize=None)
def polling_trigger(name):
    candles = FRAMES["fine"]["MINUTE"].complete
    if name == "sma":
        fast, slow = signals.SMA_FAST_PERIOD, signals.SMA_SLOW_PERIOD
        rule = lambda p: signals.sma_side(p, fast, slow) or NEUTRAL
    else:
        slow = signals.MOVING_AVERAGE_PERIOD
        rule = lambda p: signals.moving_average_side(p) or NEUTRAL
    return rolling_signals(candles, slow, rule, field="open")


def build(spec, *, strict_primary=None):
    trends = tuple(Trend(tf, trend_values(spec.dataset, tf, spec.indicator, spec.trend_period),
                         timedelta(seconds=spec.delay_seconds)) for tf in spec.trends)
    if spec.strategy in ("ema-hma", "multiple-hma"):
        if strict_primary is None:
            strict_primary = spec.strategy == "ema-hma" and bool(trends)
        primary_ends = complete_ends(spec.dataset, spec.timeframe) if strict_primary else None
        return NativeAgreement(spec, trends, primary_ends=primary_ends)
    if spec.strategy != "hma":
        return DirectionStrategy(spec.id, polling_trigger(spec.strategy),
                                 policy="strict" if trends else "direct", trends=trends,
                                 neutral_holds=True)
    return DirectionStrategy(spec.id, trigger(spec.dataset, spec.timeframe, spec.primary_period),
                             policy=spec.policy, trends=trends)


def daily_sharpe(result):
    closing = {}
    for point in result.equity_curve:
        if point["phase"] in ("close", "boundary_flat"):
            day = (point["timestamp"] - timedelta(microseconds=1)).date()
            closing[day] = point["equity"]
    previous = result.config.initial_balance
    returns = []
    for equity in closing.values():
        returns.append(float(equity / previous - 1))
        previous = equity
    dispersion = stdev(returns) if len(returns) > 1 else 0
    return (mean(returns) / dispersion * sqrt(252) if dispersion else None), closing


def side_stats(trades):
    wins = sum((t["net_pnl"] for t in trades if t["net_pnl"] > 0), Decimal(0))
    losses = -sum((t["net_pnl"] for t in trades if t["net_pnl"] < 0), Decimal(0))
    net = sum((t["net_pnl"] for t in trades), Decimal(0))
    return {
        "trades": len(trades), "net_usd": net,
        "gross_usd": sum((t["midpoint_gross_pnl"] for t in trades), Decimal(0)),
        "costs_usd": sum((t["total_cost"] for t in trades), Decimal(0)),
        "win_pct": 100 * sum(t["net_pnl"] > 0 for t in trades) / len(trades) if trades else None,
        "average_net_usd": net / len(trades) if trades else None,
        "profit_factor": wins / losses if losses else None,
    }


def run_spec(task, *, build_strategy=build, detail_development=False):
    spec, stage, output = task
    rows, sides = [], []
    for window, a, b in WINDOWS[spec.dataset]:
        if (window == "holdout") != (stage == "holdout"):
            continue
        if window == "training" and spec.dataset == "main":
            if spec.panel == "timeframes":
                a = "2024-11-19"  # First completed 48-bar DAY history.
            elif spec.panel in ("indicators", "other"):
                a = "2024-02-01"
        start, end = utc_date(a), utc_date(b)
        strategy = build_strategy(spec)
        result, stats = simulate_window(
            FRAMES[spec.dataset][spec.timeframe].observed, strategy, COSTS[spec.cost],
            start, end, policy=POLICY,
        )
        assert result.config.size == SIZE
        trades = result.trade_records
        sharpe, daily = daily_sharpe(result)
        case = dict(asdict(spec), window=window, start=a, end=b)
        case["trends"] = "+".join(spec.trends)
        rows.append(dict(case, **stats, sharpe=sharpe,
                         average_net_usd=stats["net_pnl"] / len(trades) if trades else None,
                         gross_winning_midpoint=sum(t["midpoint_gross_pnl"] for t in trades
                                                    if t["midpoint_gross_pnl"] > 0),
                         skipped_decisions=strategy.skipped, candidate_decisions=len(result.decisions),
                         scored_bars=result.candles))
        for direction in ("BUY", "SELL"):
            sides.append(dict(case, direction=direction, **side_stats(
                [trade for trade in trades if trade["direction"] == direction])))
        if window == "holdout":
            if spec.id in NINE:
                peak = result.config.initial_balance
                curve = []
                for stamp, equity in daily.items():
                    peak = max(peak, equity)
                    curve.append(dict(date=stamp, equity_usd=equity, drawdown_usd=peak - equity))
                write_csv(output / "details" / f"{spec.id}-daily.csv", curve)
        if window == "holdout" or detail_development:
            label = spec.id if window == "holdout" else f"{spec.id}-{window}"
            path = output / "details" / f"{label}-trades.csv.gz"
            write_csv(path, trades, fieldnames=TRADE_FIELDS)
            load_trades(path, rows[-1])
    print(f"{stage} {spec.id} complete", flush=True)
    return rows, sides


def select(rows):
    records = {}
    for sid in NINE:
        base = [r for r in rows if r["id"] == sid and r["window"].startswith("validation")]
        stress = [r for r in rows if r["id"] == f"{sid}-stress" and r["window"].startswith("validation")]
        records[sid] = dict(
            eligible=all(r["total_trades"] >= 30 for r in base),
            net=sum(r["net_pnl"] for r in base),
            sharpe=mean(r["sharpe"] if r["sharpe"] is not None else -100 for r in base),
            drawdown=max(r["max_drawdown"] for r in base),
            cost=sum(r["modeled_costs"] for r in base),
            stressed_worst=min(r["net_pnl"] for r in stress),
            score=0,
        )
    eligible = [r for r in records.values() if r["eligible"]]
    for key, sign in (("net", -1), ("sharpe", -1), ("drawdown", 1), ("cost", 1),
                      ("stressed_worst", -1)):
        values = sorted(sign * r[key] for r in eligible)
        for row in eligible:
            value = sign * row[key]
            row["score"] += mean(i for i, item in enumerate(values, 1) if item == value)
    return sorted((dict(id=sid, **v) for sid, v in records.items()),
                  key=lambda r: (not r["eligible"], r["score"], r["drawdown"], r["id"]))


def write_json(path, value):
    path.write_text(json.dumps(value, default=json_value, sort_keys=True,
                               indent=2, allow_nan=False) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("development", "holdout"))
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--output", type=Path, default=DEFAULT_DATA / "results")
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    out = args.output
    specs = manifest()
    audit = prepare(args.data, specs)
    info = dict(windows=WINDOWS, coverage=audit, cases=[asdict(s) for s in specs],
                costs={k: asdict(v) for k, v in COSTS.items()}, policy=asdict(POLICY),
                balance_usd=1000, size_eur=SIZE, leverage=1,
                python=platform.python_version(), trading_bot=version("trading-bot"),
                numpy=version("numpy"), pandas=version("pandas"), tzdata=version("tzdata"),
                lock_sha256=sha256_file("uv.lock"),
                source_sha256={p.as_posix(): sha256_file(p) for p in (
                    Path("src/trading_bot/backtesting/auto_direction.py"),
                    Path("src/trading_bot/backtesting/engine.py"),
                    Path("src/trading_bot/backtesting/study_engine.py"),
                    *(ROOT.relative_to(Path.cwd()) / f
                      for f in ("PLAN.md", "acquire.py", "artifacts.py", "run.py")),
                )})
    registry = StageRegistry(out)
    if args.stage == "holdout":
        if canonical_sha256(info) != canonical_sha256(json.loads((out / "study.json").read_text())):
            raise DataError("Study inputs changed after development")
    registry.begin(args.stage, frozen_inputs=FREEZE_INPUTS)
    if args.stage == "development":
        write_json(out / "study.json", info)
    else:
        (out / "details").mkdir()
    tasks = [(spec, args.stage, out) for spec in specs]
    with ProcessPoolExecutor(max_workers=args.jobs, mp_context=get_context("fork")) as pool:
        blocks = list(pool.map(run_spec, tasks))
    rows = [row for result, _ in blocks for row in result]
    write_csv(out / f"{args.stage}.csv", rows)
    write_csv(out / f"{args.stage}-sides.csv", (row for _, sides in blocks for row in sides))
    if args.stage == "development":
        ranking = select(rows)
        write_csv(out / "ranking.csv", ranking)
        winner = next((r["id"] for r in ranking if r["eligible"]), None)
        registry.freeze(FREEZE_INPUTS, selection=winner, ranking_sha=sha256_file(out / "ranking.csv"))


if __name__ == "__main__":
    main()
