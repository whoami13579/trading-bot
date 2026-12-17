"""Bounded Capital.com reads for the internal two-hour timeframe."""

from trading_bot.api.markets import MAX_HISTORICAL_PRICES
from trading_bot.backtesting.models import DataError
from trading_bot.backtesting.timeframes import HOUR_2, HOUR_2_WEEK_PAIRS
from trading_bot.utils.candles import hour_two_closes

# Closures allowed for in every window besides weekends, such as holidays. One
# closure leaves at most two hours without a partner: the last before it and the
# first after it.
OTHER_CLOSURES = 4


def _required_rows(count):
    """HOUR rows that hold ``count`` complete pairs across the allowed closures."""
    weekends = -(-count // HOUR_2_WEEK_PAIRS)
    newer = 2  # A completed first hour of the next pair and a forming hour.
    return 2 * count + newer + 2 * (weekends + OTHER_CLOSURES)


# The largest window that one price request can supply during any part of the year.
MAX_HOUR_TWO_HISTORY = max(
    count for count in range(1, MAX_HISTORICAL_PRICES // 2)
    if _required_rows(count) <= MAX_HISTORICAL_PRICES
)


def hour_two_request(count):
    if type(count) is not int or count <= 0:
        raise ValueError("HOUR_2 history count must be a positive integer")
    if count > MAX_HOUR_TWO_HISTORY:
        raise ValueError(
            f"{HOUR_2} supports between 1 and {MAX_HOUR_TWO_HISTORY} completed candles online, "
            f"not {count}: Capital.com returns at most {MAX_HISTORICAL_PRICES} HOUR rows per "
            "request, and market closures leave some of them without a pair"
        )
    # Ask for half a row per pair beyond the pairs themselves where the cap allows it.
    rows = max(_required_rows(count), 2 * count + 2 + count // 2)
    return "HOUR", min(rows, MAX_HISTORICAL_PRICES)


def read_hour_two_closes(api, symbol, count, boundary):
    resolution, rows = hour_two_request(count)
    payload, status = api.getHistoricalPrices(symbol, resolution, rows)
    if status != 200:
        raise DataError("Native HOUR history unavailable for HOUR_2")
    return hour_two_closes(payload, symbol, boundary, count, requested=rows)
