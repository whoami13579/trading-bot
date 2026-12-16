"""Sampling plan, configuration and API request budget. Pure: no clock, no network."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from trading_bot.backtesting.timeframes import MINUTES

BROKER_LIMIT_PER_SECOND = 10  # Per user and endpoint (Capital.com API documentation).
MINUTE = 60


@dataclass(frozen=True)
class Point:
    """One intended observation: read ``epic``/``timeframe`` at ``boundary + offset``."""

    due: int
    epic: str
    timeframe: str
    boundary: int
    offset: int
    tolerance: float  # A read that would start later than this is recorded as missed.


@dataclass(frozen=True)
class Config:
    name: str
    series: tuple  # ((epic, timeframe), ...)
    offsets: dict  # timeframe -> ascending seconds after the boundary
    rows: dict  # timeframe or (epic, timeframe) -> candles per read
    quotes: tuple = ()  # Epics whose bid/offer snapshot is read in one request.
    quote_offsets: tuple = ()
    workers: int = 8
    max_rate: float = 8.0
    context_hours: float = 6.0
    digest: str = ""

    def __post_init__(self):
        if not self.series or len(set(self.series)) != len(self.series):
            raise ValueError("series_must_be_unique_and_not_empty")
        if not 0 < self.max_rate < BROKER_LIMIT_PER_SECOND:
            raise ValueError("max_rate_must_stay_below_the_broker_limit")
        if not 1 <= self.workers <= 16 or self.context_hours <= 0:
            raise ValueError("invalid_workers_or_context_interval")
        for _, timeframe in self.series:
            offsets = self.offsets[timeframe]
            if timeframe not in MINUTES or not offsets or offsets[0] <= 0 or any(
                    a >= b for a, b in zip(offsets, offsets[1:])):
                raise ValueError("offsets_must_be_positive_and_ascending")
        if not all(1 <= count <= 1000 for count in self.rows.values()):
            raise ValueError("invalid_rows")

    def count(self, epic, timeframe) -> int:
        return self.rows.get((epic, timeframe)) or self.rows[timeframe]


def load(path) -> Config:
    text = Path(path).read_text(encoding="utf-8")
    raw = json.loads(text)
    series = tuple((epic, timeframe) for epic, timeframes in raw["series"].items()
                   for timeframe in timeframes)
    used = {timeframe for _, timeframe in series}
    pick = lambda table: {t: table.get(t, table["default"]) for t in used}  # noqa: E731
    return Config(
        name=raw["name"], series=series,
        offsets={t: tuple(v) for t, v in pick(raw["offsets"]).items()},
        rows={**pick(raw["rows"]), **{tuple(k.split("/")): v for k, v in raw["rows"].items() if "/" in k}},
        quotes=tuple(raw.get("quotes", {}).get("epics", ())),
        quote_offsets=tuple(raw.get("quotes", {}).get("offsets", ())),
        workers=raw["workers"], max_rate=raw["max_rate"], context_hours=raw["context_hours"],
        digest=hashlib.sha256(text.encode()).hexdigest()[:12],
    )


def tolerance(offsets, index) -> float:
    """80% of the gap to the next offset: a late read never stands in for the next point.

    The intended offset is only a label. Analysis uses the recorded request and
    response times, so a read queued behind others at a busy boundary is not mistaken
    for an on-time one.
    """
    return 0.8 * (offsets[index + 1] - offsets[index]) if index + 1 < len(offsets) else 60.0


def boundary_points(config: Config, boundary: int) -> list[Point]:
    """Every point of one minute boundary, in execution order.

    At the same due time the rarest timeframes go first, then the instruments rotate
    from one boundary to the next, so no series is systematically read last.
    """
    due = [(epic, timeframe) for epic, timeframe in config.series
           if boundary % (MINUTES[timeframe] * MINUTE) == 0]
    epics = sorted({epic for epic, _ in config.series})
    turn = boundary // MINUTE // min((MINUTES[t] for _, t in config.series), default=1)
    rank = {epic: (index - turn) % len(epics) for index, epic in enumerate(epics)}
    points = []
    if config.quotes and boundary % (5 * MINUTE) == 0:
        points += [Point(boundary + offset, "*quotes", "MINUTE_5", boundary, offset,
                         tolerance(config.quote_offsets, i))
                   for i, offset in enumerate(config.quote_offsets)]
    for epic, timeframe in due:
        offsets = config.offsets[timeframe]
        points += [Point(boundary + offset, epic, timeframe, boundary, offset, tolerance(offsets, i))
                   for i, offset in enumerate(offsets)]
    return sorted(points, key=lambda p: (p.due, p.epic != "*quotes", -MINUTES[p.timeframe],
                                         rank.get(p.epic, 0)))


def horizon(config: Config) -> int:
    return max(max(v) for v in (*config.offsets.values(), config.quote_offsets or (0,)))


def plan(config: Config, start: float, end: float):
    """Points in due order for the boundaries in ``[start, end - horizon]``.

    Only boundaries whose whole observation window fits are planned: a bounded run
    never leaves a truncated last candle, and earlier boundaries are never replayed.
    """
    first = -(-int(start) // MINUTE) * MINUTE
    first += MINUTE if first < start else 0
    last = int(end) - horizon(config)
    pending, boundary = [], first
    while boundary <= last or pending:
        if boundary <= last:
            pending += boundary_points(config, boundary)
            pending.sort(key=lambda p: p.due)  # Stable: keeps the execution order.
            boundary += MINUTE
        limit = boundary if boundary <= last else float("inf")
        while pending and pending[0].due < limit:
            yield pending.pop(0)


def budget(config: Config, start: int, end: int, window: int = 10) -> dict:
    """Planned requests: total, average and the busiest ``window`` seconds."""
    dues = [point.due for point in plan(config, start, end)]
    peak, left = 0, 0
    for right, due in enumerate(dues):
        while due - dues[left] >= window:
            left += 1
        peak = max(peak, right - left + 1)
    return {"requests": len(dues), "per_second": len(dues) / max(1, end - start),
            "peak_window_seconds": window, "peak_requests": peak,
            "peak_capacity": int(config.max_rate * window)}
