"""Bounded Capital.com reads for the internal two-hour timeframe."""

from trading_bot.api.markets import MAX_HISTORICAL_PRICES
from trading_bot.backtesting.models import DataError
from trading_bot.backtesting.timeframes import HOUR_2
from trading_bot.utils.candles import hour_two_closes


def hour_two_request(count):
    if type(count) is not int or count <= 0:
        raise ValueError("HOUR_2 history count must be a positive integer")
    minimum = 2 * count + 2  # Two source hours per pair, plus up to two newer rows.
    if minimum > MAX_HISTORICAL_PRICES:
        limit = (MAX_HISTORICAL_PRICES - 2) // 2
        raise ValueError(
            f"{HOUR_2} needs {count} completed candles, requiring at least {minimum} HOUR rows; "
            f"Capital.com returns at most {MAX_HISTORICAL_PRICES} rows per request, "
            f"so request between 1 and {limit} completed {HOUR_2} candles"
        )
    # Allow for unmatched hours at session edges without adding a second request.
    return "HOUR", min(minimum + count // 2, MAX_HISTORICAL_PRICES)


def read_hour_two_closes(api, symbol, count, boundary):
    payload, status = api.getHistoricalPrices(symbol, *hour_two_request(count))
    if status != 200:
        raise DataError("Native HOUR history unavailable for HOUR_2")
    return hour_two_closes(payload, symbol, boundary, count)
