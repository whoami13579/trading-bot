"""Candidate reading policies, decided from the reads available so far and nothing else.

``decide`` pulls the reads of one boundary in request order and returns as soon as the
policy accepts or gives up, so a decision cannot depend on a later read. That alone does
not rule out later information: a check judged on a window longer than the recorded
response sees candles filled in afterwards. ``evidence`` tells the two apart.
"""

from dataclasses import dataclass

from candle_latency.candles import START, span

COMPLETED, OPENING = "completed", "opening"


@dataclass(frozen=True)
class Outcome:
    """How a policy ended. ``rounds`` holds every read it made, one tuple per attempt
    with one read per input; the last round is the accepted one, if any was accepted."""

    accepted: bool
    rounds: tuple
    scheduled: int  # Intended offset of the last round.

    @property
    def read(self):
        """The accepted read of a single input; None: the cycle is skipped."""
        return self.rounds[-1][0] if self.accepted else None

    @property
    def requests(self):
        return sum(map(len, self.rounds))

    @property
    def waited(self):
        """Seconds after the boundary when the last response of the last round arrived."""
        return max(read.done - read.boundary for read in self.rounds[-1])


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
    window: object = None  # read -> the candles of a request of the strategy's own size.
    wide: object = None  # read -> the same for a request of at least WIDE candles.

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

    def sound(self, read, wide=False):
        """The lightweight guard: the expected candle is listed, timestamps lie on the
        timeframe's grid in order, every candle has a valid OHLC structure on each side,
        and the sides match. It does not ask for the *next* candle, except that the
        expected candle of an opening need is the one that starts at the boundary."""
        rows = ((self.wide if wide else self.window) or (lambda x: x.rows))(read)
        return (self.value(read) is not None
                and all(row[START] % span(self.timeframe) == 0 for row in rows)
                and all(a[START] < b[START] for a, b in zip(rows, rows[1:]))
                and all(map(structured, rows))
                and (self.plausible_wide(read) if wide else self.plausible(read)))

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


def structured(row) -> bool:
    """High and low enclose open and close, for bid and ask separately."""
    return all(max(row[1 + i], row[7 + i]) <= row[3 + i] and min(row[1 + i], row[7 + i]) >= row[5 + i]
               for i in (0, 1))


def trusted_rows(read, timeframe, boundary) -> dict:
    """Candles of a pre-boundary read that had completed well before that read."""
    step = span(timeframe)
    if read is None or read.error is not None or read.done >= boundary:
        return {}
    newest = boundary - 2 * step  # The candle completing at the boundary was still forming.
    return {row[START]: row[1:9] for row in read.rows if row[START] <= newest}


SIDES, HISTORY, FORMING, COMPLETE = "sides", "history", "forming", "complete"
COMPLETE_WIDE, COMPLETE_HISTORY, SIDES_WIDE = "complete_wide", "complete_history", "sides_wide"
GUARD, GUARD_WIDE = "guard", "guard_wide"
OWN_SIZE, AT_LEAST_WIDE = (SIDES, COMPLETE, GUARD), (SIDES_WIDE, COMPLETE_WIDE, GUARD_WIDE)

# Evidence behind one decision. Only OBSERVED decisions used nothing but recorded responses.
OBSERVED, RECONSTRUCTED = "observed", "reconstructed"


def required(check, count) -> int:
    """Candles a response must hold for ``check`` to be judged on it alone, when the
    strategy requests ``count``. The other checks use whatever the response lists."""
    return count if check in OWN_SIZE else max(count, WIDE) if check in AT_LEAST_WIDE else 0


def evidence(policy, outcome, counts) -> str:
    """OBSERVED when every response the decision rests on held every candle used.

    ``counts``: the strategy's request size per input. The check must have been judged on
    recorded candles in every round, and the accepted responses must hold the whole
    request. Failed requests are observations too.
    """
    for number, reads in enumerate(outcome.rounds, 1):
        taken = outcome.accepted and number == len(outcome.rounds)
        for read, count in zip(reads, counts):
            needed = max(required(policy.check, count), count if taken else 0)
            if read.error is None and len(read.rows) < needed:
                return RECONSTRUCTED
    return OBSERVED


def passes(check, need, read) -> bool:
    """``sides``: the response alone shows no ask below bid. ``history``: older candles
    are unchanged since a read made before the boundary. ``forming``: the next candle is
    listed. ``complete``: both ``sides`` and ``forming``; ``complete_wide``: the same on a
    request of WIDE candles, as ``sides_wide`` is for ``sides``; ``complete_history``: both
    ``history`` and ``forming``; ``guard``, ``guard_wide``: see ``Need.sound``."""
    return {"": lambda: True, SIDES: lambda: need.plausible(read),
            SIDES_WIDE: lambda: need.plausible_wide(read),
            HISTORY: lambda: need.consistent(read), FORMING: lambda: need.superseded(read),
            COMPLETE: lambda: need.superseded(read) and need.plausible(read),
            COMPLETE_WIDE: lambda: need.superseded(read) and need.plausible_wide(read),
            COMPLETE_HISTORY: lambda: need.superseded(read) and need.consistent(read),
            GUARD: lambda: need.sound(read), GUARD_WIDE: lambda: need.sound(read, wide=True)}[check]()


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

    def judge(self, need):
        def accepts(read):
            # sma and moving-average use the newest opens whether or not it is the new one.
            found = read.error is None and (need.kind == OPENING or need.value(read) is not None)
            return found and passes(self.check, need, read)
        return accepts


@dataclass(frozen=True)
class AdaptiveDelay:
    """A fixed delay per series. A table fitted to data must come from earlier
    (development) observations only."""

    table: tuple  # ((key, offset), ...) where key is (epic, timeframe) or timeframe.
    default: int
    name: str = "adaptive"
    check: str = ""

    def for_series(self, epic, timeframe):
        table = dict(self.table)
        return FixedDelay(table.get((epic, timeframe), table.get(timeframe, self.default)), self.check)

    def for_decision(self, epic, timeframes):
        """One delay for a decision that reads several series: the longest of theirs."""
        return max((self.for_series(epic, t) for t in timeframes), key=lambda p: p.offset)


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

    def judge(self, need):
        streak, previous = 0, None

        def accepts(read):
            nonlocal streak, previous
            value = need.value(read)
            if value is not None and not passes(self.check, need, read):
                value = None
            streak = 0 if value is None else streak + 1 if value == previous else 1
            previous = value
            return streak >= self.matches
        return accepts


def decide(policy, supplies, needs) -> Outcome:
    """Run one policy on one or more inputs, read together at each of its offsets.

    ``supplies``: one iterator of reads per input. A round is accepted when every input
    passes in it, so all inputs of a decision come from the same attempt.
    """
    judges, rounds = [policy.judge(need) for need in needs], []
    for offset in policy.offsets:
        rounds.append(tuple(next(supply) for supply in supplies))
        verdicts = [accepts(read) for accepts, read in zip(judges, rounds[-1])]
        if all(verdicts):
            return Outcome(True, tuple(rounds), offset)
    return Outcome(False, tuple(rounds), policy.offsets[-1])


def apply_shared(policy, epic, reads, needs) -> Outcome | None:
    """One decision-level delay: every input is read at the same offsets.

    ``reads``: one {offset: read} per input. None when the recording lacks a read the
    policy would have made: the policy cannot be evaluated there, which is not a policy
    failure. Reads are supplied one at a time.
    """
    if isinstance(policy, AdaptiveDelay):
        policy = policy.for_decision(epic, [need.timeframe for need in needs])
    if policy.check in (HISTORY, COMPLETE_HISTORY) and not all(need.trusted for need in needs):
        return None

    def supply(recorded):
        for offset in policy.offsets:
            if offset not in recorded:
                raise LookupError("no_read_at_this_offset")
            yield recorded[offset]
    try:
        return decide(policy, [supply(recorded) for recorded in reads], needs)
    except LookupError:
        return None


def apply(policy, reads, epic, need) -> Outcome | None:
    """``apply_shared`` for one input."""
    return apply_shared(policy, epic, [reads], [need])
