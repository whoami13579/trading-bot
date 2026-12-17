"""Candle adapters around the online strategies' pure signal rules.

Each class turns completed candles into the price lists the online strategy
reads, then applies the same rule functions that the online strategy calls
(``trading_bot.strategies.indicators`` and ``trading_bot.strategies.signals``).
``target`` sees only completed candles, oldest first; position-aware rules also
receive the current simulated direction. Nothing here touches a broker.
"""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field, replace
from functools import cached_property
from trading_bot.strategies import signals
from trading_bot.strategies.indicators import MULTIPLE_HISTORY, hma_signal
from .calendar import completed_groups
from .models import DataError
from .timeframes import HOUR_2, MINUTES, duration, floor_time


_period = signals.check_period


def _ask_opens(candles):
    # The online polling loops read openPrice.ask; Candle.prices is the ask side
    # for bid/ask data and the indicative price otherwise.
    return [float(c.prices.open) for c in candles]


def _ask_closes(candles):
    # The online strategies read closePrice.ask of completed broker candles.
    return [float(c.prices.close) for c in candles]


@dataclass(frozen=True)
class HmaStrategy:
    period: int = 16
    direction: str = "BUY"
    name: str = "HMA"

    def __post_init__(self):
        if type(self.period) is not int or self.period < 2:
            raise ValueError("HMA period must be an integer at least two")
        if self.direction not in ("BUY", "SELL"):
            raise ValueError("HMA direction must be BUY or SELL")

    @property
    def warmup(self):
        return self.period * 3

    def target(self, candles):
        signal = hma_signal([float(c.prices.close) for c in candles], self.period)
        return signals.configured_side_target(signal, self.direction)


@dataclass(frozen=True)
class MovingAverageStrategy:
    """moving_average.py: newest ask open against the mean of the last N opens."""

    average_period: int = signals.MOVING_AVERAGE_PERIOD
    name: str = "Moving average"
    position_aware = True

    def __post_init__(self):
        _period(self.average_period, "Moving-average period", 2)

    @property
    def warmup(self):
        return self.average_period

    def target(self, candles, position):
        opens = _ask_opens(candles[-self.average_period:])
        return signals.reversal_target(signals.moving_average_side(opens), position)


@dataclass(frozen=True)
class SmaCrossoverStrategy:
    """sma.py: SMA(fast) against SMA(slow) of the last ``slow_period`` ask opens."""

    fast_period: int = signals.SMA_FAST_PERIOD
    slow_period: int = signals.SMA_SLOW_PERIOD
    name: str = "SMA crossover"
    position_aware = True

    def __post_init__(self):
        _period(self.fast_period, "SMA fast period", 1)
        _period(self.slow_period, "SMA slow period", 2)
        if self.fast_period >= self.slow_period:
            raise ValueError("SMA fast period must be shorter than the slow period")

    @property
    def warmup(self):
        return self.slow_period

    def target(self, candles, position):
        opens = _ask_opens(candles[-self.slow_period:])
        side = signals.sma_side(opens, self.fast_period, self.slow_period)
        return signals.reversal_target(side, position)


@dataclass(frozen=True)
class EmaHmaStrategy:
    """ema_hma.py: EMA(short)/EMA(long) trend over exactly ``long_period`` ask
    closes and the HMA slope over the last ``3 * hma_period`` closes, through
    ``signals.ema_hma_signals``, which the online strategy also calls with the
    completed broker candles of its boundary (issue #11)."""

    long_period: int = signals.EMA_HMA_LONG_PERIOD
    short_period: int = signals.EMA_HMA_SHORT_PERIOD
    hma_period: int = signals.EMA_HMA_HMA_PERIOD
    name: str = "EMA/HMA"
    position_aware = True

    def __post_init__(self):
        signals.check_ema_hma_periods(self.long_period, self.short_period, self.hma_period)

    @property
    def warmup(self):
        return signals.ema_hma_history(self.long_period, self.hma_period)

    def target(self, candles, position):
        trend, trigger = signals.ema_hma_signals(
            _ask_closes(candles), self.long_period, self.short_period, self.hma_period)
        return signals.agreement_target(trend, trigger, position)


@dataclass(frozen=True)
class MultipleHmaStrategy:
    """multiple_hma.py: the 13-vote multiple-indicator rule over the last 210
    completed ``long_term`` candles and the HMA slope of the signal timeframe.

    The long-term candles are aggregated from the completed signal-timeframe
    candles in the window. HOUR_2 signal candles omit hours without a partner at
    session edges, so their long-term candles are aggregated from the HOUR candles
    behind them instead (``with_source``), over the same window. Only buckets that
    had fully closed by the decision time, with no missing constituent, are used.
    Until 210 such buckets exist, no decision is made and the current position is
    held, as the online strategy skips a cycle with fewer than 210 completed
    long-term broker candles.
    Online reads native long-term candles or pairs native HOUR candles for HOUR_2.
    Both paths require the latest expected pair when using HOUR_2.
    """

    hma_period: int = signals.MULTIPLE_HMA_HMA_PERIOD
    long_term: str = signals.MULTIPLE_HMA_LONG_TERM
    time_frame: str = signals.MULTIPLE_HMA_SHORT_TERM
    name: str = "Multiple HMA"
    source: tuple = field(default=(), repr=False)
    position_aware = True

    def __post_init__(self):
        _period(self.hma_period, "HMA period", 2)
        if self.long_term not in MINUTES or self.time_frame not in MINUTES:
            raise ValueError("Unsupported multiple-HMA timeframe")
        ratio, remainder = divmod(MINUTES[self.long_term], MINUTES[self.time_frame])
        if ratio < 2 or remainder:
            raise ValueError(
                f"--long-term {self.long_term} must be a whole multiple, at least twice, "
                f"of the signal --time-frame {self.time_frame}"
            )

    @property
    def source_timeframe(self):
        """The finer candles the long-term input needs, or None for the signal candles."""
        return "HOUR" if self.time_frame == HOUR_2 else None

    def with_source(self, candles):
        """This strategy with the completed HOUR candles behind its HOUR_2 signals."""
        return replace(self, source=tuple(candles))

    @cached_property
    def _source_groups(self):
        # A group's members and close are fixed once it ends, so selecting groups by
        # end time at each decision is the same as aggregating up to that decision.
        groups = completed_groups(self.source, self.long_term, as_of=self.source[-1].end)
        starts = [floor_time(members[0].timestamp, self.long_term) for members in groups]
        return (starts, [start + duration(self.long_term) for start in starts],
                _ask_closes(members[-1] for members in groups))

    @property
    def ratio(self):
        return MINUTES[self.long_term] // MINUTES[self.time_frame]

    @property
    def warmup(self):
        # 210 complete long-term buckets, plus the bucket still in progress at
        # the newest close and the bucket cut off at the oldest one.
        long_history = self.ratio * (MULTIPLE_HISTORY + 2)
        if self.long_term == HOUR_2:
            # Reserve finer candles consumed by unpaired hours at session edges.
            long_history += (MINUTES["HOUR"] // MINUTES[self.time_frame]) * (MULTIPLE_HISTORY // 2)
        return max(3 * self.hma_period, long_history)

    def long_term_closes(self, candles):
        """Closes of the newest 210 complete long-term candles: each bucket's close
        is the close of its last constituent, as in the OHLC aggregation."""
        as_of = candles[-1].end
        if self.source_timeframe:
            if not self.source or self.source[-1].end < as_of:
                raise DataError(
                    f"{HOUR_2} signals need their completed {self.source_timeframe} candles "
                    f"to build {self.long_term} candles"
                )
            starts, ends, closes = self._source_groups
            first = bisect_left(starts, candles[0].timestamp)
            return closes[first:bisect_right(ends, as_of)][-MULTIPLE_HISTORY:]
        groups = completed_groups(candles, self.long_term, as_of=as_of)
        if self.long_term == HOUR_2:
            expected = floor_time(as_of, HOUR_2) - duration(HOUR_2)
            if not groups or groups[-1][0].timestamp != expected:
                return []
        return _ask_closes(members[-1] for members in groups[-MULTIPLE_HISTORY:])

    def target(self, candles, position):
        if candles[-1].timeframe != self.time_frame:
            raise ValueError("Candles do not match the configured signal timeframe")
        closes = self.long_term_closes(candles)
        if len(closes) < MULTIPLE_HISTORY:
            return position  # Online: insufficient_completed_history skips the cycle.
        trend, trigger = signals.multiple_hma_signals(
            closes, _ask_closes(candles[-3 * self.hma_period:]), self.hma_period)
        return signals.agreement_target(trend, trigger, position)
