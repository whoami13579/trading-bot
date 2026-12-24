"""Local transport of process control: an owner-only Unix domain socket.

Server: the trading process of a DEMO run started with ``--remote-control`` listens on
``<runtime>/demo/<instance>.sock``. The socket exists only while the process holds the
instance lock, so it always belongs to the run that publishes the instance's status.
The runtime directory is ``0700`` and the socket ``0600``; both ends also require the
peer process to run as the same user (``SO_PEERCRED``). There is no network listener.

Protocol: one JSON object per connection and line, at most ``MAX_MESSAGE`` bytes, with
exactly the expected keys. ``submit`` hands one typed action to ``ProcessControl`` and
returns at once; ``result`` reads a request's state. No message carries a command line,
path, process ID, strategy parameter or order.

Restart: while an instance is paused, an empty ``<instance>.paused`` marker beside its
database makes a later run of the instance with ``--remote-control`` start paused, so
that a restart never resumes trading by itself. The marker is read and written only by the
holder of the instance lock: a run restores it after the previous run released the lock
and before its own socket exists or trading starts.

Failure isolation: the server runs in its own daemon thread with bounded reads. A
missing, slow, malformed or foreign client cannot block the trading thread.
"""

import json
import logging
import os
import socket
import stat
import struct
import threading
from time import monotonic as _monotonic, sleep as _sleep  # Unaffected by test clocks.

from trading_bot.management import schema
from trading_bot.management.control import (
    ACCEPTED, COMPLETED, CONTROL_ENVIRONMENT, PAUSE, REJECTED, STOP, UNCERTAIN, ActionRequest,
    PAUSE_NOT_RECORDED, ControlRefused, valid_request_id, valid_run_id)
from trading_bot.management.store import (
    DEFAULT_MAX_EVENTS, StoreUnavailable, _private_file, platform_supported, runtime_path)

_LOGGER = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
SOCKET_SUFFIX = ".sock"
PAUSED_SUFFIX = ".paused"
MAX_MESSAGE = 4096
MAX_SOCKET_PATH = 107  # Bytes of sockaddr_un.sun_path on Linux, without its terminator.
CONNECTION_TIMEOUT = 2.0  # Seconds one connection may take in total.
ACCEPT_TIMEOUT = 0.25
CLOSE_TIMEOUT = 1.0
DEFAULT_WAIT = 15.0  # Seconds a client waits for the actual transition.
DEFAULT_POLL = 0.25

_SUBMIT_KEYS = {"version", "op", "action", "environment", "instance_id", "run_id", "request_id",
                "issued_at", "source"}
_RESULT_KEYS = {"version", "op", "run_id", "request_id"}


def control_supported() -> bool:
    """Unix sockets with peer credentials (Linux, including WSL); fail closed elsewhere."""
    return (platform_supported() and hasattr(socket, "AF_UNIX")
            and hasattr(socket, "SO_PEERCRED"))


def socket_path(runtime_dir, environment, instance_id):
    return runtime_path(runtime_dir, environment, instance_id, SOCKET_SUFFIX)


def paused_path(runtime_dir, environment, instance_id):
    return runtime_path(runtime_dir, environment, instance_id, PAUSED_SUFFIX)


def left_paused(runtime_dir, environment, instance_id) -> bool:
    """Whether the instance was paused when it last ran; an unreadable marker counts.
    Reliable only while holding the instance lock."""
    try:
        os.lstat(paused_path(runtime_dir, environment, instance_id))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _same_user(connection) -> bool:
    size = struct.calcsize("3i")
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size)
    _, uid, _ = struct.unpack("3i", credentials)
    return uid == os.getuid()


def _receive(connection, deadline) -> bytes:
    """One line within the size and time limits, or b"" when there is none."""
    data = b""
    while b"\n" not in data:
        remaining = deadline - _monotonic()
        if remaining <= 0 or len(data) > MAX_MESSAGE:
            return b""
        connection.settimeout(remaining)
        chunk = connection.recv(MAX_MESSAGE + 1 - len(data))
        if not chunk:
            return b""
        data += chunk
    return data.split(b"\n", 1)[0]


def _decode(line) -> dict:
    try:
        message = json.loads(line)
    except (ValueError, RecursionError):
        raise ControlRefused("invalid_request") from None
    if not isinstance(message, dict):
        raise ControlRefused("invalid_request")
    return message


class ControlServer:
    """Owned by the publisher's writer thread, which holds the instance lock."""

    def __init__(self, runtime_dir, control):
        self.control = control
        self._instance = (runtime_dir, control.environment, control.instance_id)
        self.path = socket_path(*self._instance)
        self._marker = paused_path(*self._instance)
        self._marker_lock = threading.Lock()  # The serving and the writer thread.
        self._marker_owned = False  # Only between ``open`` and ``close``.
        self._marker_failed = False
        self._socket = None
        self._thread = None
        self._stopping = threading.Event()

    # --- lifecycle (writer thread) ------------------------------------------------

    def open(self):
        """Restore the paused state, then listen or mark control unavailable. The caller
        holds the instance lock, so an earlier run can no longer change the marker."""
        self.control.restore(left_paused(*self._instance))
        self._marker_owned = True
        try:
            self._listen()
        except ControlRefused as error:
            self.unavailable(error.reason)
        except OSError:
            self.unavailable("control_socket_unavailable")
        else:
            self._thread = threading.Thread(target=self._serve, name="trading-bot-control",
                                            daemon=True)
            self._thread.start()
            self.control.mark_ready()

    def unavailable(self, reason):
        self._close_socket()
        self.control.mark_ready(schema.code(reason))

    def _listen(self):
        if not control_supported():
            raise ControlRefused("control_platform_unsupported")
        if len(os.fsencode(self.path)) > MAX_SOCKET_PATH:
            raise ControlRefused("control_socket_path_too_long")
        try:
            info = os.lstat(self.path)
        except FileNotFoundError:
            pass
        else:
            # Left by a crashed run: this process holds the instance lock now.
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise ControlRefused("control_socket_path_occupied")
            os.unlink(self.path)
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._socket.bind(str(self.path))  # Inside the owner-only runtime directory.
        os.chmod(self.path, 0o600)
        self._socket.listen(4)
        self._socket.settimeout(ACCEPT_TIMEOUT)

    def _close_socket(self):
        listening, self._socket = self._socket, None
        if listening is None:
            return
        listening.close()
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def close(self):
        """Stop serving and remove the socket, while the instance lock is still held."""
        self._stopping.set()
        self.control.close()
        if self._thread is not None:
            self._thread.join(CLOSE_TIMEOUT)
        self._close_socket()
        self._sync_marker()
        with self._marker_lock:
            # A serving thread that outlived the join must not touch the next run's marker.
            self._marker_owned = False

    # --- serving thread -----------------------------------------------------------

    def _serve(self):
        listening = self._socket
        while not self._stopping.is_set():
            self._sync_marker()
            try:
                connection, _ = listening.accept()
            except TimeoutError:
                continue
            except OSError:
                if not self._stopping.is_set():
                    self.control.mark_ready("control_socket_unavailable")
                    _LOGGER.warning("Remote control unavailable reason=control_socket_unavailable: "
                                    "trading keeps its current state; stop it locally if needed")
                return
            with connection:
                try:
                    self._answer(connection)
                except Exception as error:  # One bad connection never ends the service.
                    _LOGGER.debug("Control connection failed error=%s", type(error).__name__)

    def _answer(self, connection):
        deadline = _monotonic() + CONNECTION_TIMEOUT
        if not _same_user(connection):
            _LOGGER.warning("Remote control refused reason=peer_not_owner")
            return
        line = _receive(connection, deadline)
        if not line:
            return
        try:
            reply = self._reply(_decode(line))
        except ControlRefused as error:
            reply = {"state": REJECTED, "reason": error.reason}
        connection.settimeout(max(0.1, deadline - _monotonic()))
        connection.sendall(json.dumps({"version": PROTOCOL_VERSION, **reply}).encode() + b"\n")

    def _reply(self, message) -> dict:
        if type(message.get("version")) is not int or message["version"] != PROTOCOL_VERSION:
            raise ControlRefused("unsupported_control_version")
        if message.get("op") == "result" and set(message) == _RESULT_KEYS:
            if not valid_request_id(message["request_id"]) or not valid_run_id(message["run_id"]):
                raise ControlRefused("invalid_request")
            if message["run_id"] != self.control.run_id:
                # This run cannot know what became of another run's request.
                return {"state": UNCERTAIN, "reason": "run_replaced"}
            return {**self.control.result(message["request_id"]),
                    "persisted": self.control.persisted}
        if message.get("op") != "submit" or set(message) != _SUBMIT_KEYS:
            raise ControlRefused("invalid_request")
        request = ActionRequest(**{key: message[key] for key in _SUBMIT_KEYS - {"version", "op"}})
        if request.action == PAUSE and request.run_id == self.control.run_id:
            with self._marker_lock:
                self._mark(True)  # Before the pause, so that a crash in between stays paused.
        return self.control.submit(request)

    # --- paused marker ------------------------------------------------------------

    def _sync_marker(self):
        with self._marker_lock:
            wanted = self.control.pause_wanted()
            if wanted != self.control.persisted:
                self._mark(wanted)

    def _mark(self, paused):
        if not self._marker_owned:
            return
        try:
            if paused:
                os.close(_private_file(self._marker))
            else:
                try:
                    os.unlink(self._marker)
                except FileNotFoundError:
                    pass
            self.control.persisted = paused
            self._marker_failed = False
        except (OSError, StoreUnavailable):
            if not self._marker_failed:
                self._marker_failed = True
                _LOGGER.warning("Remote control could not record the paused state for a "
                                "restart: check the runtime directory before restarting")


class _TransportFailure(Exception):
    def __init__(self, *, sent):
        self.sent = sent  # Whether the request may have reached the server.
        super().__init__("control_transport_failure")


class ControlClient:
    """Submit one action to one run and wait, bounded, for the actual transition.

    ``execute`` never retries a submission. Lost answers are resolved by reading the
    request's state, its audit event or the stored end of the run; otherwise the result is
    ``uncertain``. After a submission may have arrived, ``rejected`` needs such evidence.
    """

    def __init__(self, reader, *, wait=DEFAULT_WAIT, poll=DEFAULT_POLL, monotonic=_monotonic,
                 sleep=_sleep):
        self.reader = reader
        self.wait = wait
        self.poll = poll
        self._monotonic = monotonic
        self._sleep = sleep

    def _exchange(self, instance_id, message) -> dict:
        path = socket_path(self.reader.runtime_dir, CONTROL_ENVIRONMENT, instance_id)
        sent = False
        try:
            info = os.lstat(path)
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise _TransportFailure(sent=False)
            deadline = _monotonic() + CONNECTION_TIMEOUT
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(CONNECTION_TIMEOUT)
                connection.connect(str(path))
                if not _same_user(connection):
                    raise _TransportFailure(sent=False)
                sent = True
                connection.sendall(json.dumps({"version": PROTOCOL_VERSION, **message}).encode()
                                   + b"\n")
                reply = _decode(_receive(connection, deadline))
        except (OSError, ControlRefused):
            raise _TransportFailure(sent=sent) from None
        if (reply.get("version") != PROTOCOL_VERSION
                or reply.get("state") not in (ACCEPTED, COMPLETED, REJECTED, UNCERTAIN)):
            raise _TransportFailure(sent=True)
        return reply

    def _status(self, instance_id):
        return self.reader.status(CONTROL_ENVIRONMENT, instance_id)

    def _unavailable(self, instance_id, run_id) -> str | None:
        """Why this run cannot be controlled now, from its own published record."""
        status = self._status(instance_id)
        if status is None:
            return "instance_not_found"
        if status["instance"]["run_id"] != run_id:
            return "run_mismatch"
        if (status["lifecycle"] in schema.FINISHED
                or self.reader.process(CONTROL_ENVIRONMENT, instance_id) != "running"):
            return "instance_not_running"
        if (status.get("control") or {}).get("enabled") is not True:
            return "control_not_enabled"
        return None

    def execute(self, action, *, environment, instance_id, run_id, request_id, source) -> dict:
        """``{"state", "reason", "persisted", "exposure"}``; see ``control`` for the states."""
        if environment != CONTROL_ENVIRONMENT:
            return self._outcome(REJECTED, "control_demo_only")
        try:
            request = ActionRequest(action=action, environment=environment,
                                    instance_id=instance_id, run_id=run_id, request_id=request_id,
                                    issued_at=self._monotonic(), source=source)
        except ControlRefused as error:
            return self._outcome(REJECTED, error.reason)
        if not control_supported():
            return self._outcome(REJECTED, "control_platform_unsupported")
        try:
            reason = self._unavailable(instance_id, run_id)
        except StoreUnavailable as error:
            reason = error.reason
        if reason is not None:
            return self._outcome(REJECTED, reason)
        reply = None
        try:
            reply = self._exchange(instance_id, {"op": "submit", **vars(request)})
        except _TransportFailure as failure:
            if not failure.sent:
                return self._outcome(REJECTED, "control_unavailable")
        if reply is not None and reply["state"] == REJECTED:
            return self._outcome(REJECTED, reply.get("reason"), request)
        return self._await(request,
                           acknowledged=reply is not None and reply["state"] == ACCEPTED)

    def _await(self, request, *, acknowledged) -> dict:
        deadline = self._monotonic() + self.wait
        while True:
            ended = self._ended(request)
            if ended is not None:
                return ended
            if request.action != STOP or not acknowledged:
                try:
                    reply = self._exchange(request.instance_id, {
                        "op": "result", "run_id": request.run_id,
                        "request_id": request.request_id})
                except _TransportFailure:
                    pass
                else:
                    acknowledged = acknowledged or reply["state"] == ACCEPTED
                    if reply["state"] == UNCERTAIN:
                        return self._recorded(request, reply.get("reason"))
                    if reply["state"] != ACCEPTED:
                        return self._outcome(reply["state"], reply.get("reason"), request,
                                             persisted=reply.get("persisted") is True)
            if self._monotonic() >= deadline:
                return (self._outcome(ACCEPTED, "not_confirmed_yet", request) if acknowledged
                        else self._outcome(UNCERTAIN, "control_response_missing", request))
            self._sleep(self.poll)

    def _ended(self, request) -> dict | None:
        """The outcome once the run ended, as the run itself recorded it."""
        try:
            status = self._status(request.instance_id)
            process = self.reader.process(CONTROL_ENVIRONMENT, request.instance_id)
            if status is not None and status["lifecycle"] not in schema.FINISHED \
                    and process == "not_running":
                # The end may have been recorded between the two reads.
                status = self._status(request.instance_id)
        except StoreUnavailable:
            return None
        if status is None or status["instance"]["run_id"] != request.run_id:
            return self._recorded(request, "run_replaced")
        if status["lifecycle"] in schema.FINISHED:
            if request.action == STOP:
                return self._outcome(COMPLETED, status.get("halt_reason"), request)
            return self._recorded(request, "run_ended")
        if process == "not_running":
            return self._recorded(request, "process_exited_without_record")
        return None

    def _recorded(self, request, otherwise) -> dict:
        """The one outcome in the run's own audit events for exactly this request, or
        ``uncertain`` with ``otherwise``. A refused submission is no outcome."""
        try:
            events = self.reader.events(CONTROL_ENVIRONMENT, request.instance_id,
                                        limit=DEFAULT_MAX_EVENTS)
        except StoreUnavailable:
            events = []
        outcomes = [event for event in events
                    if event["type"] in ("control.completed", "control.rejected")
                    and event["run_id"] == request.run_id
                    and event["fields"].get("request") == request.request_id
                    and event["fields"].get("action") == request.action]
        if len(outcomes) != 1:
            return self._outcome(UNCERTAIN, otherwise, request)
        reason = outcomes[0]["fields"].get("reason")
        if outcomes[0]["type"] == "control.rejected":
            return self._outcome(REJECTED, reason, request)
        return self._outcome(COMPLETED, None, request, persisted=reason != PAUSE_NOT_RECORDED)

    def _outcome(self, state, reason=None, request=None, *, persisted=None) -> dict:
        exposure = None
        if request is not None:
            try:
                status = self._status(request.instance_id)
            except StoreUnavailable:
                status = None
            if status is not None and status["instance"]["run_id"] == request.run_id:
                exposure = schema.exposure(status)
        return {"state": state, "reason": None if reason is None else schema.code(reason),
                "persisted": persisted, "exposure": exposure}
