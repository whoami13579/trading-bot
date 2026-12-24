"""``/pause``, ``/resume`` and ``/stop`` for one DEMO instance (issue #39).

A slash command never changes anything. It resolves exactly one running DEMO instance,
shows it with its current state and the consequences, and issues a confirmation that is
valid for ``CONFIRM_TTL`` seconds, once, and only for the same user, server and channel.
The confirmation is bound to the action, environment, instance and run shown. Only a
confirmed press sends one ``ControlRequest`` through the management interface; the
trading process then performs it at its own safe point.

The reply reports what the engine acknowledged: ``COMPLETED``, ``REJECTED``, ``ACCEPTED``
(not confirmed yet) or ``UNCERTAIN``. LIVE instances are refused here and again by the
management contract, the client and the trading process. There is no start, restart,
order or close command.

Authorization (``access.control_denial``) is checked by the gateway and again by
``DiscordService`` before anything here runs. Refusals are logged with fixed codes only.
"""

from collections import OrderedDict
from dataclasses import dataclass, field
import logging
import secrets
import threading
import time

from trading_bot.discord_monitor import render
from trading_bot.discord_monitor.render import literal, when
from trading_bot.management import schema
from trading_bot.management.control import CONTROL_ENVIRONMENT
from trading_bot.management.interface import Command, ControlRequest, ContractError

_LOGGER = logging.getLogger(__name__)

CONTROL_COMMANDS = {
    "pause": "Pause one DEMO bot: no new signals or orders; positions stay open",
    "resume": "Resume one DEMO bot that was paused with /pause",
    "stop": "Stop one DEMO bot gracefully; positions stay open and it is not restarted",
}
_ACTIONS = {"pause": Command.PAUSE_TRADING, "resume": Command.RESUME_TRADING,
            "stop": Command.REQUEST_STOP}
CONFIRM_TTL = 30.0  # Seconds a confirmation stays valid.
MAX_CONFIRMATIONS = 32
SOURCE = "discord"
CONTROL_NOTE = "DEMO process control · places no orders and closes no positions"

WARNINGS = {
    "pause": "**Pausing does not close positions.** While paused the strategy evaluates no "
             "signals and sends no orders, **including its normal exits**. Orders already sent "
             "are still tracked until the broker confirms them. A restart stays paused.",
    "resume": "The bot first verifies its session, pending orders and broker positions. It then "
              "trades from the next scheduled boundary; missed signals are not replayed.",
    "stop": "**Stopping does not close positions.** The process ends and is not restarted, so "
            "**no strategy exit will run**. A later run never adopts or closes positions of this "
            "one: manage them on Capital.com.",
}
DONE = {
    "pause": "The engine confirmed the pause: no new signals or orders until /resume.",
    "resume": "The engine verified its state and resumed. The next future boundary is used.",
    "stop": "The process recorded its shutdown. It is not restarted.",
}
REASONS = {
    "already_paused": "Trading is already paused.",
    "not_paused": "Trading was not paused by a user, so there is nothing to resume.",
    "another_request_in_progress": "Another control request is still in progress.",
    "control_demo_only": "Only DEMO instances can be controlled.",
    "control_not_enabled": "This run was started without --remote-control, or its control "
                           "channel is not available.",
    "control_unavailable": "The trading process did not accept a connection; nothing was sent.",
    "instance_not_found": "No DEMO instance matches.",
    "instance_ambiguous": "Several DEMO instances are running; pass `instance`.",
    "instance_not_running": "The instance is not running.",
    "instance_stopping": "The instance is stopping.",
    "not_confirmed_yet": "The request was accepted but the engine has not performed it yet. "
                         "A pause or stop still takes effect at its next safe point.",
    "control_response_missing": "No answer was received. Whether the request took effect is "
                                "UNKNOWN: check /status, and stop the bot locally if needed.",
    "unknown_request": "The trading process no longer remembers this request. Whether it took "
                       "effect is UNKNOWN: check /status.",
    "run_replaced": "Another run of the bot has started. Whether the request took effect before "
                    "is UNKNOWN: check /status.",
    "run_ended": "The run ended without recording whether it performed the request. Check "
                 "/status, also after a restart.",
    "process_exited_without_record": "The process ended without recording its state. Reconcile "
                                     "positions and orders on Capital.com.",
    "network_recovery_in_progress": "The bot is recovering from a network outage. It stays "
                                    "paused; try again once it has recovered.",
    "orders_pending_confirmation": "An order still awaits broker confirmation. It stays paused.",
    "revalidation_failed": "The session or broker state could not be verified. It stays paused.",
    "safety_halt": "Trading was halted by a safety check. Reconcile on Capital.com.",
    "run_mismatch": "The bot was restarted since the command; run the command again.",
    "confirmation_invalid": "This confirmation expired or was already used. Nothing was sent; "
                            "run the command again.",
}
_SEVERITY = {"completed": "success", "accepted": "warning", "rejected": "warning",
             "uncertain": "critical"}


@dataclass(frozen=True)
class ControlReply:
    embeds: list = field(default_factory=list)
    token: str | None = None  # Set only when a confirmation is requested.


@dataclass(frozen=True)
class _Confirmation:
    action: str
    caller: object  # access.Caller: user, server and channel.
    instance_id: str
    run_id: str
    created: float


class Controls:
    def __init__(self, interface, *, clock=schema.utc_now, monotonic=time.monotonic,
                 ttl=CONFIRM_TTL):
        self.interface = interface
        self._clock = clock
        self._monotonic = monotonic
        self.ttl = ttl
        self._lock = threading.Lock()
        self._waiting = OrderedDict()  # token -> _Confirmation; bounded.

    # --- replies ------------------------------------------------------------------

    def _reply(self, instance_id, text, description, *, severity, fields=(), token=None):
        title = (render.title(CONTROL_ENVIRONMENT, instance_id, text) if instance_id else text)
        return ControlReply([render.embed(title, description, severity=severity, fields=fields,
                                          footer=CONTROL_NOTE, timestamp=self._clock())], token)

    def _refused(self, action, code, instance_id=None):
        code = schema.code(code)
        _LOGGER.warning("Discord control refused action=%s reason=%s", action, code)
        return self._reply(instance_id, f"{action} REJECTED",
                           f"`{code}`\n{REASONS.get(code, 'Nothing was changed.')}",
                           severity="warning")

    # --- command: ask for confirmation --------------------------------------------

    def _handle(self, command, **fields):
        try:
            response = self.interface.handle(ControlRequest(command=command, **fields))
        except ContractError as error:
            return None, error.code
        return (response.data, None) if response.ok else (None, response.error)

    def _target(self, instance):
        """(instance ID, error): the one running DEMO instance meant, never a guess."""
        data, error = self._handle(Command.LIST_INSTANCES)
        if error is not None:
            return None, error
        matching = [entry for entry in data["instances"]
                    if instance in (None, entry["instance_id"])]
        demo = [entry["instance_id"] for entry in matching
                if entry["environment"] == CONTROL_ENVIRONMENT
                and (instance is not None or entry["process"] == "running")]
        if len(demo) > 1:
            return None, "instance_ambiguous"
        if demo:
            return demo[0], None
        live = instance is not None and any(entry["environment"] == "live" for entry in matching)
        return None, "control_demo_only" if live else "instance_not_found"

    def prompt(self, action, caller, *, instance=None) -> ControlReply:
        """Describe the target and its consequences; nothing is sent to the bot."""
        if action not in _ACTIONS:
            return self._refused("control", "unknown_command")
        if instance is not None and not schema.valid_instance_id(instance):
            return self._refused(action, "invalid_request")
        instance_id, error = self._target(instance)
        if error is not None:
            return self._refused(action, error)
        data, error = self._handle(Command.GET_STATUS, environment=CONTROL_ENVIRONMENT,
                                   instance_id=instance_id)
        if error is not None:
            return self._refused(action, error, instance_id)
        status, assessment = data["status"], data["assessment"]
        if status is None or assessment["availability"] != "current":
            return self._refused(action, "instance_not_running", instance_id)
        control = status.get("control") or {}
        if control.get("enabled") is not True:
            return self._refused(action, "control_not_enabled", instance_id)
        if action == "pause" and control["paused"]:
            return self._refused(action, "already_paused", instance_id)
        if action == "resume" and not control["paused"]:
            return self._refused(action, "not_paused", instance_id)
        token = self._issue(_Confirmation(action, caller, instance_id,
                                          status["instance"]["run_id"], self._monotonic()))
        instance_info = status["instance"]
        return self._reply(
            instance_id, f"confirm {action}", WARNINGS[action], severity="warning", token=token,
            fields=[("Environment", render.environment_text(CONTROL_ENVIRONMENT), True),
                    ("Strategy", f"{literal(instance_info.get('label'))} · "
                                 f"{literal(instance_info.get('symbol'))}", True),
                    ("Run started", when(instance_info.get("started_at")), True),
                    ("Paused by user", "yes" if control["paused"] else "no", True),
                    *_exposure_fields(schema.exposure(status)),
                    ("Confirm within", f"{self.ttl:.0f} s, once, by you only", False)])

    def _issue(self, confirmation) -> str:
        token = secrets.token_hex(16)
        with self._lock:
            # A new command replaces the caller's earlier unanswered confirmation.
            for old in [key for key, item in self._waiting.items()
                        if item.caller.user_id == confirmation.caller.user_id]:
                del self._waiting[old]
            self._waiting[token] = confirmation
            while len(self._waiting) > MAX_CONFIRMATIONS:
                self._waiting.popitem(last=False)
        return token

    def _use(self, token, caller) -> _Confirmation | None:
        """The confirmation, consumed; None when expired, used or issued to someone else."""
        with self._lock:
            confirmation = self._waiting.get(token) if isinstance(token, str) else None
            if confirmation is None or confirmation.caller != caller:
                return None  # Another caller cannot use it up either.
            del self._waiting[token]
        return confirmation if self._monotonic() - confirmation.created <= self.ttl else None

    # --- confirmation ---------------------------------------------------------------

    def cancel(self, token, caller) -> ControlReply:
        if self._use(token, caller) is None:
            return self._refused("control", "confirmation_invalid")
        return self._reply(None, "Cancelled", "Nothing was sent to the bot.", severity="info")

    def confirm(self, token, caller) -> ControlReply:
        """Send the confirmed request once and report what the engine acknowledged."""
        confirmation = self._use(token, caller)
        if confirmation is None:
            return self._refused("control", "confirmation_invalid")
        action, instance_id = confirmation.action, confirmation.instance_id
        try:
            response = self.interface.handle(ControlRequest(
                command=_ACTIONS[action], environment=CONTROL_ENVIRONMENT,
                instance_id=instance_id, run_id=confirmation.run_id,
                request_id=secrets.token_hex(16), source=SOURCE))
        except ContractError as error:
            return self._refused(action, error.code, instance_id)
        state = response.data.get("state")
        if state is None:  # Refused by the contract; nothing was sent.
            return self._refused(action, response.error, instance_id)
        return self._outcome(action, instance_id, state, response.data)

    def _outcome(self, action, instance_id, state, data) -> ControlReply:
        reason, exposure = data.get("reason"), data.get("exposure")
        completed = state == "completed"
        lines = [DONE[action]] if completed else [
            f"`{schema.code(reason)}`" if reason else "",
            REASONS.get(reason, "Check /status before relying on any state.")]
        if completed and reason:
            lines.append(f"Trading had already HALTED: `{schema.code(reason)}`.")
        if completed and action == "pause" and data.get("persisted") is not True:
            lines.append("The paused state could not be recorded: a restart would NOT stay paused.")
        if action != "resume" and exposure is not None:
            if exposure["unresolved"]:
                lines.append("**Unresolved orders:** " + (
                    "an order is still pending or its outcome is uncertain. "
                    + ("Reconcile positions and orders on Capital.com before restarting."
                       if action == "stop" else "It stays tracked while paused.")))
            if exposure["owned_positions"]:
                lines.append("**A strategy position is still OPEN** and was not closed.")
        elif action == "stop" and exposure is None:
            lines.append("Its exposure is UNKNOWN: check Capital.com.")
        severity = _SEVERITY.get(state, "unknown")
        if completed and action != "resume" and exposure is not None and (
                exposure["unresolved"] or exposure["owned_positions"]):
            severity = "warning"
        _LOGGER.info("Discord control action=%s state=%s reason=%s", action, schema.code(state),
                     schema.code(reason) if reason else "none")
        return self._reply(instance_id, f"{action} {state.upper()}",
                           "\n".join(line for line in lines if line), severity=severity,
                           fields=_exposure_fields(exposure))


def _exposure_fields(exposure) -> list:
    """What stays open on the account, as the bot last recorded it."""
    if exposure is None:
        return []

    def shown(value):
        return "UNKNOWN" if value is None else literal(value)

    return [("Strategy-owned positions", shown(exposure["owned_positions"]), True),
            ("Pending orders", shown(exposure["pending_orders"]), True),
            ("Order outcome uncertain", "YES" if exposure["outcome_uncertain"] else "no", True)]
