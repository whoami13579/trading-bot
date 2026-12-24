"""The seven read-only slash commands, answered from the local management store.

Each command reads through ``ManagementInterface`` (no credentials, no broker request,
no connection to the trading process) and replies with embeds that show when the data
was recorded and whether it can be trusted now (``schema.assess``): ``current``,
``stale``, ``stopped`` or ``unknown``. A stale or unknown status is never shown as the
present state: the position becomes ``unknown`` and the last recorded values are
labelled as such.

Without an ``instance`` option a command covers every recorded instance of the
monitored environments (at most ``MAX_INSTANCES``); ``/logs`` needs exactly one.
"""

from dataclasses import dataclass, field

from trading_bot.discord_monitor import render
from trading_bot.discord_monitor.render import literal, when
from trading_bot.management import schema
from trading_bot.management.interface import Command, ControlRequest, ContractError

COMMANDS = {
    "status": "Health, lifecycle and heartbeat of the monitored trading bots",
    "strategy": "Strategy, instrument and schedule of the monitored trading bots",
    "signal": "Last calculated signal and next scheduled boundary",
    "positions": "Last broker-verified strategy-owned position",
    "market": "Market open/closed status from the trading schedule",
    "orders": "Pending, uncertain and recent orders",
    "logs": "Recent events of one trading bot",
}
MAX_INSTANCES = 10
LOG_DEFAULT = 10
LOG_MAX = 25
EVENT_WINDOW = 200  # Recent events searched by /market and /orders.
RECENT_ORDERS = 5
ORDER_EVENTS = ("order.requested", "order.not_sent", "order.submitted", "order.confirmed")

POSITION_TEXT = {
    "open": "OPEN",
    "flat": "FLAT",
    "unverified": "UNVERIFIED: not yet checked with the broker in this run",
    "changing": "CHANGING: an order is awaiting broker confirmation",
    "uncertain": "UNCERTAIN: an order outcome is uncertain; reconcile on Capital.com",
    "unknown": "UNKNOWN",
}
READ_ONLY_NOTE = "Read-only monitor · data from the local management store, not the broker"


@dataclass(frozen=True)
class Reply:
    embeds: list = field(default_factory=list)


def _error(title, code, *, hint=None) -> dict:
    description = f"`{schema.code(code)}`" + (f"\n{hint}" if hint else "")
    return render.embed(title, description, severity="unknown", footer=READ_ONLY_NOTE)


class Commands:
    def __init__(self, interface, *, environments=schema.ENVIRONMENTS, clock=schema.utc_now):
        self.interface = interface
        self.environments = tuple(environments)
        self._clock = clock

    # --- entry point ------------------------------------------------------------

    def run(self, name, *, instance=None, environment=None, limit=None) -> Reply:
        if name not in COMMANDS:
            return Reply([_error("Unknown command", "unknown_command")])
        if environment is not None and environment not in self.environments:
            return Reply([_error("Environment not monitored", "environment_not_monitored",
                                 hint=f"Monitored: {', '.join(self.environments)}")])
        if instance is not None and not schema.valid_instance_id(instance):
            return Reply([_error("Invalid instance ID", "invalid_request",
                                 hint="Use /status to list the recorded instances.")])
        if name == "logs":
            limit = max(1, min(LOG_MAX, limit)) if type(limit) is int else LOG_DEFAULT
        targets, problem = self._targets(instance, environment)
        if problem is not None:
            return Reply([problem])
        if name == "logs" and len(targets) > 1:
            names = "\n".join(f"{render.environment_tag(env)} {literal(iid)}" for env, iid in targets)
            return Reply([render.embed(
                "Choose one instance", "Several instances are recorded; pass `instance` "
                f"(and `environment` if needed):\n{names}", severity="info",
                footer=READ_ONLY_NOTE)])
        embeds = [getattr(self, f"_{name}")(env, iid, limit=limit)
                  for env, iid in targets[:MAX_INSTANCES]]
        if len(targets) > MAX_INSTANCES:
            embeds[-1]["footer"] = {"text": f"{len(targets) - MAX_INSTANCES} more instances "
                                            "not shown; pass instance"}
        return Reply(embeds)

    # --- store access -----------------------------------------------------------

    def _handle(self, command, **fields):
        try:
            request = ControlRequest(command=command, **fields)
        except ContractError as error:
            return None, error.code
        response = self.interface.handle(request)
        return (response.data, None) if response.ok else (None, response.error)

    def _targets(self, instance, environment):
        data, error = self._handle(Command.LIST_INSTANCES)
        if error is not None:
            return [], _error("Management store unavailable", error,
                              hint="Status cannot be read now; nothing is assumed about the bots.")
        targets = [(entry["environment"], entry["instance_id"]) for entry in data["instances"]
                   if entry["environment"] in self.environments
                   and environment in (None, entry["environment"])
                   and instance in (None, entry["instance_id"])]
        if not targets:
            return [], render.embed(
                "No matching instance recorded", "Status is UNKNOWN: no trading bot of the "
                f"monitored environments ({', '.join(self.environments)}) has recorded status "
                "in this management store. Strategies publish by default, except with "
                "`--no-management`.",
                severity="unknown", footer=READ_ONLY_NOTE, timestamp=self._clock())
        return targets, None

    def _status_of(self, environment, instance_id):
        return self._handle(Command.GET_STATUS, environment=environment, instance_id=instance_id)

    def _events_of(self, environment, instance_id, limit):
        data, error = self._handle(Command.GET_EVENTS, environment=environment,
                                   instance_id=instance_id, limit=limit)
        return (data["events"] if data else None), error

    def _unavailable(self, environment, instance_id, error):
        return render.embed(
            render.title(environment, instance_id, "status unavailable"),
            f"The management store could not be read (`{schema.code(error)}`). Status is "
            "UNKNOWN; try again shortly.", severity="unknown", footer=READ_ONLY_NOTE,
            timestamp=self._clock())

    def _frame(self, environment, instance_id, label, data, fields, *, severity=None,
               description=None):
        """Common embed: environment, availability and timestamps around ``fields``."""
        status, assessment = data.get("status") or {}, data.get("assessment") or {}
        state = assessment.get("availability")
        if description is None and state in ("stale", "unknown"):
            description = ("Values below are the LAST RECORDED state and may be out of date."
                           if state == "stale" else "No status has been recorded yet.")
        heading = [("Environment", render.environment_text(environment), True),
                   ("Availability", render.availability(assessment), True)]
        times = [("Updated", when(status.get("updated_at")), True),
                 ("Heartbeat", when(status.get("heartbeat_at")), True)]
        return render.embed(render.title(environment, instance_id, label), description,
                            severity=severity or render.health_severity(assessment),
                            fields=[*heading, *fields, *times], footer=READ_ONLY_NOTE,
                            timestamp=self._clock())

    # --- commands ---------------------------------------------------------------

    def _status(self, environment, instance_id, **_):
        data, error = self._status_of(environment, instance_id)
        if error:
            return self._unavailable(environment, instance_id, error)
        status, assessment = data.get("status") or {}, data["assessment"]
        instance = status.get("instance") or {}
        reasons = ", ".join(assessment["reasons"]) or "none"
        lifecycle = literal(status.get("lifecycle") or "unknown")
        for key in ("halt_reason", "stop_reason"):
            if status.get(key):
                lifecycle += f" ({key.split('_')[0]}: {literal(status[key])})"
        control = status.get("control")
        user_control = [] if control is None else [(
            "User control", (f"PAUSED BY USER since {when(control['paused_since'])}"
                             if control["paused_since"] else "PAUSED BY USER (from an earlier run)")
            if control["paused"] else "not paused" + (
                "" if control["enabled"] else "; control not available"), True)]
        return self._frame(environment, instance_id, "status", data, [
            ("Strategy", f"{literal(instance.get('label'))} · {literal(instance.get('symbol'))}", False),
            ("Health", f"{literal(assessment['health'])} (reasons: {literal(reasons)})", False),
            ("Lifecycle", lifecycle, True),
            ("Process", literal(data.get("process")), True),
            ("Position", self._position_text(status, assessment), True),
            ("Next boundary", when(status.get("next_boundary")), True),
            *user_control,
        ])

    def _strategy(self, environment, instance_id, **_):
        data, error = self._status_of(environment, instance_id)
        if error:
            return self._unavailable(environment, instance_id, error)
        instance = (data.get("status") or {}).get("instance") or {}
        interval = instance.get("schedule_interval_seconds")
        delay = instance.get("max_signal_delay_seconds")
        return self._frame(environment, instance_id, "strategy", data, [
            ("Strategy", literal(instance.get("strategy")), True),
            ("Label", literal(instance.get("label")), True),
            ("Symbol", literal(instance.get("symbol")), True),
            ("Candle timeframes", literal(", ".join(instance.get("candle_timeframes") or []) or None), True),
            ("Schedule interval", render.age(interval) if interval else "-", True),
            ("Max signal delay", render.age(delay) if isinstance(delay, (int, float)) else "-", True),
            ("Read-only run", literal(instance.get("read_only")), True),
            ("Started", when(instance.get("started_at")), True),
        ], severity="info" if data["assessment"]["availability"] == "current" else None)

    def _signal(self, environment, instance_id, **_):
        data, error = self._status_of(environment, instance_id)
        if error:
            return self._unavailable(environment, instance_id, error)
        status = data.get("status") or {}
        signal = status.get("last_signal") or {}
        return self._frame(environment, instance_id, "signal", data, [
            ("Last signal", literal(signal.get("signal")) if signal else "none calculated yet", False),
            ("Signal boundary", when(signal.get("boundary")), True),
            ("Calculated", when(signal.get("at")), True),
            ("Last boundary", when(status.get("last_boundary")), True),
            ("Next boundary", when(status.get("next_boundary")), True),
        ])

    def _position_text(self, status, assessment):
        state = assessment.get("position", "unknown")
        text = POSITION_TEXT.get(state, POSITION_TEXT["unknown"])
        position = status.get("position") or {}
        if state == "open" and position.get("side"):
            text += f" {literal(position['side'])}"
        if state == "unknown" and assessment.get("availability") in ("stale", "unknown"):
            text += " (status not current)"
        elif state == "unknown" and "position_state_inconsistent" in assessment.get("reasons", ()):
            text += " (recorded position is inconsistent)"
        return text

    def _positions(self, environment, instance_id, **_):
        data, error = self._status_of(environment, instance_id)
        if error:
            return self._unavailable(environment, instance_id, error)
        status, assessment = data.get("status") or {}, data["assessment"]
        position = status.get("position") or {}
        severity = "critical" if assessment["position"] == "uncertain" else None
        return self._frame(environment, instance_id, "positions", data, [
            ("Position", self._position_text(status, assessment), False),
            ("Verified", when(position.get("verified_at")), True),
            ("Strategy-owned", literal(position.get("owned_positions")), True),
            ("Other positions on instrument", literal(position.get("unowned_positions")), True),
            ("Execution phase", literal(status.get("phase")), True),
        ], severity=severity, description=None if assessment["availability"] == "current" else (
            "The trading process is not reporting: the position is UNKNOWN. The last "
            "recorded values are shown." if assessment["availability"] == "stale" else None))

    def _market(self, environment, instance_id, **_):
        data, error = self._status_of(environment, instance_id)
        if error:
            return self._unavailable(environment, instance_id, error)
        events, error = self._events_of(environment, instance_id, EVENT_WINDOW)
        if error:
            return self._unavailable(environment, instance_id, error)
        status = data.get("status") or {}
        run_id = (status.get("instance") or {}).get("run_id")
        markets = [entry for entry in events if entry["type"] == "market.status"]
        # Only the snapshot's own run says anything about the market now; an earlier run's
        # status (for example last weekend's CLOSED) is shown as history only.
        latest = next((entry for entry in reversed(markets)
                       if run_id is not None and entry["run_id"] == run_id), None)
        earlier = next((entry for entry in reversed(markets) if entry is not latest
                        and entry["run_id"] != run_id), None)
        current = data["assessment"]["availability"] == "current"
        if latest is None:
            market = ("UNKNOWN: no market status recorded in this run" if run_id
                      else "UNKNOWN: no market status recorded")
        else:
            fields = latest["fields"]
            market = (f"{literal(fields.get('status')).upper()} as of {when(latest['at'])}"
                      + ("" if current else " (last recorded; status not current)"))
        note = ("Source: the configured trading-week schedule (`trading_schedule`), reported "
                "only by strategies with a five-day trading week. It is not a broker market "
                "status and is never inferred from missing candles.")
        fields = [
            ("Market", market, False),
            ("Lifecycle", literal(status.get("lifecycle") or "unknown"), True),
            ("Source", literal(latest["fields"].get("source")) if latest else "-", True),
        ]
        if latest is None and earlier is not None:
            fields.append(("Previous run (historical, not current)",
                           f"{literal(earlier['fields'].get('status')).upper()} as of "
                           f"{when(earlier['at'])}", False))
        return self._frame(environment, instance_id, "market", data, fields,
                           severity="info" if current and latest else None, description=note)

    def _orders(self, environment, instance_id, **_):
        data, error = self._status_of(environment, instance_id)
        if error:
            return self._unavailable(environment, instance_id, error)
        events, error = self._events_of(environment, instance_id, EVENT_WINDOW)
        if error:
            return self._unavailable(environment, instance_id, error)
        status, assessment = data.get("status") or {}, data["assessment"]
        orders = status.get("orders") or {}
        current = assessment["availability"] in ("current", "stopped")
        recent = [entry for entry in events
                  if entry["type"] in ORDER_EVENTS
                  or (entry["type"] in ("trading.halted", "lifecycle.stopped")
                      and entry["fields"].get("outcome_uncertain") is True)][-RECENT_ORDERS:]
        lines = [f"{when(entry['at'])} {order_outcome(entry)}" for entry in recent]
        uncertain = orders.get("outcome_uncertain") is True
        return self._frame(environment, instance_id, "orders", data, [
            ("Awaiting confirmation",
             (f"entries {literal(orders.get('pending_entries'))}, "
              f"exits {literal(orders.get('pending_exits'))}") if current
             else "UNKNOWN (status not current)", True),
            ("Outcome uncertain", ("YES: reconcile on Capital.com" if uncertain else "no")
             if current else "UNKNOWN", True),
            ("Reversal", literal(orders.get("reversal")), True),
            ("Recent orders", "\n".join(lines) or "none recorded", False),
        ], severity="critical" if uncertain else None)

    def _logs(self, environment, instance_id, *, limit=LOG_DEFAULT):
        events, error = self._events_of(environment, instance_id, limit)
        if error:
            return self._unavailable(environment, instance_id, error)
        lines = [f"`{entry['id']}` {when(entry['at'])} **{event_name(entry['type'])}** "
                 + " ".join(f"{literal(key)}={literal(value)}" for key, value in sorted(
                     schema.known_fields(entry["type"], entry["fields"]).items())
                     if value is not None)
                 for entry in events]
        return render.embed(
            render.title(environment, instance_id, f"last {len(events)} events"),
            "\n".join(lines) or "No events recorded.", severity="info",
            fields=[("Environment", render.environment_text(environment), True)],
            footer=READ_ONLY_NOTE, timestamp=self._clock())


def event_name(kind) -> str:
    """The name of a known event type; an unrecognized one is stored text, not shown."""
    return literal(kind) if kind in schema.EVENT_TYPES else "unrecognized event type"


def order_outcome(entry) -> str:
    """One line that keeps requested, not sent, submitted, confirmed and uncertain apart."""
    fields = entry["fields"]
    what = " ".join(literal(part) for part in (fields.get("operation"), fields.get("direction"))
                    if part)
    kind = entry["type"]
    if kind == "order.requested":
        return f"REQUESTED {what}: outcome not yet known"
    if kind == "order.not_sent":
        return f"NOT SENT {what} ({literal(fields.get('reason'))})"
    if kind == "order.submitted":
        awaiting = fields.get("awaiting")
        return f"SUBMITTED {what}" + (": awaiting broker confirmation"
                                      if awaiting == "broker_confirmation" else "")
    if kind == "order.confirmed":
        return f"CONFIRMED {what} (by {literal(fields.get('confirmed_by'))})"
    return f"UNCERTAIN outcome: trading stopped ({literal(fields.get('reason'))}); reconcile on Capital.com"
