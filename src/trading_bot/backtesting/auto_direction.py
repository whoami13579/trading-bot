"""Research-only targets and candle availability for Issue #24."""

from collections import deque
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from math import isqrt

from trading_bot.strategies import signals
from trading_bot.strategies.indicators import (
    MULTIPLE_HISTORY, calculate_hma, calculate_sma, hma_signal,
    multiple_signal, two_ema_signal,
)

from .calendar import completed_groups, expected_open, slot_expected
from .models import DataError
from .timeframes import MINUTES, duration, floor_time, normalize, resample

SIDES = ("BUY", "SELL")
NEUTRAL = "Neutral"


def combined_trend(values):
    """An absent/invalid input has precedence over genuine disagreement."""
    values = tuple(values)
    if not values or any(value not in (*SIDES, NEUTRAL) for value in values):
        return None
    return values[0] if all(value == values[0] for value in values) else NEUTRAL


def filtered_target(trigger, trend, position, *, policy):
    """Return BUY, SELL or flat (None). Unavailable data skips by holding."""
    if policy not in ("strict", "entry_only"):
        raise ValueError("Unknown direction policy")
    if trigger not in (*SIDES, NEUTRAL) or trend not in (*SIDES, NEUTRAL):
        return position
    if policy == "entry_only" and position is not None and trigger == position:
        return position
    return trigger if trigger in SIDES and trigger == trend else None


@dataclass(frozen=True)
class Frame:
    observed: tuple
    complete: tuple


def prepare_frame(source, timeframe, *, end):
    """Keep observed opens for execution and complete buckets for signals.

    Source is minute data or archived 30m aggregates with verified unique
    constituent counts. Both source grids divide the hourly session edges.
    """
    rows = normalize((c for c in source if expected_open(c.timestamp, "dukascopy")),
                     completed_before=end)
    if not rows:
        raise DataError("No observed candles in the FX session")
    source_tf = rows[0].timeframe
    complete = tuple(c for c in rows if c.observations == MINUTES[source_tf])
    if timeframe == source_tf:
        return Frame(rows, complete)
    observed = resample(rows, timeframe, completed_before=end)
    complete_starts = {
        floor_time(group[0].timestamp, timeframe)
        for group in completed_groups(complete, timeframe, as_of=end)
    }
    return Frame(observed, tuple(c for c in observed if c.timestamp in complete_starts))


def rolling_signals(candles, count, calculate, *, field="close"):
    """Key trailing-window calculations by candle completion, never by open."""
    history = deque(maxlen=count)
    values = {}
    for candle in candles:
        history.append(float(getattr(candle.prices, field)))
        if len(history) == count:
            values[candle.end] = calculate(list(history))
    return values


def hma_closes(closes, period, *, neutral=False):
    # The last two HMAs depend only on this suffix. The caller still enforces
    # the existing 3 * period warm-up. Each WMA sees exactly the same inputs.
    suffix = closes[-(period + isqrt(period) + 2):]
    if not neutral:
        return hma_signal(suffix, period)
    values = calculate_hma(suffix, period)
    return signals.price_side(values[-1], values[-2]) or NEUTRAL


def trend_signals(candles, kind, period):
    if kind == "hma":
        return rolling_signals(candles, 3 * period,
                               lambda prices: hma_closes(prices, period, neutral=True))
    if kind == "ema":
        # Shared EMA crossover classifies an exact tie as BUY.
        return rolling_signals(candles, period,
                               lambda prices: two_ema_signal(prices, period, period // 2))
    if kind == "sma":
        return rolling_signals(candles, period, lambda prices: (
            signals.sma_side(prices, period // 2, period) or NEUTRAL))
    if kind == "price_sma":
        return rolling_signals(candles, period, lambda prices: (
            signals.price_side(prices[-1], calculate_sma(prices, period)) or NEUTRAL))
    if kind == "vote":
        return rolling_signals(candles, MULTIPLE_HISTORY, multiple_signal)
    raise ValueError("Unknown trend indicator")


@lru_cache(maxsize=4096)
def expected_completion(boundary, timeframe):
    """Skip scheduled closures only. An absent open-session bucket stays absent."""
    step = duration(timeframe)
    while not slot_expected(boundary - step, step):
        boundary -= step
    return boundary


@dataclass(frozen=True)
class Trend:
    timeframe: str
    values: dict
    delay: timedelta = timedelta(0)

    def __post_init__(self):
        if self.delay < timedelta(0):
            raise ValueError("Publication delay must be nonnegative")

    def at(self, decision):
        boundary = floor_time(decision - self.delay, self.timeframe)
        return self.values.get(expected_completion(boundary, self.timeframe))


class DirectionStrategy:
    """A position-aware strategy for the existing shared simulation loop."""

    warmup = 1
    position_aware = True

    def __init__(self, name, trigger, *, policy, trends=(), neutral_holds=False):
        self.name = name
        self.trigger = trigger
        self.policy = policy
        self.trends = tuple(trends)
        self.neutral_holds = neutral_holds
        self.skipped = 0

    def target(self, candles, position):
        decision = candles[-1].end
        trigger = self.trigger.get(decision)
        if trigger not in (*SIDES, NEUTRAL):
            self.skipped += 1
            return position
        if self.policy in SIDES:
            return signals.configured_side_target(trigger, self.policy)
        if self.policy == "direct":
            return signals.reversal_target(trigger if trigger != NEUTRAL else None, position)
        if self.neutral_holds and trigger == NEUTRAL:
            trigger = position or NEUTRAL
        trend = combined_trend(source.at(decision) for source in self.trends)
        if trend is None:
            self.skipped += 1
        return filtered_target(trigger, trend, position, policy=self.policy)
