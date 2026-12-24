"""Management events and status changes to Discord notifications.

``EventFeed.poll`` reads new events and the assessed status of every monitored
instance through ``ManagementInterface`` and returns ``Notification``s:

* Events after a per-instance cursor (the store's event ``id``). The cursor starts at
  the newest event recorded when the service starts, so a restart or a Discord
  reconnection never replays history. An instance first seen later is read from its
  beginning, at most ``page`` events per poll.
* Status changes derived from ``schema.assess``: an instance that stops reporting
  (crash, hang), an overdue boundary, unowned positions on its instrument or an
  inconsistent position, and their recovery.

Order notifications keep the outcomes apart: ``REQUESTED`` (about to be sent, outcome
unknown), ``NOT SENT``, ``SUBMITTED`` (acknowledged, awaiting confirmation),
``CONFIRMED`` and ``UNCERTAIN`` (trading stopped with an uncertain order outcome).

``Throttle`` lets the first of a repeated warning through and aggregates the rest of
its window into one summary. ``Outbox`` bounds what waits for delivery.
"""

from collections import Counter, deque
from dataclasses import dataclass
import logging

from trading_bot.discord_monitor import render
from trading_bot.discord_monitor.commands import order_outcome
from trading_bot.discord_monitor.render import literal, when
from trading_bot.management import schema
from trading_bot.management.control import PAUSE_NOT_RECORDED
from trading_bot.management.interface import Command, ControlRequest

_LOGGER = logging.getLogger(__name__)

DEFAULT_THROTTLE_WINDOW = 300.0  # Seconds a repeated warning is aggregated.
DEFAULT_PAGE = 100  # Events read per instance and poll.
DEFAULT_OUTBOX_CAPACITY = 500
READ_FAILURE_THRESHOLD = 3  # Consecutive failed polls before "monitoring unavailable".
STORE = ("store", None)  # Read-health key of the store listing itself.

# Stops that need no attention; any other stop reason is also posted to errors.
NORMAL_STOPS = frozenset(("cycles_complete", "shutdown_requested", "interrupted"))

# Assessment reasons that events do not already announce.
STATUS_ALERTS = {
    "heartbeat_stale": "Stopped reporting: no heartbeat for three intervals",
    "process_not_running": "Stopped reporting: the trading process exited without recording a stop",
    "boundary_overdue": "Boundary overdue: no update after the expected boundary",
    "unowned_positions_on_instrument": "Positions not owned by this strategy are open on its instrument",
    "position_state_inconsistent": "Recorded position contradicts ownership; position unknown",
}


@dataclass
class Notification:
    categories: tuple  # config.CHANNELS names; deduplicated by channel on delivery.
    embed: dict
    severity: str = "info"
    key: tuple | None = None  # Throttled per key; None is never throttled.
    critical: bool = False  # Never collapsed into an outage summary.


def _embed(environment, instance_id, text, *, severity, fields=(), description=None,
           at=None, footer=None):
    return render.embed(render.title(environment, instance_id, text), description,
                        severity=severity, fields=[("Environment", render.environment_text(
                            environment), True), *fields], footer=footer, timestamp=at)


def classify(environment, instance_id, event, *, label=None) -> Notification | None:
    """The notification for one stored event, or None for none."""
    kind, fields, at = event.get("type"), event.get("fields") or {}, event.get("at")
    footer = f"event {event.get('id')}" + (f" · {label}" if label else "")

    def note(categories, text, severity="info", *, details=(), description=None, key=None,
             critical=False):
        return Notification(tuple(categories), _embed(
            environment, instance_id, text, severity=severity, fields=details,
            description=description, at=at, footer=footer), severity, key, critical)

    throttle = (environment, instance_id, kind)
    if kind == "lifecycle.starting":
        return note(("bot_status",), "starting", details=[
            ("Read-only run", literal(fields.get("read_only")), True)])
    if kind == "lifecycle.running":
        return note(("bot_status",), "running", "success")
    if kind == "lifecycle.stopped":
        reason = fields.get("reason")
        uncertain = fields.get("outcome_uncertain") is True
        abnormal = uncertain or reason not in NORMAL_STOPS or fields.get("lifecycle") == "halted"
        details = [("Reason", literal(reason), True),
                   ("Strategy-owned positions", literal(fields.get("owned_positions")), True),
                   ("Pending orders", literal(fields.get("pending_orders")), True),
                   ("Order outcome uncertain", "YES" if uncertain else "no", True)]
        description = ("An order outcome is UNCERTAIN: reconcile on Capital.com before "
                       "restarting." if uncertain else
                       "Open positions are not closed by a stop." if fields.get("owned_positions")
                       else None)
        categories = ("bot_status", "errors", "orders") if uncertain else (
            ("bot_status", "errors") if abnormal else ("bot_status",))
        return note(categories, f"stopped ({literal(reason)})",
                    "critical" if uncertain else "error" if abnormal else "info",
                    details=details, description=description, critical=abnormal)
    if kind == "signal.changed":
        return note(("trade_signals",), f"signal {literal(fields.get('signal'))}", details=[
            ("Signal", literal(fields.get("signal")), True),
            ("Previous", literal(fields.get("previous")), True),
            ("Boundary", when(fields.get("boundary")), False)])
    if kind in ("order.requested", "order.not_sent", "order.submitted"):
        severity = "warning" if kind == "order.not_sent" else "info"
        return note(("orders",), order_outcome(event), severity, details=[
            ("Operation", literal(fields.get("operation")), True),
            ("Direction", literal(fields.get("direction")), True),
            ("Reversal", literal(fields.get("reversal")), True)], critical=True)
    if kind == "order.confirmed":
        position = ("OPEN " + literal(fields.get("direction") or "")).strip() \
            if fields.get("operation") == "open" else "FLAT"
        return note(("orders", "positions"), order_outcome(event), "success", details=[
            ("Position now", position, True),
            ("Confirmed by", literal(fields.get("confirmed_by")), True)], critical=True)
    if kind == "trading.halted":
        uncertain = fields.get("outcome_uncertain") is True
        text = "trading HALTED" + (": order outcome UNCERTAIN" if uncertain else "")
        return note(("errors", "orders") if uncertain else ("errors",), text, "critical",
                    details=[("Reason", literal(fields.get("reason")), True),
                             ("Phase", literal(fields.get("phase")), True)],
                    description="No order is retried and open positions are not closed. "
                                "Reconcile on Capital.com before restarting.", critical=True)
    if kind == "cycle.skipped":
        return note(("system_logs",), f"cycle skipped ({literal(fields.get('reason'))})",
                    "warning", details=[("Boundary", when(fields.get("boundary")), True)],
                    key=(*throttle, fields.get("reason")))
    if kind == "cycle.failed":
        return note(("errors",), "cycle failed and was skipped", "warning",
                    details=[("Boundary", when(fields.get("boundary")), True)], key=throttle)
    if kind == "recovery.paused":
        return note(("errors",), "paused for network recovery", "warning", details=[
            ("Reason", literal(fields.get("reason")), True),
            ("Phase", literal(fields.get("phase")), True)], key=(*throttle, fields.get("reason")))
    if kind == "recovery.resumed":
        return note(("bot_status",), "resumed after network recovery", "success", details=[
            ("Pending orders", literal(fields.get("pending_orders")), True)], key=throttle)
    if kind == "market.status":
        return note(("market_status",), f"market {literal(fields.get('status'))}", details=[
            ("Source", literal(fields.get("source")), True)],
            key=(*throttle, fields.get("status")))
    if kind.startswith("control.") and kind in schema.EVENT_TYPES:
        outcome = kind.split(".")[1]
        action = literal(fields.get("action"))
        completed = outcome == "completed"
        description = {
            ("pause", True): "Trading is PAUSED by the user: no new signals or orders, including "
                             "strategy exits. Open positions are not closed.",
            ("resume", True): "Trading resumed; the next future boundary is used.",
        }.get((fields.get("action"), completed),
              "Accepted by the trading process; not performed yet." if outcome == "accepted"
              else "Not performed." if outcome == "rejected"
              else "This submission was refused and changed nothing. An earlier request is not "
                   "affected." if outcome == "refused" else None)
        if description and fields.get("reason") == PAUSE_NOT_RECORDED:
            description += " This could not be recorded: a restart would NOT stay paused."
        details = [("Requested by", literal(fields.get("source")), True),
                   ("Request", literal((fields.get("request") or "")[:8]), True)]
        if fields.get("reason"):
            details.insert(0, ("Reason", literal(fields["reason"]), True))
        return note(("bot_control",), f"{action} {outcome.upper()}",
                    "info" if outcome == "accepted" else "success"
                    if completed and fields.get("action") == "resume" else "warning",
                    details=details, description=description, critical=True)
    return note(("system_logs",), "unrecognized event type",
                key=(environment, instance_id, "unrecognized"))


@dataclass
class _Window:
    start: float
    sample: Notification
    count: int = 0


class Throttle:
    """First occurrence per key immediately; the rest of its window as one summary."""

    def __init__(self, window=DEFAULT_THROTTLE_WINDOW):
        self.window = window
        self._windows = {}

    def admit(self, notification, now) -> bool:
        key = notification.key
        if key is None:
            return True
        current = self._windows.get(key)
        if current is not None and now - current.start < self.window:
            current.count += 1
            current.sample = notification
            return False
        self._windows[key] = _Window(now, notification)
        return True

    def summaries(self, now) -> list:
        due = []
        for key, current in list(self._windows.items()):
            if now - current.start < self.window:
                continue
            del self._windows[key]
            if current.count:
                sample = current.sample
                body = dict(sample.embed)
                body["title"] = (body.get("title", "") + " (repeated)")[:render.TITLE_LIMIT]
                body["description"] = (f"Repeated {current.count} more time"
                                       f"{'s' if current.count != 1 else ''} within "
                                       f"{render.age(self.window)}; the latest is shown.")
                due.append(Notification(sample.categories, body, sample.severity, None,
                                        sample.critical))
        return due


@dataclass(eq=False)  # Identity, not value: two equal notifications are two entries.
class Pending:
    channel_id: int
    embed: dict
    severity: str
    critical: bool
    created: float  # Monotonic seconds.
    collapsed: int = 0  # For an outage summary: the notifications it stands for.
    summary: bool = False

    @property
    def priority(self) -> int:
        """Eviction order: routine first, then summaries, critical last."""
        return 2 if self.critical else 1 if self.summary else 0


class Outbox:
    """Notifications awaiting delivery, bounded with the ones being delivered.

    ``capacity`` counts queued and in-flight entries. ``reserve`` moves the next message
    of a ready channel out of the queue while it is sent, so that concurrent ``put``
    calls (the poll loop) never evict it; ``complete`` forgets it after Discord accepted
    or refused it, and ``release`` returns it to the front of the queue for a retry.
    A full outbox evicts the oldest queued entry of the lowest priority, or drops the
    new entry when everything queued outranks it. Dropped entries are counted per
    channel and reported by ``collapse``.
    """

    def __init__(self, capacity=DEFAULT_OUTBOX_CAPACITY):
        if type(capacity) is not int or capacity < 1:
            raise ValueError("outbox_capacity_must_be_positive")
        self.capacity = capacity
        self.queue = deque()
        self.in_flight = []
        self.dropped = Counter()  # channel -> notifications dropped since the last collapse.
        self.dropped_total = 0

    def __len__(self):
        return len(self.queue) + len(self.in_flight)

    def _drop(self, entry):
        self.dropped[entry.channel_id] += entry.collapsed or 1
        self.dropped_total += entry.collapsed or 1

    def put(self, item: Pending, *, front=False):
        if len(self) >= self.capacity:
            victim = min(self.queue, key=lambda entry: entry.priority, default=None)
            if victim is None or victim.priority > item.priority:
                self._drop(item)
                return
            self.queue.remove(victim)
            self._drop(victim)
        if front:
            self.queue.appendleft(item)
        else:
            self.queue.append(item)

    def reserve(self, ready) -> list:
        """The next message (up to ten embeds) of the first channel ``ready`` accepts."""
        channel = next((entry.channel_id for entry in self.queue if ready(entry.channel_id)),
                       None)
        if channel is None:
            return []
        queued = [entry for entry in self.queue if entry.channel_id == channel]
        items = queued[:len(render.messages([entry.embed for entry in queued])[0])]
        for entry in items:
            self.queue.remove(entry)
        self.in_flight.extend(items)
        return items

    def complete(self, items):
        self.in_flight = [entry for entry in self.in_flight
                          if not any(entry is item for item in items)]

    def release(self, items):
        self.complete(items)
        for entry in reversed(items):
            self.queue.appendleft(entry)

    def collapse(self, now, stale_after, summary_embed):
        """Replace late routine entries and dropped counts with one summary per channel.

        ``summary_embed(count)`` builds the summary. An existing queued summary of the
        channel is updated instead of adding another; summaries count against capacity.
        """
        late = [entry for entry in self.queue if entry.priority == 0
                and now - entry.created > stale_after]
        counts = Counter(self.dropped)
        self.dropped.clear()
        for entry in late:
            self.queue.remove(entry)
            counts[entry.channel_id] += entry.collapsed or 1
        for channel, count in counts.items():
            summary = next((entry for entry in self.queue
                            if entry.summary and entry.channel_id == channel), None)
            if summary is not None:
                summary.collapsed += count
                summary.embed = summary_embed(summary.collapsed)
            else:
                self.put(Pending(channel, summary_embed(count), "warning", False, now, count,
                                 summary=True), front=True)


class EventFeed:
    """Polls the store for new events and status changes of the monitored instances.

    Read failures: a cursor only advances after a successful read, so nothing is lost
    or repeated across transient failures. ``READ_FAILURE_THRESHOLD`` consecutive
    failed polls of an instance (or of the store listing) post one "monitoring
    unavailable" warning, and the next successful poll posts "monitoring restored".
    Each instance is polled on its own: a failure of one, also an unexpected one, never
    stops the others or discards their notifications.

    Malformed records (``store_record_invalid``): the sound events before one are
    delivered, then the cursor stays in front of it and the instance is reported as
    unavailable. It is never skipped; reading resumes when the record is gone.

    Start: an instance recorded when the service starts is read from after its newest
    event. If the first store listing or the first read of the instance fails, the
    later initialization delivers the events recorded since the service started (one
    page at most) and posts a gap notice when more may exist, instead of silently
    skipping or replaying unlimited history.
    """

    def __init__(self, interface, *, environments=schema.ENVIRONMENTS, page=DEFAULT_PAGE,
                 clock=schema.utc_now, control=False):
        self.interface = interface
        self.environments = tuple(environments)
        self.control = control  # Only named in the online notice.
        self.page = page
        self._clock = clock
        self.cursors = {}  # (environment, instance_id) -> last event id handled.
        self._alerts = {}  # (environment, instance_id) -> alert reasons last seen.
        self.started = False  # A store listing succeeded and the online notice was posted.
        self.started_at = None  # The first poll, successful or not.
        self._delayed = False  # This poll is not the first one.
        self._at_start = set()  # Instances recorded when the service started.
        self._failures = {}  # target or STORE -> consecutive failed polls.
        self._unreadable = {}  # target or STORE -> reported error code.
        self.read_errors = 0

    def _handle(self, command, **fields):
        response = self.interface.handle(ControlRequest(command=command, **fields))
        if not response.ok:
            self.read_errors += 1
            return None, response.error
        return response.data, None

    def _read_events(self, target, limit, **fields):
        """(events, limit used, error). A page with a malformed event is read again in
        smaller pages, down to one event, to reach the sound ones next to it."""
        while True:
            page, error = self._handle(Command.GET_EVENTS, environment=target[0],
                                       instance_id=target[1], limit=limit, **fields)
            if error != "store_record_invalid" or limit == 1:
                return (page["events"] if page else []), limit, error
            limit //= 2

    def poll(self) -> list:
        # Only the very first poll may start after the newest event: whatever made it
        # fail, events may have been recorded since.
        self._delayed = self.started_at is not None
        if self.started_at is None:
            self.started_at = self._clock()
        listing, error = self._handle(Command.LIST_INSTANCES)
        if error is not None:
            return self._read_failed(STORE, error)
        notes = self._read_ok(STORE)
        targets = [(entry["environment"], entry["instance_id"]) for entry in listing["instances"]
                   if entry["environment"] in self.environments]
        if not self.started:
            self._at_start = set(targets)
        overview = []
        for target in targets:
            notes.extend(self._poll_isolated(target, overview))
        for target in set(self.cursors) | set(self._failures) - {STORE}:
            if target not in targets:  # Removed from the store.
                self.cursors.pop(target, None)
                self._alerts.pop(target, None)
                self._failures.pop(target, None)
                self._unreadable.pop(target, None)
        if not self.started:
            self.started = True
            notes.insert(0, self._online(overview))
        return notes

    def _poll_isolated(self, target, overview):
        """``_poll_instance``, with an unexpected error counted as a failed read of this
        instance only. Its cursor and alerts are restored: nothing it read is lost."""
        saved = [(state, target in state, state.get(target))
                 for state in (self.cursors, self._alerts)]
        shown = len(overview)
        try:
            return self._poll_instance(target, overview)
        except Exception as error:
            if target not in self._failures:  # Once per outage; the type only.
                _LOGGER.warning("Discord monitor could not process an instance error=%s; "
                                "retrying", type(error).__name__)
            for state, present, value in saved:
                if present:
                    state[target] = value
                else:
                    state.pop(target, None)
            del overview[shown:]
            if not self.started:
                overview.append((target, None, None))
            return self._read_failed(target, "record_processing_failed")

    def _poll_instance(self, target, overview):
        environment, instance_id = target
        status, error = self._handle(Command.GET_STATUS, environment=environment,
                                     instance_id=instance_id)
        if error is not None:
            if not self.started:
                overview.append((target, None, None))
            return self._read_failed(target, error)
        instance = (status.get("status") or {}).get("instance") or {}
        label = schema.text(f"{instance.get('label') or '-'} | {instance.get('symbol') or '-'}")
        notes = []
        if target not in self.cursors and target in self._at_start:
            initial, error = self._initialize(target, label)
            if error is not None:
                if not self.started:
                    overview.append((target, None, None))
                return self._read_failed(target, error)
            if not self.started:
                # Conditions already present at start are shown in the online notice.
                self._alerts[target] = self._alert_reasons(status["assessment"])
                overview.append((target, status["assessment"], label))
            notes.extend(initial)
        else:
            self.cursors.setdefault(target, 0)  # New since the service started: all of it.
            events, _, error = self._read_events(target, self.page,
                                                 after_id=self.cursors[target])
            if error is None and not events and self.cursors[target]:
                newest, _, error = self._read_events(target, 1)
                if error is None and (not newest or newest[-1]["id"] < self.cursors[target]):
                    self.cursors[target] = 0  # The store was recreated; read it from its start.
            if error is not None:
                return [*self._status_changes(target, status["assessment"], label),
                        *self._read_failed(target, error)]
            notes.extend(classify(environment, instance_id, event, label=label)
                         for event in events)
            if events:
                self.cursors[target] = events[-1]["id"]
        notes.extend(self._status_changes(target, status["assessment"], label))
        notes.extend(self._read_ok(target))
        return [note for note in notes if note is not None]

    def _initialize(self, target, label):
        """Set the cursor of an instance recorded at start; (notifications, error)."""
        environment, instance_id = target
        events, limit, error = self._read_events(target, self.page if self._delayed else 1)
        if error is not None:
            return [], error
        self.cursors[target] = events[-1]["id"] if events else 0
        if not self._delayed:
            return [], None
        since = [event for event in events
                 if (schema.parse_time(event["at"]) or self.started_at) >= self.started_at]
        notes = [classify(environment, instance_id, event, label=label) for event in since]
        if since and len(events) == limit and since[0] is events[0]:
            notes.insert(0, Notification(("errors",), _embed(
                environment, instance_id, "events may be missing", severity="warning",
                description="The first reads failed. Only the last "
                            f"{len(events)} events are shown; earlier events since the monitor "
                            "started may be missing. Use /logs.", at=self._clock(),
                footer=label), "warning"))
        return notes, None

    def _read_failed(self, target, error) -> list:
        self._failures[target] = self._failures.get(target, 0) + 1
        if self._failures[target] < READ_FAILURE_THRESHOLD or target in self._unreadable:
            return []
        self._unreadable[target] = schema.code(error)
        description = (f"`{schema.code(error)}`: reads failed {READ_FAILURE_THRESHOLD} times "
                       "in a row. Notifications for it are paused and nothing about it is "
                       "current; reading resumes where it stopped.")
        if target == STORE:
            body = render.embed("Management store unavailable", description.replace(
                "for it", "for all instances").replace("about it", "about the trading bots"),
                severity="warning", timestamp=self._clock())
        else:
            body = _embed(*target, "monitoring unavailable", severity="warning",
                          description=description, at=self._clock())
        return [Notification(("errors",), body, "warning")]

    def _read_ok(self, target) -> list:
        self._failures.pop(target, None)
        if self._unreadable.pop(target, None) is None:
            return []
        text = "Reading resumed after the last delivered event."
        if target == STORE:
            body = render.embed("Management store readable again", text, severity="success",
                                timestamp=self._clock())
        else:
            body = _embed(*target, "monitoring restored", severity="success", description=text,
                          at=self._clock())
        return [Notification(("bot_status",), body, "success")]

    @staticmethod
    def _alert_reasons(assessment) -> frozenset:
        return frozenset(reason for reason in assessment.get("reasons", ())
                         if reason in STATUS_ALERTS)

    def _status_changes(self, target, assessment, label):
        environment, instance_id = target
        now = self._clock()
        reasons = self._alert_reasons(assessment)
        previous = self._alerts.get(target, frozenset())
        self._alerts[target] = reasons
        notes = []
        for reason in sorted(reasons - previous):
            notes.append(Notification(("errors",), _embed(
                environment, instance_id, STATUS_ALERTS[reason], severity="error",
                fields=[("Availability", render.availability(assessment), False)],
                at=now, footer=label), "error", (environment, instance_id, "status", reason)))
        cleared = previous - reasons
        if cleared and assessment.get("availability") in ("current", "stopped"):
            notes.append(Notification(("bot_status",), _embed(
                environment, instance_id, "condition cleared", severity="success",
                description="Cleared: " + ", ".join(sorted(cleared)), at=now, footer=label),
                "success"))
        return notes

    def _online(self, overview):
        lines = [f"{render.environment_tag(env)} {literal(iid)} · " + (
                 f"{literal(label)} · {literal(assessment['availability'])}, "
                 f"{literal(assessment['health'])}" if assessment is not None
                 else "status unreadable now: UNKNOWN")
                 for (env, iid), assessment, label in overview]
        body = render.embed(
            "Discord monitor online " + ("(DEMO process control enabled)" if self.control
                                         else "(read-only)"),
            (f"Monitoring {len(overview)} recorded instance{'s' if len(overview) != 1 else ''} "
             f"({', '.join(self.environments)}). Earlier events are not replayed; use /logs.\n"
             + "\n".join(lines)), severity="info", timestamp=self._clock())
        return Notification(("bot_control",), body, "info")
