"""CSV contracts for completed Issue #24 research outputs."""

import csv
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import gzip
from pathlib import Path
from tempfile import TemporaryDirectory
from zlib import error as CompressionError

from trading_bot.backtesting.engine import Trade
from trading_bot.backtesting.models import DataError

TRADE_FIELDS = (*[field.name for field in fields(Trade)],
                "entry_signal_time", "exit_signal_time", "boundary_exit",
                "midpoint_gross_pnl", "spread_cost", "slippage_cost",
                "financing_cost", "commission_cost", "total_cost")
TRADE_NUMBERS = ("size", "entry_price", "exit_price", "gross_pnl", "costs", "net_pnl",
                 "balance_after_closing", "midpoint_gross_pnl", "spread_cost",
                 "slippage_cost", "financing_cost", "commission_cost", "total_cost")
SUMMARY_FIELDS = ("id", "window", "start", "end", "total_trades", "net_pnl", "modeled_costs")
# The shared Decimal ledger accumulates net and costs in a different order.
RECONCILIATION_TOLERANCE = Decimal("1e-20")


def write_csv(path, rows, *, fieldnames=None):
    rows = list(rows)
    if fieldnames is None:
        if not rows:
            raise DataError(f"{path}: empty CSV requires an explicit schema")
        fieldnames = tuple(rows[0])
    opener = gzip.open if path.suffix == ".gz" else open
    with TemporaryDirectory(dir=path.parent) as work:
        temporary = Path(work) / path.name
        with opener(temporary, "wt", encoding="utf-8", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        temporary.replace(path)


def _read_rows(path, required, *, exact=False):
    opener = gzip.open if path.suffix == ".gz" else open
    try:
        with opener(path, "rt", encoding="utf-8", newline="") as source:
            reader = csv.reader(source, strict=True)
            header = next(reader, [])
            if (not set(required).issubset(header) or len(header) != len(set(header))
                    or any(not field for field in header)
                    or (exact and set(header) != set(required))):
                missing = ", ".join(sorted(set(required) - set(header)))
                detail = f"; missing fields: {missing}" if missing else ""
                raise DataError(f"{path}: invalid CSV schema{detail}")
            for values in reader:
                if len(values) != len(header):
                    raise DataError(f"{path}:{reader.line_num}: malformed CSV row width")
                yield reader.line_num, dict(zip(header, values))
    except FileNotFoundError:
        raise DataError(f"{path}: missing required experiment output") from None
    except (OSError, EOFError, csv.Error, UnicodeError, CompressionError) as exc:
        raise DataError(f"{path}: malformed or unreadable CSV ({exc})") from exc


def _number(value):
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("non-finite number")
    return number


def _timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("missing timezone")
    return stamp.astimezone(timezone.utc)


@dataclass(frozen=True)
class TradeRecord:
    exit_timestamp: datetime
    direction: str
    net_pnl: Decimal
    total_cost: Decimal


def load_trades(path, summary):
    """Validate a ledger and reconcile it with a flat-to-flat completed run."""
    try:
        count = int(summary["total_trades"])
        net = _number(summary["net_pnl"])
        costs = _number(summary["modeled_costs"])
        start = _timestamp(f'{summary["start"]}T00:00:00+00:00')
        end = _timestamp(f'{summary["end"]}T00:00:00+00:00')
        if count < 0 or start >= end:
            raise ValueError("invalid count or window")
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise DataError(f"{path}: invalid experiment summary ({exc})") from exc
    trades = []
    for line, row in _read_rows(path, TRADE_FIELDS, exact=True):
        try:
            numbers = {key: _number(row[key]) for key in TRADE_NUMBERS}
            entry = _timestamp(row["entry_timestamp"])
            exit_stamp = _timestamp(row["exit_timestamp"])
            entry_signal = _timestamp(row["entry_signal_time"])
            exit_signal = _timestamp(row["exit_signal_time"]) if row["exit_signal_time"] else None
            if (row["direction"] not in ("BUY", "SELL")
                    or not start <= entry_signal <= entry <= exit_stamp <= end
                    or row["boundary_exit"] not in ("True", "False")
                    or (exit_signal is None) != (row["boundary_exit"] == "True")
                    or (exit_signal is not None and not entry <= exit_signal <= exit_stamp)):
                raise ValueError("invalid side or trade timestamps")
            for gross, cost in (("gross_pnl", "costs"), ("midpoint_gross_pnl", "total_cost")):
                if abs(numbers[gross] - numbers[cost] - numbers["net_pnl"]) > RECONCILIATION_TOLERANCE:
                    raise ValueError("trade P&L does not reconcile with costs")
        except (ValueError, InvalidOperation) as exc:
            raise DataError(f"{path}:{line}: invalid trade record ({exc})") from exc
        trades.append(TradeRecord(exit_stamp, row["direction"], numbers["net_pnl"],
                                  numbers["total_cost"]))
    if len(trades) != count:
        raise DataError(f"{path}: trade count mismatch (records {len(trades)}, summary {count})")
    tolerance = RECONCILIATION_TOLERANCE if count else Decimal(0)
    for label, actual, expected in (
        ("net P&L", sum((trade.net_pnl for trade in trades), Decimal(0)), net),
        ("transaction costs", sum((trade.total_cost for trade in trades), Decimal(0)), costs),
    ):
        if abs(actual - expected) > tolerance:
            raise DataError(f"{path}: {label} mismatch (records {actual}, summary {expected})")
    return trades


def read_holdout_summaries(path, windows):
    summaries = {}
    seen = set()
    for line, row in _read_rows(path, SUMMARY_FIELDS):
        sid = row["id"]
        if not sid or sid in seen or row["window"] != "holdout":
            raise DataError(f"{path}:{line}: invalid or duplicate holdout summary")
        seen.add(sid)
        if sid in windows:
            if (row["start"], row["end"]) != windows[sid]:
                raise DataError(f"{path}:{line}: unexpected evaluation window for {sid}")
            summaries[sid] = row
    if missing := windows.keys() - summaries.keys():
        raise DataError(f"{path}: missing completed holdout summaries: {', '.join(sorted(missing))}")
    return summaries
