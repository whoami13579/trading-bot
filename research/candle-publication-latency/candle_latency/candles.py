"""Candle identity, normalization and classification of one price response.

A stored row is ``[start, open_bid, open_ask, high_bid, high_ask, low_bid, low_ask,
close_bid, close_ask, volume]`` with ``start`` in whole UTC epoch seconds, taken from
``snapshotTimeUTC`` (the interval start). ``snapshotTime`` is account-local and unused.
"""

from datetime import datetime, timezone
import hashlib
import math

from trading_bot.backtesting.timeframes import MINUTES

FIELDS = ("open_bid", "open_ask", "high_bid", "high_ask", "low_bid", "low_ask",
          "close_bid", "close_ask")
START, OPEN_ASK, CLOSE_BID, CLOSE_ASK, VOLUME = 0, 2, 7, 8, 9


class MalformedCandles(ValueError):
    """The response is not an ordered list of finite bid/ask OHLC candles."""


def epoch(stamp: str) -> int:
    """UTC epoch seconds of a broker timestamp; a missing offset means UTC."""
    value = datetime.fromisoformat(stamp)
    value = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    seconds = value.timestamp()
    if seconds != int(seconds):
        raise MalformedCandles("fractional_candle_timestamp")
    return int(seconds)


def iso(seconds) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def span(timeframe: str) -> int:
    return MINUTES[timeframe] * 60


def parse(payload) -> list[list]:
    try:
        rows = []
        for item in payload["prices"]:
            row = [epoch(item["snapshotTimeUTC"])]
            for side in ("openPrice", "highPrice", "lowPrice", "closePrice"):
                row += [item[side]["bid"], item[side]["ask"]]
            row.append(item.get("lastTradedVolume"))
            rows.append(row)
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        if isinstance(error, MalformedCandles):
            raise
        raise MalformedCandles("invalid_candle_fields") from None
    for row in rows:
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                   for v in row[1:9]):
            raise MalformedCandles("non_finite_price")
    if any(a[0] >= b[0] for a, b in zip(rows, rows[1:])):
        raise MalformedCandles("unordered_or_duplicate_candles")
    return rows


def fingerprint(row) -> str:
    """Identity of the eight bid/ask OHLC values (volume excluded, reported separately)."""
    return hashlib.sha256(repr([float(v) for v in row[1:9]]).encode()).hexdigest()[:16]


def classify(rows, timeframe: str, boundary: int) -> dict:
    """What a response says about ``boundary``, keeping the distinct cases apart.

    ``expected``: the candle that completes exactly at the boundary is listed.
    ``forming``: the candle that starts at the boundary is listed.
    ``later``: candles starting after the boundary (a late read crossed the next one).
    ``misaligned``: starts off the UTC grid of the timeframe.
    """
    step = span(timeframe)
    starts = [row[START] for row in rows]
    return {"expected": boundary - step in starts, "forming": boundary in starts,
            "later": sum(start > boundary for start in starts),
            "misaligned": sum(start % step != 0 for start in starts),
            "newest": starts[-1] if starts else None}
