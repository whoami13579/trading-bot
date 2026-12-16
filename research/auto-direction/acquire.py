"""Prepare integrity-checked snapshots using only the public Dukascopy provider."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from trading_bot.backtesting.cache import Cache
from trading_bot.backtesting.models import Candle, DataError
from trading_bot.backtesting.providers.dukascopy import BASE, DukascopyProvider, decode
from trading_bot.backtesting.study_data import (
    acquire_dukascopy, read_snapshot, write_snapshot,
)

ARCHIVE_HASH = "f7ad8f615eb2dacd9a79417934f99f09a18da32f3c291f37ed605c4db1eda72a"
DEFAULT_DATA = Path(".cache/auto-direction")
FINE_START = datetime(2025, 9, 17, tzinfo=timezone.utc)
FINE_END = datetime(2026, 3, 1, tzinfo=timezone.utc)


def read_main(path):
    candles, metadata = read_snapshot(path)
    if (metadata["source"], metadata["interface"], metadata["candles_sha256"]) != (
        "dukascopy", BASE, ARCHIVE_HASH
    ) or any(c.source != "dukascopy" or not c.ask or c.observations > 30 for c in candles):
        raise DataError("The main dataset must match the registered public Dukascopy archive")
    return candles, metadata


def fine_candles(local_cache, archive=None):
    """Reuse only named and integrity-checked public minute packets."""
    def day(stamp):
        sides = []
        provider = DukascopyProvider(local_cache)
        for side in ("BID", "ASK"):
            key = f"{BASE}/minute/EUR-USD/{side}/{stamp.year}/{stamp.month}/{stamp.day}"
            payload = archive.get(key) if archive is not None else None
            if payload is None:
                payload = provider._bucket(side, "minute", stamp, False)
            decoded = decode(payload, "MINUTE")
            prices = dict(decoded)
            if len(prices) != len(decoded) or any(t.date() != stamp.date() for t in prices):
                raise DataError("Invalid daily packet timestamps")
            sides.append(prices)
        bid, ask = sides
        if bid.keys() != ask.keys():
            raise DataError("Unpaired bid and ask timestamps")
        return tuple(Candle(t, ask[t], "EURUSD", "MINUTE", "dukascopy", bid[t], ask[t])
                     for t in sorted(bid))

    days = [FINE_START + timedelta(days=i) for i in range((FINE_END - FINE_START).days)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        return tuple(candle for rows in pool.map(day, (d for d in days if d.weekday() != 5))
                     for candle in rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Existing public Donchian 30m snapshot")
    parser.add_argument("--packet-archive", type=Path, help="Read-only public provider packet cache")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    args = parser.parse_args()
    cache = Cache(args.data / "packets")
    archive = Cache(args.packet_archive) if args.packet_archive else None
    main_path, fine_path = (args.data / name for name in ("eurusd-30m.json.gz", "eurusd-1m.json.gz"))
    if args.archive:
        candles, metadata = read_main(args.archive)
        main_path.parent.mkdir(parents=True, exist_ok=True)
        with main_path.open("xb") as output:
            output.write(args.archive.read_bytes())
    elif main_path.exists():
        candles, metadata = read_main(main_path)
    else:
        if archive:
            # Copy only exact public Dukascopy keys to the isolated research cache.
            from trading_bot.backtesting.study_data import FETCH_START, END
            for offset in range((END - FETCH_START).days):
                day = FETCH_START + timedelta(days=offset)
                if day.weekday() == 5:
                    continue
                for side in ("BID", "ASK"):
                    key = f"{BASE}/minute/EUR-USD/{side}/{day.year}/{day.month}/{day.day}"
                    packet = archive.get(key)
                    if packet is not None:
                        cache.put(key, packet)
        candles = acquire_dukascopy(cache)
        metadata = write_snapshot(main_path, candles, {"source": "dukascopy", "interface": BASE})
        read_main(main_path)
    print(json.dumps(metadata, indent=2), flush=True)
    if fine_path.exists():
        parser.error("Fine snapshot already exists; use it for the study or choose another --data")
    minute = fine_candles(cache, archive)
    meta = write_snapshot(fine_path, minute, {
        "source": "dukascopy", "interface": BASE, "source_resolution": "MINUTE",
        "range": [FINE_START.isoformat(), FINE_END.isoformat()],
    })
    print(json.dumps(meta, indent=2), flush=True)


if __name__ == "__main__":
    main()
