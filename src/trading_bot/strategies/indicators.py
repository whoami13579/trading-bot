from __future__ import annotations
import logging
import math
from trading_bot.backtesting.timeframes import HOUR_2
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from trading_bot.api.client import TradingApi
from typing import Any, List

_LOGGER = logging.getLogger(__name__)

def _validate_period(period: int, minimum: int = 1) -> None:
    if not isinstance(period, int) or isinstance(period, bool) or period < minimum:
        raise ValueError(f"Period must be an integer of at least {minimum}")

def calculate_wma(prices: list[float], period: int) -> float:
    """Calculates the Weighted Moving Average (WMA)."""
    _validate_period(period)
    if len(prices) < period:
        return 0.0

    subset = prices[-period:]
    weight_sum = sum(range(1, period + 1))
    weighted_val = sum(p * (i + 1) for i, p in enumerate(subset))
    return weighted_val / weight_sum

def calculate_hma(prices: list[float], period: int) -> list[float]:
    """
    Calculates the Hull Moving Average sequence.
    Formula: WMA(2*WMA(n/2) - WMA(n), sqrt(n))
    """
    _validate_period(period, minimum=2)
    half_period = period // 2
    sqrt_period = int(math.sqrt(period))

    # We need a series of 'raw' HMA values to calculate the final WMA smoothing
    raw_hma: list[float] = []

    # Generate the raw HMA series
    # We need enough history to calculate the WMAs
    for i in range(len(prices)):
        if i < period:
            continue

        current_slice = prices[: i + 1]
        wma_half = calculate_wma(current_slice, half_period)
        wma_full = calculate_wma(current_slice, period)

        raw_val = (2 * wma_half) - wma_full
        raw_hma.append(raw_val)

    # Final smoothing: WMA of the raw_hma series over sqrt(period)
    final_hma: list[float] = []
    for j in range(len(raw_hma)):
        if j < sqrt_period:
            continue
        final_hma.append(calculate_wma(raw_hma[: j + 1], sqrt_period))

    return final_hma


def calculate_sma(prices, period)->float:
    """Calculates Simple Moving Average for a specific window."""
    _validate_period(period)
    if len(prices) < period:
        raise ValueError("Not enough history for SMA")
    return sum(prices[-period:]) / period


def calculate_ema(prices, span, smoothing=2)->list[float]:
    _validate_period(span)
    if len(prices) < span:
        raise ValueError("Not enough history for EMA")

    # Calculate the multiplier
    multiplier = smoothing / (1 + span)

    # Start with the SMA for the first EMA value
    ema = sum(prices[:span]) / span
    ema_values: list = [None] * (span - 1) + [ema]

    # Calculate EMA for the remaining prices
    for price in prices[span:]:
        ema = (price - ema) * multiplier + ema
        ema_values.append(ema)

    return ema_values

# The multiple-indicator vote reads exactly this many closes of its timeframe.
MULTIPLE_HISTORY = 210
MULTIPLE_PERIODS = (10, 20, 30, 50, 100, 200)
MULTIPLE_HMA_PERIOD = 9 * 3


def multiple_signal(prices: list[float], *, diagnostics=False) -> str:
    """Thirteen votes: six SMAs, six EMAs and an HMA27 slope; BUY/SELL above +/-1, else Neutral."""
    buy_or_sell = 0
    if len(prices) < max(MULTIPLE_PERIODS):
        raise ValueError("Not enough history for the multiple-indicator signal")
    if diagnostics:
        _LOGGER.debug("Vote latest ask close: %.5f", prices[-1])

    for period in MULTIPLE_PERIODS:
        sma_value = calculate_sma(prices, period)
        if diagnostics:
            _LOGGER.debug("Vote SMA(%d): %.5f", period, sma_value)
        if prices[-1] < sma_value:
            buy_or_sell -= 1
        else:
            buy_or_sell += 1

    for period in MULTIPLE_PERIODS:
        ema_values = calculate_ema(prices, period)
        if diagnostics:
            _LOGGER.debug("Vote EMA(%d): %.5f", period, ema_values[-1])
        if prices[-1] < ema_values[-1]:
            buy_or_sell -= 1
        else:
            buy_or_sell += 1

    hma_values = calculate_hma(prices, MULTIPLE_HMA_PERIOD)
    if len(hma_values) < 2:
        raise ValueError("Not enough history for an HMA slope signal")
    if hma_values[-2] < hma_values[-1]:
        buy_or_sell += 1
    else:
        buy_or_sell -= 1
    if diagnostics:
        _LOGGER.debug("Vote HMA(%d) previous: %.5f | current: %.5f | Vote score: %+d",
                      MULTIPLE_HMA_PERIOD, hma_values[-2], hma_values[-1], buy_or_sell)

    if 1 < buy_or_sell:
        return "BUY"
    elif buy_or_sell < -1:
        return "SELL"
    else:
        return "Neutral"


def calculate_multiple(tradingApi: TradingApi, symbol: str, time_frame: str)->str:
    """Legacy vote helper. Native history may include the forming candle.

    Online strategies use ``completed_history`` with the cycle boundary.
    """
    prices = tradingApi.getHistoricalPricesList(symbol, time_frame, MULTIPLE_HISTORY)
    return multiple_signal(prices)

def hma_signal(prices: list[float], hma_period: int, *, diagnostics=False) -> str:
    """The live HMA slope rule; a flat slope is SELL, preserving existing behavior."""
    hma_values = calculate_hma(prices, hma_period)
    if len(hma_values) < 2:
        raise ValueError("Not enough history for an HMA slope signal")
    if diagnostics:
        _LOGGER.debug("HMA(%d) previous: %.5f | current: %.5f", hma_period, hma_values[-2], hma_values[-1])
    return "BUY" if hma_values[-2] < hma_values[-1] else "SELL"


def calculate_hma_result(tradingApi: TradingApi, symbol: str, time_frame: str, hma_period: int,
                         completed_by=None, *, diagnostics=False) -> str | None:
    """HMA slope signal. With ``completed_by`` (a UTC cycle boundary), only candles
    completed by then are used, and None is returned when the candle expected for that
    boundary is missing, so the caller skips the cycle."""
    if completed_by is None:
        prices = tradingApi.getHistoricalPricesList(symbol, time_frame, hma_period * 3)
        return hma_signal(prices, hma_period, diagnostics=diagnostics)
    if time_frame == HOUR_2:
        prices = completed_history(tradingApi, symbol, time_frame, hma_period * 3, completed_by)
        return None if prices is None else hma_signal(prices, hma_period, diagnostics=diagnostics)
    from trading_bot.utils.candles import completed_closes

    history, _ = tradingApi.getHistoricalPrices(symbol, time_frame, hma_period * 3)
    prices = completed_closes(history, time_frame, completed_by)
    return None if prices is None else hma_signal(prices, hma_period, diagnostics=diagnostics)


def completed_history_request(count: int) -> int:
    """Candles read for ``count`` completed ones: one more than needed, because the
    broker's newest candle is usually the one that has just started forming."""
    return count + 1


def completed_history_probe(time_frame: str, count: int) -> tuple[str, int]:
    """The native history request used for a completed-candle window."""
    if time_frame == HOUR_2:
        from trading_bot.api.candle_history import hour_two_request

        return hour_two_request(count)
    return time_frame, completed_history_request(count)


def check_completed_history(count: int, needed_for: str, *, time_frame: str | None = None) -> None:
    """Raise ValueError, before any broker request, when ``count`` completed candles
    cannot be read in one Capital.com price request (at most 1000 candles)."""
    from trading_bot.api.markets import MAX_HISTORICAL_PRICES

    if time_frame == HOUR_2:
        try:
            completed_history_probe(time_frame, count)
        except ValueError as error:
            raise ValueError(f"{needed_for}: {error}") from None
        return
    requested = completed_history_request(count)
    if requested > MAX_HISTORICAL_PRICES:
        raise ValueError(
            f"{needed_for} needs {count} completed candles, read as {requested} (the newest "
            f"candle is usually still forming); Capital.com returns at most "
            f"{MAX_HISTORICAL_PRICES} candles per request, so at most "
            f"{MAX_HISTORICAL_PRICES - 1} completed candles are supported online"
        )


def completed_history(tradingApi: TradingApi, symbol: str, time_frame: str, count: int,
                      completed_by) -> list[float] | None:
    """The newest ``count`` ask closes of candles completed by ``completed_by`` (the
    UTC cycle boundary), or None when the cycle must be skipped: the expected candle
    is missing or misaligned, the data is malformed or misaligned, or fewer than
    ``count`` candles have completed.

    The strict alignment policy of ``completed_closes`` applies: every selected candle
    starts on its UTC timeframe grid and the newest is exactly the expected one.
    """
    if time_frame == HOUR_2:
        from trading_bot.api.candle_history import read_hour_two_closes

        return read_hour_two_closes(tradingApi, symbol, count, completed_by)

    from trading_bot.utils.candles import completed_closes
    history, _ = tradingApi.getHistoricalPrices(symbol, *completed_history_probe(time_frame, count))
    return completed_closes(history, time_frame, completed_by, count=count, aligned=True)


def two_ema_signal(prices: list[float], long_period: int, short_period: int, *, diagnostics=False) -> str:
    """EMA trend rule: SELL when EMA(short) < EMA(long) over exactly these prices, else BUY."""
    long_period_ema_values = calculate_ema(prices, long_period)
    short_period_ema_values = calculate_ema(prices, short_period)

    long_period_ema = long_period_ema_values[-1]
    short_period_ema = short_period_ema_values[-1]
    if diagnostics:
        _LOGGER.debug("EMA(%d): %.5f | EMA(%d): %.5f",
                      short_period, short_period_ema, long_period, long_period_ema)

    if short_period_ema < long_period_ema:
        return "SELL"
    else:
        return "BUY"


def calculate_two_ema_result(tradingApi: TradingApi, symbol: str, time_frame: str, long_period: int, short_period: int)->str:
    """Legacy trend helper. Native history may include the forming candle.

    Online strategies use ``completed_history`` with the cycle boundary.
    """
    prices = tradingApi.getHistoricalPricesList(symbol, time_frame, long_period)
    return two_ema_signal(prices, long_period, short_period)
