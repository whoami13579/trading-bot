"""DEMO process control: pause, resume and stop of one running instance (issue #39).

``ProcessControl`` is shared by the local control server thread (``control_socket``)
and the trading thread. The server only *submits* a validated request. The trading
thread *takes* it at one of its own safe points, performs the transition through the
engine's existing paths and then reports it ``completed`` or ``rejected``. A request is
therefore never reported as done before the engine acknowledged the actual transition,
and nothing here interrupts an order request, a confirmation or a broker read.

States of one request:

``accepted``   valid and handed to the trading thread; nothing has changed yet
``completed``  the trading thread performed the transition (a stop completes when the
               run has recorded its end, which the client reads from the store)
``rejected``   not performed, with a fixed reason code
``uncertain``  no definite answer, such as an outcome no longer remembered; never treated
               as success or as a rejection

Refused before the trading thread sees them: requests for LIVE, another instance or
another run, duplicates (``request_id``), expired (``REQUEST_MAX_AGE``) and out-of-order
ones, and a pause or resume while another one is in progress. A resume the trading
thread does not take within ``RESUME_MAX_WAIT`` is rejected, so that trading never
resumes unexpectedly later. A stop supersedes an outstanding pause or resume.

Audit events name the full request ID. ``control.accepted`` is followed by at most one
``control.completed`` or ``control.rejected``, the outcome of that request. A submission
that is not accepted is ``control.refused``: it says nothing about an earlier request with
the same ID, so it is never evidence of an outcome.

This module holds no broker access: control never submits, changes or closes an order.
"""

from collections import OrderedDict
from dataclasses import dataclass
import logging
import math
import re
import threading
from time import monotonic as _monotonic  # Bound at import: unaffected by test clocks.

from trading_bot.management import schema

_LOGGER = logging.getLogger(__name__)

PAUSE, RESUME, STOP = "pause", "resume", "stop"
ACTIONS = (PAUSE, RESUME, STOP)
ACCEPTED, COMPLETED, REJECTED, UNCERTAIN = "accepted", "completed", "rejected", "uncertain"

CONTROL_ENVIRONMENT = "demo"  # The only environment that can be controlled.
REQUEST_MAX_AGE = 30.0  # Seconds between issuing a request and its submission.
RESUME_MAX_WAIT = 15.0  # Seconds the trading thread may take to pick up a resume.
MAX_RESULTS = 64  # Remembered outcomes, and as many refused submissions. Outstanding
# requests (at most 3) are never evicted, and refusals never evict an outcome.

PAUSE_NOT_RECORDED = "pause_not_recorded"  # Audit note: a restart would not stay paused.

_REQUEST_ID = re.compile(r"[0-9a-f]{32}")
_RUN_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class ControlRefused(ValueError):
    """A request that cannot be used at all. ``reason`` is a fixed code."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def valid_request_id(value) -> bool:
    return isinstance(value, str) and _REQUEST_ID.fullmatch(value) is not None


def valid_run_id(value) -> bool:
    return isinstance(value, str) and _RUN_ID.fullmatch(value) is not None


@dataclass(frozen=True)
class ActionRequest:
    """One typed control request for one run of one instance."""

    action: str
    environment: str
    instance_id: str
    run_id: str
    request_id: str
    issued_at: float  # System-wide monotonic seconds of the issuing process.
    source: str  # Code of the frontend, such as ``discord``.

    def __post_init__(self):
        if not isinstance(self.action, str) or self.action not in ACTIONS:
            raise ControlRefused("unknown_control_action")
        if not isinstance(self.environment, str) or self.environment not in schema.ENVIRONMENTS:
            raise ControlRefused("invalid_request")
        if (not schema.valid_instance_id(self.instance_id) or not valid_run_id(self.run_id)
                or not valid_request_id(self.request_id)
                or type(self.issued_at) not in (int, float) or not math.isfinite(self.issued_at)
                or not isinstance(self.source, str) or schema.code(self.source) != self.source):
            raise ControlRefused("invalid_request")


class ProcessControl:
    """Requested and actual control state of one DEMO run."""

    def __init__(self, *, environment, instance_id, run_id, record=None, paused=False,
                 monotonic=_monotonic, clock=schema.utc_now):
        if environment != CONTROL_ENVIRONMENT:
            raise ControlRefused("control_demo_only")
        self.environment = environment
        self.instance_id = instance_id
        self.run_id = run_id
        self._record = record  # (event type, fields): the bounded, sanitized audit events.
        self._monotonic = monotonic
        self._clock = clock
        self._lock = threading.Lock()
        self.paused = paused is True  # Written by the trading thread only.
        self.paused_since = None
        self.persisted = self.paused  # The server recorded the pause for a restart.
        self._pending = None  # Accepted pause or resume, not yet taken.
        self._pending_since = 0.0
        self._active = None  # Taken by the trading thread, not yet finished.
        self._stop = None
        self._last_issued = None
        self._closed = False
        self._results = OrderedDict()  # request ID -> {"state", "reason", "refused"}.
        self._forgot = False  # An outcome was evicted: an unknown ID may be an old request.
        self._ready = threading.Event()
        self._failure = "control_not_started"

    # --- availability -----------------------------------------------------------

    def mark_ready(self, failure=None):
        """The server listens (``None``) or cannot (a fixed reason code)."""
        self._failure = failure
        self._ready.set()

    def wait_ready(self, timeout) -> str | None:
        """None once requests can be received, otherwise the reason code."""
        return self._failure if self._ready.wait(timeout) else "control_start_timeout"

    def restore(self, paused):
        """The state an earlier run left. Called under the instance lock, before the socket
        exists and before ``mark_ready`` lets the trading thread start."""
        with self._lock:
            self.paused = self.persisted = paused is True

    # --- server thread ----------------------------------------------------------

    def _refusal(self, request):
        if request.environment != CONTROL_ENVIRONMENT:
            return "control_demo_only"
        if request.instance_id != self.instance_id:
            return "instance_mismatch"
        if request.run_id != self.run_id:
            return "run_mismatch"
        if request.request_id in self._results:
            return "duplicate_request"
        if not -1.0 <= self._monotonic() - request.issued_at <= REQUEST_MAX_AGE:
            return "request_expired"
        if self._last_issued is not None and request.issued_at <= self._last_issued:
            return "out_of_order_request"
        if self._closed or self._stop is not None:
            return "instance_stopping"
        if request.action == STOP:
            return None  # Always possible: it supersedes a pause or resume.
        if self._pending is not None or self._active is not None:
            return "another_request_in_progress"
        if request.action == PAUSE and self.paused:
            return "already_paused"
        if request.action == RESUME and not self.paused:
            return "not_paused"
        return None

    def submit(self, request: ActionRequest) -> dict:
        """Accept or refuse ``request``; never performs it."""
        with self._lock:
            reason = self._refusal(request)
            if reason is not None:
                # A known ID keeps its recorded outcome; a refused new one can never
                # succeed later under the same ID. Once outcomes were forgotten, a new ID
                # cannot be told from a replayed one.
                if request.request_id not in self._results:
                    state, known = ((UNCERTAIN, "unknown_request") if self._forgot
                                    else (REJECTED, reason))
                    self._remember(request, state, known, refused=True)
                self._event("control.refused", request, reason)
                return {"state": REJECTED, "reason": reason}
            self._last_issued = request.issued_at
            self._remember(request, ACCEPTED, None)
            self._event("control.accepted", request)
            if request.action == STOP:
                self._stop = request
                if self._pending is not None:
                    superseded, self._pending = self._pending, None
                    self._finish(superseded, REJECTED, "superseded_by_stop")
            else:
                self._pending = request
                self._pending_since = self._monotonic()
            return {"state": ACCEPTED, "reason": None}

    def result(self, request_id) -> dict:
        """An unknown ID may be a finished request that is no longer remembered, so it is
        never reported as rejected."""
        with self._lock:
            entry = self._results.get(request_id)
            return ({"state": entry["state"], "reason": entry["reason"]} if entry
                    else {"state": UNCERTAIN, "reason": "unknown_request"})

    def pause_wanted(self) -> bool:
        """Paused, or a pause was accepted: a restart must then start paused."""
        with self._lock:
            return self.paused or any(request is not None and request.action == PAUSE
                                      for request in (self._pending, self._active))

    def close(self):
        """The run is ending: nothing more is accepted, and nothing outstanding is done."""
        with self._lock:
            self._closed = True
            for request in (self._pending, self._active):
                if request is not None:
                    self._finish(request, REJECTED, "instance_stopping")
            self._pending = self._active = None

    # --- trading thread ---------------------------------------------------------

    def take(self) -> ActionRequest | None:
        """The request to perform now, at a safe point of the trading thread."""
        with self._lock:
            if self._stop is not None:
                return self._stop
            request, self._pending = self._pending, None
            if request is None:
                return None
            if (request.action == RESUME
                    and self._monotonic() - self._pending_since > RESUME_MAX_WAIT):
                self._finish(request, REJECTED, "request_expired")
                return None
            self._active = request
            return request

    def complete(self, request) -> bool:
        """The trading thread performed a pause, or is about to resume; False when a resume
        is no longer allowed because the run is stopping."""
        with self._lock:
            self._active = None
            if request.action == RESUME and (self._closed or self._stop is not None):
                self._finish(request, REJECTED, "superseded_by_stop")
                return False
            self.paused = request.action == PAUSE
            self.paused_since = self._clock() if self.paused else None
            self._finish(request, COMPLETED, None, note=(
                None if self.persisted or not self.paused else PAUSE_NOT_RECORDED))
            return True

    def reject(self, request, reason):
        with self._lock:
            self._active = None
            self._finish(request, REJECTED, reason)

    def snapshot(self) -> dict:
        """The ``control`` part of the status snapshot."""
        return {"enabled": not self._closed and self._failure is None, "paused": self.paused,
                "paused_since": schema.iso(self.paused_since)}

    # --- internals (lock held) ----------------------------------------------------

    def _remember(self, request, state, reason, *, refused=False):
        self._results[request.request_id] = {"state": state, "reason": reason,
                                             "refused": refused}
        finished = [key for key, entry in self._results.items()
                    if entry["state"] != ACCEPTED and entry["refused"] is refused]
        for key in finished[:-MAX_RESULTS]:
            del self._results[key]
            self._forgot = self._forgot or not refused

    def _finish(self, request, state, reason, *, note=None):
        """``note``: a reason for the audit event only."""
        entry = self._results.get(request.request_id)
        if entry is None or entry["state"] != ACCEPTED:
            return  # Already finished: the first outcome stands.
        self._results.move_to_end(request.request_id)  # Remembered from now on.
        self._remember(request, state, reason)
        self._event(f"control.{state}", request, reason or note)

    def _event(self, event_type, request, reason=None):
        """Audit: a sanitized event in the bounded store and one log line. The request ID is
        random; no Discord or broker identifier is recorded. The log shows a prefix of it."""
        fields = {"action": request.action, "source": request.source,
                  "request": request.request_id}
        if reason is not None:
            fields["reason"] = reason
        _LOGGER.warning("Remote control %s action=%s source=%s request=%s%s",
                        event_type.split(".")[1], request.action, request.source,
                        request.request_id[:8], f" reason={reason}" if reason else "")
        if self._record is not None:
            try:
                self._record(event_type, fields)
            except Exception:
                pass  # Auditing never affects control or trading.
