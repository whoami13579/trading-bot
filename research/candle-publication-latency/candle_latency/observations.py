"""Load recorded runs and describe what happened to each completed candle.

Ages are seconds after the candle's completion boundary. The broker read its data at
an unknown moment between the request start (``lo``) and the response completion
(``hi``), so every age is an interval and every stabilization time is interval-censored.
"""

from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import json
import math

from candle_latency.candles import CLOSE_ASK, OPEN_ASK, START, span
from candle_latency.collector import DATA

PRICES = tuple  # Comparison keys: the values whose change counts as a revision.


def all_prices(row):
    return PRICES(row[1:9])


def close_ask(row):
    """What hma, ema-hma and multiple-hma read."""
    return row[CLOSE_ASK]


def open_ask(row):
    """What sma and moving-average read."""
    return row[OPEN_ASK]


@dataclass(frozen=True)
class Read:
    epic: str
    timeframe: str
    boundary: int | None  # None for context reads.
    offset: int | None
    sent: float
    done: float
    rows: tuple
    error: str | None = None


@dataclass
class Data:
    reads: dict = field(default_factory=lambda: defaultdict(list))  # (epic, tf) -> [Read]
    context: dict = field(default_factory=lambda: defaultdict(list))
    quotes: list = field(default_factory=list)
    misses: list = field(default_factory=list)
    clocks: list = field(default_factory=list)
    events: list = field(default_factory=list)


def load(run_ids, directory=DATA) -> Data:
    data = Data()
    for run_id in run_ids:
        with open(directory / run_id / "observations.jsonl", encoding="utf-8") as stream:
            for line in stream:
                try:
                    add(data, json.loads(line))
                except json.JSONDecodeError:
                    if line.endswith("\n"):
                        raise  # Only a torn last line (killed process) is tolerated.
    for table in (data.reads, data.context):
        for reads in table.values():
            reads.sort(key=lambda read: (read.sent, read.done))
    data.quotes.sort(key=lambda quote: quote["sent"] or 0)
    return data


def add(data, record):
    kind = record["k"]
    if kind in ("obs", "context"):
        read = Read(record["epic"], record["tf"], record.get("b"), record.get("off"),
                    record["sent"] or math.nan, record["done"] or math.nan,
                    tuple(tuple(row) for row in record.get("rows", ())), record.get("err"))
        (data.reads if kind == "obs" else data.context)[read.epic, read.timeframe].append(read)
    else:
        {"quote": data.quotes, "miss": data.misses, "clock": data.clocks,
         "event": data.events}[kind].append(record)


# A read this long after its own timeframe's latest boundary is outside the transition
# window in which the broker can answer with mixed views; only such reads are references.
SETTLED_PHASE = 28

# How a response joins its ask prices to its timestamps. The bid prices and volumes are
# expected on the right candle; a response where they are not is MIXED.
ALIGNED, OLDER, NEWER, MIXED, UNKNOWN = "aligned", "ask_older", "ask_newer", "mixed", "unknown"
BID, ASK = slice(1, 9, 2), slice(2, 9, 2)


def settled(read) -> bool:
    return read.sent % span(read.timeframe) >= SETTLED_PHASE


class Reference:
    """The newest settled reading of every candle of one series.

    A reference, not a guarantee of finality: ``age`` says how long after completion it
    was requested, and ``revisions`` lists settled readings that disagreed. Transition
    windows can outlast ``SETTLED_PHASE``, so reads that show the shift pattern against
    the most frequent value of each candle are dropped (``dropped``) before the newest
    reading is taken. Other disagreements are kept: they are revisions.
    """

    def __init__(self, data, epic, timeframe):
        self.epic, self.timeframe, self.step = epic, timeframe, span(timeframe)
        reads = data.reads[epic, timeframe] + data.context[epic, timeframe]
        reads = sorted((r for r in reads if r.error is None and r.rows and settled(r)),
                       key=lambda r: r.sent)
        values = defaultdict(Counter)
        for row, _ in self._mature(reads):
            values[row[START]][row[1:9]] += 1
        self._index({start: (start, *seen.most_common(1)[0][0]) for start, seen in values.items()})
        kept = [read for read in reads if self.association(read) not in (OLDER, NEWER)]
        self.dropped = len(reads) - len(kept)
        rows, self.age, self.revisions, self.readings = {}, {}, [], {}
        for row, age in self._mature(kept):
            start, old = row[START], rows.get(row[START])
            if old is not None and old[1:9] != row[1:9]:
                self.revisions.append((start, self.age[start], age, old, row))
            rows[start], self.age[start] = row, age
            self.readings[start] = self.readings.get(start, 0) + 1
        self._index(rows)

    def _mature(self, reads):
        """(row, age) of every candle that completed well before its read."""
        for read in reads:
            for row in read.rows:
                age = read.sent - row[START] - self.step
                if age >= SETTLED_PHASE:
                    yield row, age

    def _index(self, rows):
        self.rows = rows
        self.starts = sorted(self.rows)
        self.index = {start: i for i, start in enumerate(self.starts)}

    def neighbour(self, start, distance):
        """The candle ``distance`` places away in the series (gaps are skipped)."""
        i = self.index.get(start)
        if i is None or not 0 <= i + distance < len(self.starts):
            return None
        return self.rows[self.starts[i + distance]]

    def association(self, read) -> str:
        """Whether a response joins timestamps to the prices of those candles.

        Judged on the candles older than the newest completed one, which are long
        final. ``ask_older``: bid prices are right, and each ask price is that of the
        candle before; ``ask_newer``: that of the candle after.
        """
        return associate(read, self.rows, self.step, self.neighbour)


def associate(read, rows, step, neighbour=None) -> str:
    """``Reference.association`` against any known candles ``rows`` ({start: row})."""
    if neighbour is None:
        starts = []

        def neighbour(start, distance):
            if not starts:
                starts.extend(sorted(rows))
            i = bisect_left(starts, start) + distance
            return rows[starts[i]] if 0 <= i < len(starts) else None
    newest_completed = int(read.sent) // step * step - step
    older = [row for row in read.rows if row[START] < newest_completed and row[START] in rows]
    if not older:
        return UNKNOWN
    if all(row[1:9] == rows[row[START]][1:9] for row in older):
        return ALIGNED
    if all(row[BID] == rows[row[START]][BID] for row in older):
        for distance, label in ((-1, OLDER), (1, NEWER)):
            pairs = [(row, neighbour(row[START], distance)) for row in older]
            pairs = [(row, other) for row, other in pairs if other is not None]
            # The newest pair may itself lack final ticks.
            if pairs and all(row[ASK] == other[ASK] for row, other in pairs[:-1] or pairs):
                return label
    return MIXED


@dataclass(frozen=True)
class Sighting:
    """One read that covers the candle's place in the series; ``row`` None: not listed."""

    lo: float
    hi: float
    row: tuple | None
    offset: int | None  # Intended offset when read at the candle's own boundary.
    association: str = ALIGNED
    forming: bool = False  # The next candle was listed too.


@dataclass(frozen=True)
class Candle:
    epic: str
    timeframe: str
    start: int
    sightings: tuple
    final: tuple | None  # The reference reading; None when never listed while settled.
    reference_age: float | None

    @property
    def boundary(self):
        return self.start + span(self.timeframe)

    @property
    def own(self):
        """Reads made for the candle's own boundary: what a decision there can see."""
        return tuple(s for s in self.sightings if s.offset is not None)


def candles_of(data, epic, timeframe, reference=None) -> list[Candle]:
    """Every candle that completed at an observed boundary, with all reads covering it.

    A read covers a candle when it was requested after the candle completed and its
    oldest row is not newer than the candle. A covered candle that is absent from the
    response is a sighting with ``row=None``.
    """
    reference = reference or Reference(data, epic, timeframe)
    step = span(timeframe)
    reads = [r for r in data.reads[epic, timeframe] if r.error is None and r.rows]
    sightings = {start: [] for start in sorted({r.boundary - step for r in reads})}
    for read in reads + [r for r in data.context[epic, timeframe] if r.error is None and r.rows]:
        rows = {row[START]: row for row in read.rows}
        association = reference.association(read)
        newest_completed = int(read.sent) // step * step - step
        for start in range(read.rows[0][START], newest_completed + 1, step):
            if start in sightings:
                end = start + step
                sightings[start].append(Sighting(
                    read.sent - end, read.done - end, rows.get(start),
                    read.offset if read.boundary == end else None, association, end in rows))
    return [Candle(epic, timeframe, start, tuple(sorted(seen, key=lambda s: (s.lo, s.hi))),
                   reference.rows.get(start), reference.age.get(start))
            for start, seen in sightings.items() if seen]


FINAL, STALE, SHIFTED, ABSENT = "final", "stale", "shifted", "absent"


def state(candle, sighting, key=all_prices) -> str:
    """What one read said about a completed candle, keeping the distinct failures apart.

    ``absent``: not listed (late publication). ``shifted``: the response joined
    timestamps to other candles' prices. ``stale``: correctly joined, but the values
    differ from the reference (final ticks missing, i.e. revised later).
    """
    if sighting.row is None:
        return ABSENT
    if sighting.association in (OLDER, NEWER, MIXED) and key(sighting.row) != key(candle.final):
        return SHIFTED
    return FINAL if key(sighting.row) == key(candle.final) else STALE


@dataclass(frozen=True)
class Stabilization:
    """When the candle last read differently from its reference: in ``(lo, hi]``.

    ``lo`` is the request start of the last wrong read (0 when none was: already right
    at the first read, "by ``hi``"). ``hi`` is the response completion of the first read
    from which every later one is right. ``censored``: the last read was still wrong, so
    the time is only known to exceed ``lo`` (``hi`` is infinite).
    """

    lo: float
    hi: float
    censored: bool
    changes: int  # Observed value changes, including a first listing.


def stabilization(candle, key=all_prices, *, causes=(STALE, SHIFTED, ABSENT)) -> Stabilization | None:
    """From the reads of the candle's own boundary; None without a reference.

    ``causes`` limits what counts as wrong, to time one failure class separately: reads
    wrong for another reason are then ignored. Reads at or after the next boundary belong
    to that boundary's own transition and do not count here.
    """
    if candle.final is None or not candle.own:
        return None
    seen = [(s, state(candle, s, key)) for s in candle.own if s.lo < span(candle.timeframe)]
    seen = [(s, what) for s, what in seen if what == FINAL or what in causes]
    if not seen:
        return None
    values = [None if s.row is None else key(s.row) for s, _ in seen]
    changes = sum(a != b for a, b in zip(values, values[1:]))
    wrong = [i for i, (_, what) in enumerate(seen) if what != FINAL]
    if not wrong:
        return Stabilization(0.0, seen[0][0].hi, False, 0)
    last = wrong[-1]
    if last == len(seen) - 1:
        return Stabilization(seen[last][0].lo, math.inf, True, changes)
    return Stabilization(seen[last][0].lo, min(s.hi for s, _ in seen[last + 1:]), False, changes)


def reverted(candle, key=all_prices) -> bool:
    """A value seen, replaced and seen again at the candle's own boundary."""
    values = [None if s.row is None else key(s.row) for s in candle.own]
    runs = [v for i, v in enumerate(values) if i == 0 or v != values[i - 1]]
    return len(set(runs)) < len(runs)


def quantile(values, q):
    """Empirical quantile (inverse CDF: an observed value, never interpolated)."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def wilson(hits, n, z=1.959964):
    """95% Wilson interval of a proportion."""
    if n == 0:
        return (math.nan, math.nan)
    p, d = hits / n, 1 + z * z / n
    mid, half = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (max(0.0, (mid - half) / d), min(1.0, (mid + half) / d))
