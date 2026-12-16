"""Replay the online strategies on recorded reads with the production signal code.

The inputs of one decision are the candles of the recorded read, preceded by older
candles from the reference history, because most recorded reads hold only the newest
few. When the response joined the ask prices of a neighbouring candle to each timestamp,
the older candles are shifted the same way: full-depth reads show that the whole
response is (see RESULTS.md). They are handed to the unchanged production functions through a minimal
``getHistoricalPrices`` stand-in, so selection, alignment, indicators and position rules
are the online ones.
"""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from functools import lru_cache

from trading_bot.strategies import hma, moving_average, signals, sma
from trading_bot.strategies.indicators import (
    MULTIPLE_HISTORY, completed_history, hma_signal, multiple_signal, two_ema_signal,
)
from trading_bot.utils.candles import completed_closes, newest_opens

from datetime import datetime, timezone

from candle_latency.candles import CLOSE_ASK, OPEN_ASK, START, iso
from candle_latency.observations import ALIGNED, ASK, NEWER, OLDER

BUY, SELL, FLAT = "BUY", "SELL", None


@dataclass(frozen=True)
class Strategy:
    name: str
    rule: str  # hma, ema-hma, multiple-hma, sma, moving-average
    inputs: tuple  # Timeframes; the first is the schedule.
    default: bool = True  # False: an extra configuration used only for sample size.


STRATEGIES = (
    Strategy("hma", "hma", (hma.DEFAULT_TIMEFRAME,)),
    Strategy("ema-hma", "ema-hma", (signals.EMA_HMA_TIME_FRAME,)),
    Strategy("multiple-hma", "multiple-hma",
             (signals.MULTIPLE_HMA_SHORT_TERM, signals.MULTIPLE_HMA_LONG_TERM)),
    Strategy("sma", "sma", (signals.POLLING_TIME_FRAME,)),
    Strategy("moving-average", "moving-average", (signals.POLLING_TIME_FRAME,)),
    Strategy("hma@MINUTE_5", "hma", ("MINUTE_5",), False),
    Strategy("hma@MINUTE_15", "hma", ("MINUTE_15",), False),
    Strategy("ema-hma@MINUTE_30", "ema-hma", ("MINUTE_30",), False),
    Strategy("multiple-hma@MINUTE_5/HOUR", "multiple-hma", ("MINUTE_5", "HOUR"), False),
)

# The same pure functions, memoized: most policies see identical closes at a boundary.
_hma = lru_cache(200_000)(lambda closes, period: hma_signal(list(closes), period))
_ema = lru_cache(200_000)(lambda closes, a, b: two_ema_signal(list(closes), a, b))
_vote = lru_cache(200_000)(lambda closes: multiple_signal(list(closes)))


class History:
    """Reference candles of one series, oldest first."""

    def __init__(self, rows):
        self.rows = sorted(rows, key=lambda row: row[START])
        self.starts = [row[START] for row in self.rows]

    def before(self, start, count):
        end = bisect_left(self.starts, start)
        return self.rows[max(0, end - count):end]

    def until(self, start, count):
        """Newest ``count`` candles starting at or before ``start``."""
        end = bisect_right(self.starts, start)
        return self.rows[max(0, end - count):end]


class Served:
    """``getHistoricalPrices`` over fixed rows: what one broker response contained."""

    def __init__(self, rows):
        self.rows = rows

    def getHistoricalPrices(self, symbol, timeframe, count):
        return {"prices": [
            {"snapshotTimeUTC": iso(row[START])[:-1], "openPrice": {"ask": row[OPEN_ASK]},
             "closePrice": {"ask": row[CLOSE_ASK]}} for row in self.rows[-count:]]}, 200


SHIFT = {OLDER: -1, NEWER: 1}


def with_ask_of(row, other):
    """``row`` with the ask prices of ``other``: what a shifted response contains."""
    mixed = list(row)
    mixed[ASK] = other[ASK]
    return tuple(mixed)


def served(read, history, count, association=ALIGNED):
    """The full response a production read would have returned at that moment."""
    missing = count - len(read.rows)
    if missing <= 0:
        return Served(list(read.rows))
    older = history.before(read.rows[0][START], missing + 1)
    distance = SHIFT.get(association, 0)
    if distance:
        first = bisect_left(history.starts, read.rows[0][START]) - len(older)
        older = [with_ask_of(row, history.rows[max(0, first + i + distance)])
                 for i, row in enumerate(older)]
    return Served(list(older) + list(read.rows))


def reference(history, boundary, count, *, include_forming):
    """The settled view of a boundary: every candle final, none newer than allowed."""
    newest = boundary if include_forming else boundary - 1
    return Served(history.until(newest, count))


def closes(api, timeframe, count, boundary):
    return completed_history(api, "", timeframe, count, datetime.fromtimestamp(boundary, timezone.utc))


def signal(strategy, apis, boundary):
    """The strategy value from one response per input timeframe; None skips the cycle.

    For sma and moving-average the value is the price window itself, as online.
    """
    when = datetime.fromtimestamp(boundary, timezone.utc)
    first = apis[0]
    if strategy.rule == "hma":
        period = hma.DEFAULT_HMA_PERIOD  # As calculate_hma_result(completed_by=...).
        payload, _ = first.getHistoricalPrices("", strategy.inputs[0], 3 * period)
        prices = completed_closes(payload, strategy.inputs[0], when)
        return None if prices is None else _hma(tuple(prices), period)
    if strategy.rule == "ema-hma":
        long_, short, period = (signals.EMA_HMA_LONG_PERIOD, signals.EMA_HMA_SHORT_PERIOD,
                                signals.EMA_HMA_HMA_PERIOD)
        prices = closes(first, strategy.inputs[0], signals.ema_hma_history(long_, period), boundary)
        if prices is None:
            return None  # The two calls below are signals.ema_hma_signals.
        return _ema(tuple(prices[-long_:]), long_, short), _hma(tuple(prices[-3 * period:]), period)
    if strategy.rule == "multiple-hma":
        period = signals.MULTIPLE_HMA_HMA_PERIOD
        long_ = closes(apis[1], strategy.inputs[1], MULTIPLE_HISTORY, boundary)
        short = None if long_ is None else closes(first, strategy.inputs[0], 3 * period, boundary)
        if short is None:
            return None  # The two calls below are signals.multiple_hma_signals.
        return _vote(tuple(long_[-MULTIPLE_HISTORY:])), _hma(tuple(short[-3 * period:]), period)
    count = signals.SMA_SLOW_PERIOD if strategy.rule == "sma" else signals.MOVING_AVERAGE_PERIOD
    payload, _ = first.getHistoricalPrices("", strategy.inputs[0], count)
    return newest_opens(payload, count)


def needed(strategy, timeframe):
    """Candles to serve: the production request size."""
    if strategy.rule == "hma":
        return 3 * hma.DEFAULT_HMA_PERIOD
    if strategy.rule == "ema-hma":
        return signals.EMA_HMA_LONG_PERIOD + 1
    if strategy.rule == "multiple-hma":
        return (MULTIPLE_HISTORY if timeframe == strategy.inputs[1]
                else 3 * signals.MULTIPLE_HMA_HMA_PERIOD) + 1
    return signals.SMA_SLOW_PERIOD


def comparable(strategy, value):
    """The decision content of a value: the side for the open-price strategies."""
    if value is None:
        return None
    if strategy.rule == "sma":
        return signals.sma_side(value, signals.SMA_FAST_PERIOD, signals.SMA_SLOW_PERIOD)
    if strategy.rule == "moving-average":
        return signals.moving_average_side(value)
    return value


class Position:
    """Sequential position of one policy, following the online decision rules."""

    def __init__(self, strategy):
        self.strategy = strategy
        self.side = FLAT
        self.startup = moving_average.StartupCross() if strategy.rule == "moving-average" else None

    def step(self, value):
        """New side after one boundary. An unavailable signal keeps the position."""
        if value is None or (self.startup is not None and not self.startup.ready(value)):
            return self.side
        rule = self.strategy.rule
        if rule == "hma":
            wanted = signals.configured_side_target(value, hma.DEFAULT_DIRECTION)
        elif rule in ("ema-hma", "multiple-hma"):
            wanted = signals.agreement_target(*value, self.side)
        else:
            module = sma if rule == "sma" else moving_average
            wanted = module.target(value, self.side)
            wanted = self.side if wanted == "HOLD" else wanted
        self.side = wanted
        return self.side


def compare_paths(boundaries, candidate, reference_path):
    """Classify position differences between two sequential paths over ``boundaries``.

    Each reference entry is matched, delayed (the candidate takes that side later while
    the reference still holds it) or missed; each reference exit is matched, delayed or
    anticipated. Candidate transitions with no reference counterpart are unintended.
    A reversal is an exit and an entry at one boundary.
    """
    counts = dict.fromkeys(("boundaries", "position_differs", "entries", "entries_delayed",
                            "entries_missed", "entries_unintended", "exits", "exits_delayed",
                            "exits_unintended", "reversals", "reversals_differ"), 0)
    counts["boundaries"] = len(boundaries)
    before_c = before_r = FLAT
    for i, (c, r) in enumerate(zip(candidate, reference_path)):
        counts["position_differs"] += c != r
        if r != before_r:
            if before_r is not FLAT and r is not FLAT:
                counts["reversals"] += 1
                counts["reversals_differ"] += c != r or before_c != before_r
            if r is not FLAT:
                counts["entries"] += 1
                if c != r:
                    later = i + 1
                    while later < len(candidate) and reference_path[later] == r and candidate[later] != r:
                        later += 1
                    held = later < len(candidate) and reference_path[later] == r
                    counts["entries_delayed" if held else "entries_missed"] += 1
            if before_r is not FLAT:
                counts["exits"] += 1
                counts["exits_delayed"] += c == before_r
        if c != before_c:
            if c is not FLAT and r != c:
                counts["entries_unintended"] += 1
            if before_c is not FLAT and r == before_c:
                counts["exits_unintended"] += 1
        before_c, before_r = c, r
    return counts
