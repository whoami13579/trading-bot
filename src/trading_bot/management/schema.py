"""Versioned, sanitized status snapshot and structured event schema.

Everything published is built from allowlisted fields of fixed types. Reason codes
are lower-case identifiers, display text is short printable text, and identifiers
of broker deals, accounts, order references, credentials, URLs, raw broker payloads
and exception text are never part of the schema. A value that does not fit its type
is replaced (``unspecified``) or dropped, never stored as given.

Status snapshot (``SCHEMA_VERSION`` 1)
--------------------------------------
``instance``  identity: instance ID, environment (``demo``/``live``), run ID, strategy
              key, label, symbol, candle timeframes, schedule interval, read-only flag,
              start time and ``--max-signal-delay``.
``lifecycle`` ``starting``, ``running``, ``paused`` (network recovery),
              ``waiting_market_open``, ``stopped`` or ``halted``.
``phase``     ``SinglePositionExecution.status()`` phase: ``flat``, ``open``,
              ``entry_pending``, ``exit_pending`` or ``halted``.
``position``  the last broker verification of the strategy-owned position:
              ``state`` ``unverified`` (no verification in this run), ``flat`` or
              ``open``, its ``side``, ``verified_at``, owned and unowned counts.
``orders``    pending (acknowledged, unconfirmed) entries and exits, whether an order
              outcome is uncertain, and an in-progress reversal stage.
``last_signal``, ``last_boundary``, ``next_boundary``, ``updated_at``; the store adds
``heartbeat_at`` and ``publisher`` (dropped events, write failures).

A snapshot alone never says the bot is healthy or flat: ``assess`` combines it with
the heartbeat age and the current time, and reports ``unknown`` or ``stale`` rather
than the last recorded state whenever it cannot be trusted.
"""

from datetime import datetime, timedelta, timezone
import re

SCHEMA_VERSION = 1

ENVIRONMENTS = ("demo", "live")

# Lifecycle states.
STARTING, RUNNING, PAUSED, WAITING_MARKET_OPEN, STOPPED, HALTED = (
    "starting", "running", "paused", "waiting_market_open", "stopped", "halted")
LIFECYCLES = (STARTING, RUNNING, PAUSED, WAITING_MARKET_OPEN, STOPPED, HALTED)
FINISHED = (STOPPED, HALTED)

# Field types of the event schema.
CODE, TEXT, INT, BOOL, TIME, SIDE, OPERATION, MARKET, PHASE = (
    "code", "text", "int", "bool", "time", "side", "operation", "market", "phase")

# Event type -> allowlisted fields and their types. Any other field is dropped.
EVENT_TYPES = {
    # Process lifecycle.
    "lifecycle.starting": {"read_only": BOOL},
    "lifecycle.running": {},
    "lifecycle.stopped": {"reason": CODE, "lifecycle": CODE, "owned_positions": INT,
                          "pending_orders": INT, "outcome_uncertain": BOOL},
    # Decisions and cycles.
    "signal.changed": {"signal": TEXT, "previous": TEXT, "boundary": TIME},
    "cycle.skipped": {"reason": CODE, "boundary": TIME},
    "cycle.failed": {"boundary": TIME},
    # Orders: a request is not an acknowledgement, and an acknowledgement is not a
    # confirmation. A request whose outcome is uncertain ends in ``trading.halted`` or
    # ``lifecycle.stopped`` with ``outcome_uncertain``.
    "order.requested": {"operation": OPERATION, "direction": SIDE, "reversal": BOOL},
    "order.not_sent": {"operation": OPERATION, "direction": SIDE, "reason": CODE},
    "order.submitted": {"operation": OPERATION, "direction": SIDE, "reversal": BOOL,
                        "awaiting": CODE},
    "order.confirmed": {"operation": OPERATION, "direction": SIDE, "confirmed_by": CODE},
    # Stops, recovery and market status.
    "trading.halted": {"reason": CODE, "phase": PHASE, "outcome_uncertain": BOOL},
    "recovery.paused": {"reason": CODE, "phase": CODE},
    "recovery.resumed": {"phase": CODE, "pending_orders": INT},
    "market.status": {"status": MARKET, "source": CODE},
}

_CODE = re.compile(r"[a-z0-9][a-z0-9_]{0,63}")
_INSTANCE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_TEXT_LIMIT = 80
_SIDES = ("BUY", "SELL")
_OPERATIONS = ("open", "close")
_MARKET = ("open", "closed")
_PHASES = ("flat", "open", "entry_pending", "exit_pending", "halted")
UNSPECIFIED = "unspecified"


class SchemaError(ValueError):
    """An unknown event type: a programming error, never broker or user data."""


def utc_now():
    return datetime.now(timezone.utc)


def iso(moment) -> str | None:
    """Fixed-width UTC ISO 8601 text (sortable), or None."""
    if not isinstance(moment, datetime) or moment.tzinfo is None:
        return None
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_time(text) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def code(value) -> str:
    """A fixed lower-case reason code; anything else becomes ``unspecified``."""
    return value if isinstance(value, str) and _CODE.fullmatch(value) else UNSPECIFIED


def text(value, limit=_TEXT_LIMIT) -> str | None:
    """Short single-line printable display text, or None."""
    if not isinstance(value, str):
        return None
    cleaned = "".join(ch if ch.isprintable() else " " for ch in value).strip()
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit] or None


def valid_instance_id(value) -> bool:
    return isinstance(value, str) and _INSTANCE.fullmatch(value) is not None


def instance_id_for(strategy_key, symbol) -> str:
    """Default instance ID: strategy and symbol, lower-case, restricted characters."""
    raw = f"{strategy_key}-{symbol}".lower()
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", raw).strip("-_")[:64]
    return cleaned if valid_instance_id(cleaned) else "instance"


def field(kind, value):
    """``value`` coerced to a schema field type, or None."""
    if value is None:
        return None
    if kind == CODE:
        return code(value)
    if kind == TEXT:
        return text(value)
    if kind == INT:
        return value if type(value) is int and 0 <= value < 2**31 else None
    if kind == BOOL:
        return value if type(value) is bool else None
    if kind == TIME:
        return iso(value) if isinstance(value, datetime) else (
            value if parse_time(value) is not None else None)
    choices = {SIDE: _SIDES, OPERATION: _OPERATIONS, MARKET: _MARKET, PHASE: _PHASES}[kind]
    return value if value in choices else None


def event_fields(event_type, fields) -> dict:
    """Only the allowlisted fields of ``event_type``, each coerced to its type."""
    try:
        allowed = EVENT_TYPES[event_type]
    except KeyError:
        raise SchemaError("unknown_management_event_type") from None
    return {name: field(kind, fields.get(name)) for name, kind in allowed.items()
            if name in fields}


# --- assessment -------------------------------------------------------------

HEARTBEAT_STALE_FACTOR = 3  # Missing heartbeats before a snapshot is stale.
BOUNDARY_GRACE_SECONDS = 60.0  # Beyond --max-signal-delay before a boundary is overdue.


def position_conflict(state, owned, phase) -> bool:
    """Whether a reported ``flat`` or ``open`` position contradicts the ownership count
    or the execution phase recorded beside it.

    Ownership is recorded before the confirmation is reported, so an interruption or
    a failed report in between leaves the reported position behind. A conflict means
    the position is not known; the count alone never makes it ``flat`` or ``open``.
    """
    counted = type(owned) is int
    if state == "open":
        return (counted and owned == 0) or phase == "flat"
    if state == "flat":
        return (counted and owned > 0) or phase == "open"
    return False


def assess(status, *, now=None, process=None) -> dict:
    """What a reader may conclude from ``status`` now, never more than it supports.

    ``availability``: ``unknown`` (no snapshot), ``stale`` (heartbeat older than
    ``HEARTBEAT_STALE_FACTOR`` intervals, or the writer no longer holds the instance
    lock), ``stopped`` (the run ended) or ``current``.

    ``position``: ``unknown`` unless current (or stopped, as last verified);
    ``unverified`` before the first broker verification of this run;
    ``uncertain`` with an uncertain order outcome; ``changing`` while an order awaits
    confirmation; ``unknown`` (reason ``position_state_inconsistent``) when the
    recorded position contradicts its ownership count or phase; otherwise the
    verified ``flat`` or ``open``.

    ``health``: ``healthy`` only for a current, running (or waiting for the market to
    open) instance without halts, uncertainty, pending orders, unowned positions on
    its instrument or an overdue boundary; ``stopped``; ``unknown`` when not current;
    otherwise ``attention``. ``reasons`` lists fixed codes explaining the result.
    """
    now = now or utc_now()
    if not isinstance(status, dict):
        return {"availability": "unknown", "health": "unknown", "position": "unknown",
                "heartbeat_age_seconds": None, "reasons": ["no_status_recorded"]}
    reasons = []
    instance = status.get("instance") or {}
    lifecycle = status.get("lifecycle")
    heartbeat = parse_time(status.get("heartbeat_at"))
    interval = status.get("heartbeat_interval_seconds")
    age = (now - heartbeat).total_seconds() if heartbeat else None
    orders = status.get("orders") or {}
    position = status.get("position") or {}
    pending = (orders.get("pending_entries") or 0) + (orders.get("pending_exits") or 0)
    uncertain = orders.get("outcome_uncertain") is True

    if lifecycle in FINISHED:
        availability = "stopped"
    elif (age is None or not isinstance(interval, (int, float)) or interval <= 0
          or age > HEARTBEAT_STALE_FACTOR * interval):
        availability = "stale"
        reasons.append("heartbeat_stale")
    elif process == "not_running":
        availability = "stale"
        reasons.append("process_not_running")
    else:
        availability = "current"

    inconsistent = False
    if availability in ("current", "stopped"):
        if uncertain:
            position_state = "uncertain"
        elif pending:
            position_state = "changing"
        else:
            # The writer records ``unknown`` for a conflict it detected itself.
            inconsistent = position.get("state") == "unknown" or position_conflict(
                position.get("state"), position.get("owned_positions"), status.get("phase"))
            position_state = position.get("state") if not inconsistent and position.get(
                "state") in ("unverified", "flat", "open") else "unknown"
    else:
        position_state = "unknown"

    if uncertain:
        reasons.append("order_outcome_uncertain")
    if pending:
        reasons.append("orders_pending_confirmation")
    if inconsistent:
        reasons.append("position_state_inconsistent")
    if lifecycle == HALTED or status.get("phase") == "halted":
        reasons.append("trading_halted")
    if lifecycle == PAUSED:
        reasons.append("network_recovery_paused")
    if lifecycle == STARTING:
        reasons.append("starting")
    if (position.get("unowned_positions") or 0) > 0:
        reasons.append("unowned_positions_on_instrument")
    next_boundary = parse_time(status.get("next_boundary"))
    delay = instance.get("max_signal_delay_seconds")
    if (availability == "current" and lifecycle == RUNNING and next_boundary is not None
            and isinstance(delay, (int, float))
            and now > next_boundary + timedelta(seconds=delay + BOUNDARY_GRACE_SECONDS)):
        reasons.append("boundary_overdue")

    if availability == "stopped":
        health = "stopped"
    elif availability != "current":
        health = "unknown"
    elif lifecycle in (RUNNING, WAITING_MARKET_OPEN) and not reasons:
        health = "healthy"
    else:
        health = "attention"
    return {"availability": availability, "health": health, "position": position_state,
            "heartbeat_age_seconds": round(age, 3) if age is not None else None,
            "reasons": reasons}
