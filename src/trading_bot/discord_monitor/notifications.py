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

from collections import deque
from dataclasses import dataclass, field

from trading_bot.discord_monitor import render
from trading_bot.discord_monitor.commands import order_outcome
from trading_bot.discord_monitor.render import literal, when
from trading_bot.management import schema
from trading_bot.management.interface import Command, ControlRequest

DEFAULT_THROTTLE_WINDOW = 300.0  # Seconds a repeated warning is aggregated.
DEFAULT_PAGE = 100  # Events read per instance and poll.
DEFAULT_OUTBOX_CAPACITY = 500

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
    return note(("system_logs",), f"event {literal(kind)}", key=throttle)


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


@dataclass
class Pending:
    channel_id: int
    embed: dict
    severity: str
    critical: bool
    created: float  # Monotonic seconds.
    collapsed: int = 0  # For an outage summary: the notifications it stands for.


@dataclass
class Outbox:
    """Bounded notifications awaiting delivery; the oldest non-critical is dropped first."""

    capacity: int = DEFAULT_OUTBOX_CAPACITY
    items: deque = field(default_factory=deque)
    dropped: int = 0

    def put(self, item: Pending) -> Pending | None:
        """Queue ``item``; return the entry dropped to make room, if any."""
        victim = None
        if len(self.items) >= self.capacity:
            victim = next((entry for entry in self.items if not entry.critical), self.items[0])
            self.items.remove(victim)
            self.dropped += 1
        self.items.append(item)
        return victim

    def __len__(self):
        return len(self.items)


class EventFeed:
    """Polls the store for new events and status changes of the monitored instances."""

    def __init__(self, interface, *, environments=schema.ENVIRONMENTS, page=DEFAULT_PAGE,
                 clock=schema.utc_now):
        self.interface = interface
        self.environments = tuple(environments)
        self.page = page
        self._clock = clock
        self.cursors = {}  # (environment, instance_id) -> last event id handled.
        self._alerts = {}  # (environment, instance_id) -> alert reasons last seen.
        self._labels = {}
        self.started = False
        self._at_start = set()  # Instances recorded when the service started.
        self.read_errors = 0

    def _handle(self, command, **fields):
        response = self.interface.handle(ControlRequest(command=command, **fields))
        if not response.ok:
            self.read_errors += 1
            return None, response.error
        return response.data, None

    def poll(self) -> list:
        listing, error = self._handle(Command.LIST_INSTANCES)
        if error is not None:
            return [Notification(("errors",), render.embed(
                "Management store unavailable", f"`{schema.code(error)}`: status and events "
                "cannot be read now; nothing is assumed about the trading bots.",
                severity="warning", timestamp=self._clock()), "warning", ("store", error))]
        targets = [(entry["environment"], entry["instance_id"]) for entry in listing["instances"]
                   if entry["environment"] in self.environments]
        if not self.started:
            self._at_start = set(targets)
        notes, overview = [], []
        for target in targets:
            notes.extend(self._poll_instance(target, overview))
        for target in set(self.cursors) - set(targets):  # Removed from the store.
            self.cursors.pop(target, None)
            self._alerts.pop(target, None)
        if not self.started:
            self.started = True
            notes.insert(0, self._online(overview))
        return notes

    def _poll_instance(self, target, overview):
        environment, instance_id = target
        status, error = self._handle(Command.GET_STATUS, environment=environment,
                                     instance_id=instance_id)
        if error is not None:
            return []  # Transient (for example a writer creating its store); next poll.
        instance = (status.get("status") or {}).get("instance") or {}
        label = schema.text(f"{instance.get('label') or '-'} | {instance.get('symbol') or '-'}")
        notes = []
        if target not in self.cursors:
            if target not in self._at_start:
                self.cursors[target] = 0  # New since the service started: all of it is new.
            else:  # Recorded before the service started: start after its newest event.
                latest, error = self._handle(Command.GET_EVENTS, environment=environment,
                                             instance_id=instance_id, limit=1)
                if error is not None:
                    return []
                self.cursors[target] = latest["events"][-1]["id"] if latest["events"] else 0
                self._alerts[target] = self._alert_reasons(status["assessment"])
                if not self.started:
                    overview.append((target, status["assessment"], label))
                return []
        page, error = self._handle(Command.GET_EVENTS, environment=environment,
                                   instance_id=instance_id, limit=self.page,
                                   after_id=self.cursors[target])
        if error is None:
            events = page["events"]
            for event in events:
                notification = classify(environment, instance_id, event, label=label)
                if notification is not None:
                    notes.append(notification)
            if events:
                self.cursors[target] = events[-1]["id"]
            elif self.cursors[target]:
                newest, error = self._handle(Command.GET_EVENTS, environment=environment,
                                             instance_id=instance_id, limit=1)
                if error is None and (not newest["events"]
                                      or newest["events"][-1]["id"] < self.cursors[target]):
                    self.cursors[target] = 0  # The store was recreated; read it from its start.
        notes.extend(self._status_changes(target, status["assessment"], label))
        return notes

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
        lines = [f"{render.environment_tag(env)} {literal(iid)} · {literal(label)} · "
                 f"{literal(assessment['availability'])}, {literal(assessment['health'])}"
                 for (env, iid), assessment, label in overview]
        body = render.embed(
            "Discord monitor online (read-only)",
            (f"Monitoring {len(overview)} recorded instance{'s' if len(overview) != 1 else ''} "
             f"({', '.join(self.environments)}). Earlier events are not replayed; use /logs.\n"
             + "\n".join(lines)), severity="info", timestamp=self._clock())
        return Notification(("bot_control",), body, "info")
