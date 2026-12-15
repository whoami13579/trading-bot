"""Pure signal and position rules shared by the online strategies and their backtests.

No broker, account, network or file access. The online strategy modules import
their default periods and timeframes from here, so a backtest's defaults are
the online defaults by construction. Every function takes plain price lists
(oldest first) and returns "BUY", "SELL" or None (or "Neutral" where the
online rule has one).
"""

import logging

from trading_bot.strategies.indicators import (
    MULTIPLE_HISTORY,
    calculate_sma,
    hma_signal,
    multiple_signal,
    two_ema_signal,
)

# moving_average.py: the ask open of the last 20 one-minute candles.
MOVING_AVERAGE_PERIOD = 20
# sma.py: SMA 9 / SMA 21 over the ask opens of one-minute candles.
SMA_FAST_PERIOD = 9
SMA_SLOW_PERIOD = 21
# moving_average.py and sma.py poll one-minute candles every 60 seconds.
POLLING_TIME_FRAME = "MINUTE"
# ema_hma.py: EMA 200 / EMA 20 trend and HMA16 slope on 5-minute ask closes.
EMA_HMA_LONG_PERIOD = 200
EMA_HMA_SHORT_PERIOD = 20
EMA_HMA_HMA_PERIOD = 16
EMA_HMA_TIME_FRAME = "MINUTE_5"
# multiple_hma.py: HMA20 slope on 30-minute closes and the 4H multiple vote.
MULTIPLE_HMA_HMA_PERIOD = 20
MULTIPLE_HMA_SHORT_TERM = "MINUTE_30"
MULTIPLE_HMA_LONG_TERM = "HOUR_4"
_LOGGER = logging.getLogger(__name__)


def check_period(value, name: str, minimum: int) -> None:
    """Raise ValueError unless ``value`` is an integer of at least ``minimum``."""
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer of at least {minimum}")


def check_ema_hma_periods(long_period, short_period, hma_period) -> None:
    """ema-hma period rules, shared by the online strategy and its backtest."""
    check_period(long_period, "EMA long period", 2)
    check_period(short_period, "EMA short period", 1)
    check_period(hma_period, "HMA period", 2)
    if short_period >= long_period:
        raise ValueError("EMA short period must be shorter than the long period")


def price_average(prices: list) -> float:
    """Arithmetic mean of the whole list (moving_average.py's rolling window)."""
    return sum(prices) / len(prices)


def price_side(value, reference):
    """BUY when value is above reference, SELL when below, None when equal."""
    if value > reference:
        return "BUY"
    if value < reference:
        return "SELL"
    return None


def moving_average_side(prices: list, *, diagnostics=False) -> str | None:
    """moving_average.py: the newest price against the mean of the window."""
    newest = prices[-1]
    mean = price_average(prices)
    if diagnostics:
        _LOGGER.debug("Latest ask open: %.5f | Moving average: %.5f", newest, mean)
    return price_side(newest, mean)


def sma_side(prices: list, fast_period: int, slow_period: int, *, diagnostics=False) -> str | None:
    """sma.py: SMA(fast) against SMA(slow) over the newest prices."""
    fast = calculate_sma(prices, fast_period)
    slow = calculate_sma(prices, slow_period)
    if diagnostics:
        _LOGGER.debug("Latest ask open: %.5f | SMA(%d): %.5f | SMA(%d): %.5f",
                      prices[-1], fast_period, fast, slow_period, slow)
    return price_side(fast, slow)


def configured_side_target(signal: str | None, direction: str) -> str | None:
    """hma: the configured side while the signal agrees with it, otherwise flat (None)."""
    return direction if signal == direction else None


def reversal_target(side: str | None, position: str | None) -> str | None:
    """moving-average and sma: a side signal moves to that side; no signal holds.

    The online loops send the opposite order when the tracked side changes and
    never send one while the side is unchanged or the values are equal.
    """
    return side or position


def agreement_target(trend: str, trigger: str, position: str | None) -> str | None:
    """ema-hma and multiple-hma: disagreement closes the position; agreement opens
    the agreed side only when flat. An existing position is held while they agree,
    even if it is on the other side (the online loops only open when no position
    exists and only close when the signals disagree)."""
    if trend != trigger:
        return None
    return trigger if position is None else position


def ema_hma_history(long_period: int, hma_period: int) -> int:
    """ema-hma: completed closes one decision reads (the backtest's warm-up)."""
    return max(long_period, 3 * hma_period)


def ema_hma_signals(closes: list, long_period: int, short_period: int,
                    hma_period: int, *, diagnostics=False) -> tuple[str, str]:
    """ema-hma (trend, trigger) from the newest completed closes, oldest first.

    EMA(short)/EMA(long) over exactly the newest ``long_period`` closes and the HMA
    slope over the newest ``3 * hma_period``: the windows of the original online
    reads, now of completed candles only (issue #11). Online and backtest both call
    this, so identical completed closes give identical signals.
    """
    return (two_ema_signal(closes[-long_period:], long_period, short_period, diagnostics=diagnostics),
            hma_signal(closes[-3 * hma_period:], hma_period, diagnostics=diagnostics))


def multiple_hma_signals(long_term_closes: list, short_term_closes: list,
                         hma_period: int, *, diagnostics=False) -> tuple[str, str]:
    """multiple-hma (vote, trigger): the 13-indicator vote over exactly the newest
    210 completed long-term closes and the HMA slope over the newest
    ``3 * hma_period`` completed short-term closes. Shared by online and backtest."""
    return (multiple_signal(long_term_closes[-MULTIPLE_HISTORY:], diagnostics=diagnostics),
            hma_signal(short_term_closes[-3 * hma_period:], hma_period, diagnostics=diagnostics))
