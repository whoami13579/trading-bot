"""Candidate reading policies, decided from the reads available so far and nothing else.

``decide(reads)`` iterates over the reads of one series at one boundary in request order
and returns as soon as the policy accepts or gives up. Reads are pulled lazily, so a
decision cannot depend on a later read; the delayed reference is never passed in.
"""

from dataclasses import dataclass

from candle_latency.candles import START, span

COMPLETED, OPENING = "completed", "opening"


@dataclass(frozen=True)
class Outcome:
    read: object | None  # The accepted read; None: the cycle is skipped.
    requests: int
    waited: float  # Seconds after the boundary when the policy finished.


@dataclass(frozen=True)
class Need:
    """What a decision reads from one series.

    ``completed``: the candle that ended at the boundary (hma, ema-hma, multiple-hma).
    ``opening``: the open of the candle that starts there (sma, moving-average).
    ``trusted`` holds older candles as read before the boundary ({start: prices}).
    """

    timeframe: str
    kind: str = COMPLETED
    trusted: dict | None = None
    window: object = None  # read -> every candle the response contained.
    wide: object = None  # read -> the newest WIDE candles, had the request been that long.

    def value(self, read):
        """The needed prices, or None when the read failed or does not list them."""
        if read.error is not None:
            return None
        start = read.boundary - (span(self.timeframe) if self.kind == COMPLETED else 0)
        row = next((row for row in read.rows if row[START] == start), None)
        return None if row is None else row[1:9] if self.kind == COMPLETED else row[1:3]

    def consistent(self, read):
        """Older candles still carry the prices read for them before the boundary."""
        if not self.trusted:
            return False
        shared = [row for row in read.rows if row[START] in self.trusted]
        return bool(shared) and all(row[1:9] == self.trusted[row[START]] for row in shared)

    def plausible(self, read):
        """No sign of mismatched sides in the response itself: ask below bid is impossible
        for a real candle, and a one-candle shift of the ask prices makes it common."""
        return self._sides_match(self.window, read)

    def plausible_wide(self, read):
        """``plausible`` judged on a request of at least WIDE candles."""
        return self._sides_match(self.wide or self.window, read)

    @staticmethod
    def _sides_match(window, read):
        rows = window(read) if window else read.rows
        return sum(map(crossed, rows)) < CROSSED_LIMIT

    def superseded(self, read):
        """The response already lists the candle after the completed one. Until the broker
        lists it, the completed candle can still lack its final ticks."""
        return any(row[START] >= read.boundary for row in read.rows)


# Settled histories contain isolated crossed candles (about one in ten thousand), which
# must not block a 211-candle window for weeks.
CROSSED_LIMIT = 2
WIDE = 201  # Candles of the wide request: what ema-hma already reads.


def crossed(row) -> bool:
    return any(row[i + 1] < row[i] for i in (1, 3, 5, 7))


def trusted_rows(read, timeframe, boundary) -> dict:
    """Candles of a pre-boundary read that had completed well before that read."""
    step = span(timeframe)
    if read is None or read.error is not None or read.done >= boundary:
        return {}
    newest = boundary - 2 * step  # The candle completing at the boundary was still forming.
    return {row[START]: row[1:9] for row in read.rows if row[START] <= newest}


SIDES, HISTORY, FORMING, COMPLETE = "sides", "history", "forming", "complete"
COMPLETE_WIDE, COMPLETE_HISTORY, SIDES_WIDE = "complete_wide", "complete_history", "sides_wide"


def passes(check, need, read) -> bool:
    """``sides``: the response alone shows no ask below bid. ``history``: older candles
    are unchanged since a read made before the boundary. ``forming``: the next candle is
    listed. ``complete``: both ``sides`` and ``forming``; ``complete_wide``: the same on a
    request of WIDE candles, as ``sides_wide`` is for ``sides``; ``complete_history``: both
    ``history`` and ``forming``."""
    return {"": lambda: True, SIDES: lambda: need.plausible(read),
            SIDES_WIDE: lambda: need.plausible_wide(read),
            HISTORY: lambda: need.consistent(read), FORMING: lambda: need.superseded(read),
            COMPLETE: lambda: need.superseded(read) and need.plausible(read),
            COMPLETE_WIDE: lambda: need.superseded(read) and need.plausible_wide(read),
            COMPLETE_HISTORY: lambda: need.superseded(read) and need.consistent(read)}[check]()


@dataclass(frozen=True)
class FixedDelay:
    """One read at ``offset``. The current behavior is the read near +5 s."""

    offset: int
    check: str = ""  # See ``passes``.

    @property
    def name(self):
        return f"fixed_{self.offset}s" + (f"_{self.check}" if self.check else "")

    @property
    def offsets(self):
        return (self.offset,)

    def decide(self, reads, need):
        for read in reads:
            # sma and moving-average use the newest opens whether or not it is the new one.
            found = read.error is None and (need.kind == OPENING or need.value(read) is not None)
            found = found and passes(self.check, need, read)
            return Outcome(read if found else None, 1, read.done - read.boundary)
        raise LookupError("no_read_at_this_offset")


@dataclass(frozen=True)
class AdaptiveDelay:
    """A fixed delay per series, chosen from earlier (development) observations only."""

    table: tuple  # ((key, offset), ...) where key is (epic, timeframe) or timeframe.
    default: int
    name: str = "adaptive"

    def for_series(self, epic, timeframe):
        table = dict(self.table)
        return FixedDelay(table.get((epic, timeframe), table.get(timeframe, self.default)))


@dataclass(frozen=True)
class Verified:
    """Read at each of ``offsets`` until ``matches`` consecutive reads agree on the needed
    candle; skip when the offsets are exhausted.

    ``offsets`` bounds both the number of requests and the waiting time. Starting at the
    current +5 s it is a bounded stability verification; starting later, a hybrid.
    ``check`` adds an integrity test that every accepted read must pass.
    """

    offsets: tuple
    matches: int = 2
    check: str = ""

    @property
    def name(self):
        return (f"match{self.matches}_" + "_".join(map(str, self.offsets))
                + (f"_{self.check}" if self.check else ""))

    def decide(self, reads, need):
        streak, previous, used, waited = 0, None, 0, 0.0
        for read in reads:
            used, waited = used + 1, read.done - read.boundary
            value = need.value(read)
            if value is not None and not passes(self.check, need, read):
                value = None
            streak = 0 if value is None else streak + 1 if value == previous else 1
            previous = value
            if streak >= self.matches:
                return Outcome(read, used, waited)
        return Outcome(None, used, waited)


def apply(policy, reads, epic, need) -> Outcome | None:
    """Run ``policy`` on the recorded reads of one series and boundary ({offset: read}).

    None when the recording lacks a read the policy would have made: the policy cannot
    be evaluated there, which is not a policy failure. Reads are supplied one at a time.
    """
    if isinstance(policy, AdaptiveDelay):
        policy = policy.for_series(epic, need.timeframe)
    if policy.check in (HISTORY, COMPLETE_HISTORY) and not need.trusted:
        return None

    def supply():
        for offset in policy.offsets:
            if offset not in reads:
                raise LookupError("no_read_at_this_offset")
            yield reads[offset]
    try:
        return policy.decide(supply(), need)
    except LookupError:
        return None
