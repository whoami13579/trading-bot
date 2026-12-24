"""Engine-facing observer: execution transitions in, sanitized status and events out.

``SinglePositionExecution`` reports its transitions to a ``Monitor``. The base class
does nothing (management disabled, the default). ``ExecutionMonitor`` keeps the
status view in memory, builds snapshots from ``SinglePositionExecution.status()``
and hands them to a ``ManagementPublisher``. Every method is isolated: an error in
monitoring is counted and ignored, so it can never change a trading decision, an
order, a confirmation, recovery or shutdown. Signals (``KeyboardInterrupt``) and
``SystemExit`` are never caught.
"""

import functools
import logging
import secrets

from trading_bot.management import schema
from trading_bot.management.control import CONTROL_ENVIRONMENT, ProcessControl
from trading_bot.management.control_socket import ControlServer, left_paused
from trading_bot.management.publisher import DEFAULT_HEARTBEAT_INTERVAL, ManagementPublisher
from trading_bot.management.store import ManagementStore, default_runtime_dir
from trading_bot.utils.scheduler import next_boundary

_LOGGER = logging.getLogger(__name__)


def _isolated(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except Exception:
            self.errors += 1
            if self.errors == 1:
                _LOGGER.debug("Management monitoring error ignored; trading is unaffected")
            return None
    return wrapper


class Monitor:
    """No-op observer: management publishing is disabled."""

    enabled = False
    errors = 0
    control = None  # ``ProcessControl`` of a DEMO run with --remote-control.

    def bind(self, state):
        pass

    def starting(self, *, read_only):
        pass

    def running(self):
        pass

    def waiting(self, schedule):
        pass

    def boundary(self, moment):
        pass

    def skipped(self, reason, boundary=None):
        pass

    def cycle_failed(self, boundary=None):
        pass

    def signal(self, display, boundary):
        pass

    def verified(self, side, unowned):
        pass

    def requested(self, operation, direction=None, *, reversal=False):
        pass

    def not_sent(self, operation, direction=None, *, reason):
        pass

    def submitted(self, operation, direction=None, *, reversal=False, awaiting=None):
        pass

    def confirmed(self, operation, direction=None, *, confirmed_by):
        pass

    def halted(self, reason, *, outcome_uncertain=False):
        pass

    def recovery(self, stage, *, reason=None, phase=None, pending_orders=None):
        pass

    def market(self, status):
        pass

    def control_changed(self):
        pass

    def stopped(self, reason, *, outcome_uncertain=False):
        pass


class ExecutionMonitor(Monitor):
    enabled = True

    def __init__(self, publisher: ManagementPublisher, identity: dict, *,
                 heartbeat_interval=DEFAULT_HEARTBEAT_INTERVAL, clock=schema.utc_now,
                 control=None):
        self.publisher = publisher
        self.control = control
        self.identity = identity
        self.heartbeat_interval = heartbeat_interval
        self._clock = clock
        self._state = lambda: {}
        self.errors = 0
        self.lifecycle = schema.STARTING
        self._resume_lifecycle = schema.STARTING
        self.halt_reason = None
        self.stop_reason = None
        self.uncertain = False
        self.position = {"state": "unverified", "side": None, "verified_at": None,
                         "unowned_positions": None}
        self.last_signal = None
        self.last_boundary = None
        self.next_boundary_at = None

    # --- snapshot -----------------------------------------------------------------

    def bind(self, state):
        """``state``: ``SinglePositionExecution.status``; in-memory, no broker request."""
        self._state = state

    def snapshot(self) -> dict:
        state = self._state() or {}
        pending_entries = state.get("pending_entries")
        pending_exits = state.get("pending_exits")
        owned = state.get("owned_positions")
        owned = owned if type(owned) is int else None
        phase = schema.field(schema.PHASE, state.get("phase"))
        position = {**self.position, "owned_positions": owned}
        if schema.position_conflict(position["state"], owned, phase):
            # Ownership changed without a confirmation report (interrupted or failed):
            # the last reported position is no longer known to hold.
            position.update(state="unknown", side=None, verified_at=None)
        return {
            **({} if self.control is None else {"control": self.control.snapshot()}),
            "schema_version": schema.SCHEMA_VERSION,
            "instance": self.identity,
            "lifecycle": self.lifecycle,
            "phase": phase,
            "halt_reason": self.halt_reason,
            "stop_reason": self.stop_reason,
            "position": position,
            "orders": {
                "pending_entries": pending_entries if type(pending_entries) is int else None,
                "pending_exits": pending_exits if type(pending_exits) is int else None,
                "outcome_uncertain": self.uncertain or state.get("outcome_uncertain") is True,
                "reversal": schema.text(state.get("reversal")),
            },
            "last_signal": self.last_signal,
            "last_boundary": schema.iso(self.last_boundary),
            "next_boundary": schema.iso(self.next_boundary_at),
            "updated_at": schema.iso(self._clock()),
            "heartbeat_interval_seconds": self.heartbeat_interval,
        }

    def _publish(self, event_type=None, **fields):
        if event_type is not None:
            self.publisher.event(event_type, fields)
        self.publisher.status(self.snapshot())

    # --- transitions --------------------------------------------------------------

    @_isolated
    def starting(self, *, read_only):
        self.publisher.start()
        self.lifecycle = self._resume_lifecycle = schema.STARTING
        self._publish("lifecycle.starting", read_only=read_only)

    @_isolated
    def running(self):
        self.lifecycle = self._resume_lifecycle = schema.RUNNING
        self._publish("lifecycle.running")

    @_isolated
    def waiting(self, schedule):
        """Waiting for the next scheduled boundary (as ``wait_until_targets`` computes it)."""
        self.next_boundary_at = next_boundary(schedule)
        self._publish()

    @_isolated
    def boundary(self, moment):
        self.last_boundary = moment
        self._publish()

    @_isolated
    def skipped(self, reason, boundary=None):
        self._publish("cycle.skipped", reason=reason, boundary=boundary)

    @_isolated
    def cycle_failed(self, boundary=None):
        self._publish("cycle.failed", boundary=boundary)

    @_isolated
    def signal(self, display, boundary):
        shown = schema.text(display)
        previous = self.last_signal["signal"] if self.last_signal else None
        self.last_signal = {"signal": shown, "boundary": schema.iso(boundary),
                            "at": schema.iso(self._clock())}
        if shown != previous:
            self._publish("signal.changed", signal=shown, previous=previous, boundary=boundary)
        else:
            self._publish()

    @_isolated
    def verified(self, side, unowned):
        """The owned position as just read from the broker's position list."""
        self.position = {"state": "open" if side else "flat", "side": side,
                         "verified_at": schema.iso(self._clock()),
                         "unowned_positions": unowned if type(unowned) is int else None}
        self._publish()

    @_isolated
    def requested(self, operation, direction=None, *, reversal=False):
        """The order request is about to be sent; its outcome is not known yet."""
        self._publish("order.requested", operation=operation, direction=direction,
                      reversal=reversal)

    @_isolated
    def not_sent(self, operation, direction=None, *, reason):
        """A requested order was withdrawn before it was sent (LIVE gate)."""
        self._publish("order.not_sent", operation=operation, direction=direction, reason=reason)

    @_isolated
    def submitted(self, operation, direction=None, *, reversal=False, awaiting=None):
        """Acknowledged by the broker (HTTP 200); not yet a confirmed position change."""
        self._publish("order.submitted", operation=operation, direction=direction,
                      reversal=reversal, awaiting=awaiting)

    @_isolated
    def confirmed(self, operation, direction=None, *, confirmed_by):
        """Confirmed and reflected in the broker's position list."""
        if operation == "open":
            self.position = {**self.position, "state": "open", "side": direction,
                             "verified_at": schema.iso(self._clock())}
        else:
            self.position = {**self.position, "state": "flat", "side": None,
                             "verified_at": schema.iso(self._clock())}
        self._publish("order.confirmed", operation=operation, direction=direction,
                      confirmed_by=confirmed_by)

    @_isolated
    def halted(self, reason, *, outcome_uncertain=False):
        self.lifecycle = schema.HALTED
        self.halt_reason = schema.code(reason)
        state = self._state() or {}
        self.uncertain = self.uncertain or outcome_uncertain is True
        self._publish("trading.halted", reason=reason, phase=state.get("phase"),
                      outcome_uncertain=self.uncertain or state.get("outcome_uncertain") is True)

    @_isolated
    def recovery(self, stage, *, reason=None, phase=None, pending_orders=None):
        """``NetworkSupervisor`` observer: ``paused`` or ``resumed``."""
        if stage == "paused":
            if self.lifecycle != schema.PAUSED:
                self._resume_lifecycle = self.lifecycle
            self.lifecycle = schema.PAUSED
            self._publish("recovery.paused", reason=reason, phase=phase)
        elif stage == "resumed":
            self.lifecycle = self._resume_lifecycle
            self._publish("recovery.resumed", phase=phase, pending_orders=pending_orders)

    @_isolated
    def market(self, status):
        """Market status from the configured trading-week schedule (``days=5``) only;
        never inferred from missing candles."""
        if status == "closed":
            self.lifecycle = schema.WAITING_MARKET_OPEN
        elif self.lifecycle == schema.WAITING_MARKET_OPEN:
            self.lifecycle = schema.RUNNING
        self._publish("market.status", status=status, source="trading_schedule")

    @_isolated
    def control_changed(self):
        """The user paused or resumed trading; ``ProcessControl`` recorded the event."""
        self._publish()

    @_isolated
    def stopped(self, reason, *, outcome_uncertain=False):
        try:
            self.uncertain = self.uncertain or outcome_uncertain is True
            self.lifecycle = schema.HALTED if self.halt_reason else schema.STOPPED
            self.stop_reason = schema.code(reason)
            state = self._state() or {}
            pending = (state.get("pending_entries") or 0) + (state.get("pending_exits") or 0)
            self._publish("lifecycle.stopped", reason=reason, lifecycle=self.lifecycle,
                          owned_positions=state.get("owned_positions"), pending_orders=pending,
                          outcome_uncertain=self.uncertain or state.get("outcome_uncertain") is True)
        finally:
            self.publisher.close()


def management_enabled(args) -> bool:
    """On unless ``--no-management``: None means that neither switch was given.

    Arguments without the option (not from ``add_management_arguments``) publish nothing.
    """
    management = getattr(args, "management", False)
    return management is None or management is True


def remote_control_enabled(args) -> bool:
    """Opt-in process control (``--remote-control``); DEMO trading runs only."""
    return getattr(args, "remote_control", False) is True


def control_unavailable_text(reason) -> str:
    return (f"remote_control_unavailable: {schema.code(reason)}: --remote-control was requested "
            "but this run could not be controlled. Nothing was started.")


def monitor_for(strategy, args, *, live, schedule_interval) -> Monitor:
    """The configured observer for one execution; ``Monitor()`` when disabled.

    A failure to build it disables publishing (with a warning) instead of trading, except
    with ``--remote-control``: a run that must be controllable does not start without it.
    """
    if not management_enabled(args):
        return Monitor()
    try:
        return _execution_monitor(strategy, args, live=live, schedule_interval=schedule_interval)
    except Exception:
        if remote_control_enabled(args):
            raise SystemExit(control_unavailable_text("monitor_setup_failed")) from None
        _LOGGER.warning("Management publishing disabled reason=monitor_setup_failed: trading "
                        "continues; status and events are not recorded")
        return Monitor()


def _execution_monitor(strategy, args, *, live, schedule_interval):
    environment = "live" if live else "demo"
    read_only = getattr(args, "read_only", False) is True
    instance_id = (getattr(args, "instance_id", None)
                   or schema.instance_id_for(strategy.key, strategy.symbol, read_only=read_only))
    runtime_dir = getattr(args, "management_dir", None) or default_runtime_dir()
    run_id = secrets.token_hex(8)
    identity = {
        "id": instance_id,
        "environment": environment,
        "run_id": run_id,
        "strategy": schema.code(strategy.key.replace("-", "_")),
        "label": schema.text(strategy.label or strategy.key),
        "symbol": schema.text(strategy.symbol, limit=32),
        "candle_timeframes": [schema.code(timeframe.lower()).upper()
                              for timeframe in strategy.candle_timeframes],
        "schedule_interval_seconds": schedule_interval,
        "max_signal_delay_seconds": getattr(args, "max_signal_delay", None),
        "read_only": read_only,
        "started_at": schema.iso(schema.utc_now()),
    }
    control = None
    if remote_control_enabled(args):
        if environment != CONTROL_ENVIRONMENT or read_only:
            # Also refused by check_execution_arguments; LIVE never gets a control server.
            raise ValueError("remote_control_requires_a_demo_trading_run")
        control = ProcessControl(environment=environment, instance_id=instance_id, run_id=run_id,
                                 paused=left_paused(runtime_dir, environment, instance_id),
                                 record=lambda *event: publisher.event(*event))
    publisher = ManagementPublisher(
        lambda: ManagementStore(runtime_dir, environment, instance_id), run_id=run_id,
        control_server=None if control is None else ControlServer(runtime_dir, control))
    return ExecutionMonitor(publisher, identity, control=control)
