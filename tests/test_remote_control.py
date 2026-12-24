"""DEMO process control (issue #39): pause, resume and stop.

Offline only: the real execution engine against the fake DEMO broker, real owner-only
Unix sockets in temporary runtime directories, and the Discord layer with synthetic IDs
and no Discord connection. No credentials, broker, LIVE access or orders.
"""

import asyncio
from dataclasses import replace
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
from time import monotonic, sleep  # Bound at import: the engine tests patch time.*.
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import isolated_state  # noqa: F401 (temporary default management store)

from trading_bot.api.network_errors import TradingUnavailable
from trading_bot.config.paths import ROOT
from trading_bot.config.trading_config import check_execution_arguments
from trading_bot.discord_monitor import access, config as dconfig
from trading_bot.discord_monitor.access import Caller
from trading_bot.discord_monitor.control import CONFIRM_TTL, Controls
from trading_bot.discord_monitor.notifications import classify
from trading_bot.discord_monitor.service import DiscordService
from trading_bot.execution.single_position import (
    BUY, FLAT, HOLD, SELL, STOP_AND_REVERSE, ExecutionHalted, SinglePositionExecution)
from trading_bot.management import control as control_module, control_socket, schema
from trading_bot.management.control import (
    ACCEPTED, COMPLETED, PAUSE, REJECTED, RESUME, STOP, UNCERTAIN, ActionRequest,
    ControlRefused, ProcessControl)
from trading_bot.management.control_socket import (
    ControlClient, ControlServer, control_supported, left_paused, paused_path, socket_path)
from trading_bot.management.interface import ContractError, ControlRequest, ManagementInterface
from trading_bot.management.monitor import monitor_for
from trading_bot.management.store import ManagementReader, ManagementStore
from trading_bot.tools import check_offline
from trading_bot.utils.scheduler import wait_seconds

import test_discord_monitor as discord_fixtures
from test_discord_monitor import CONTROL, GUILD, OTHER_CHANNEL, STRANGER, USER, config_text, text_of
from test_management import INSTANCE, status_body
from test_single_position_execution import BOUNDARY, STEP, Broker, Harness, arguments

HAS_DISCORD = importlib.util.find_spec("discord") is not None
RUN = "run-1"
CONTROLLER = Caller(USER, GUILD, CONTROL)


def request(action=PAUSE, *, run_id=RUN, request_id=None, issued_at=None, environment="demo",
            instance_id=INSTANCE):
    return ActionRequest(action=action, environment=environment, instance_id=instance_id,
                         run_id=run_id, request_id=request_id or secrets.token_hex(16),
                         issued_at=monotonic() if issued_at is None else issued_at, source="test")


def shared(**options):
    return ProcessControl(environment="demo", instance_id=INSTANCE, run_id=RUN, **options)


class ProcessControlTests(unittest.TestCase):
    """Request validation and states, without an engine or a socket."""

    def setUp(self):
        self.events = []
        self.control = shared(record=lambda kind, fields: self.events.append((kind, fields)))

    def reason(self, item):
        return self.control.submit(item)["reason"]

    def test_accepted_is_not_completed_until_the_engine_reports_it(self):
        item = request()
        self.assertEqual(self.control.submit(item)["state"], ACCEPTED)
        self.assertFalse(self.control.paused)
        self.assertEqual(self.control.result(item.request_id)["state"], ACCEPTED)
        self.assertIs(self.control.take(), item)
        self.assertEqual(self.control.result(item.request_id)["state"], ACCEPTED)
        self.assertTrue(self.control.complete(item))
        self.assertTrue(self.control.paused)
        self.assertEqual(self.control.result(item.request_id)["state"], COMPLETED)
        self.assertEqual([kind for kind, _ in self.events], ["control.accepted", "control.completed"])

    def test_wrong_targets_duplicates_and_old_requests_are_refused(self):
        self.assertEqual(self.reason(request(environment="live")), "control_demo_only")
        self.assertEqual(self.reason(request(instance_id="other")), "instance_mismatch")
        self.assertEqual(self.reason(request(run_id="run-0")), "run_mismatch")
        self.assertEqual(self.reason(request(issued_at=monotonic() - 31)), "request_expired")
        self.assertEqual(self.reason(request(issued_at=monotonic() + 60)), "request_expired")
        self.assertEqual(self.reason(request(RESUME)), "not_paused")
        first = request()
        self.assertIsNone(self.reason(first))
        self.assertEqual(self.reason(first), "duplicate_request")
        self.assertEqual(self.control.result(first.request_id)["state"], ACCEPTED)  # Unchanged.
        self.assertEqual(self.reason(request(STOP, issued_at=first.issued_at - 1)),
                         "out_of_order_request")
        self.assertEqual(self.reason(request()), "another_request_in_progress")
        self.control.complete(self.control.take())
        self.assertEqual(self.reason(first), "duplicate_request")  # Performed once only.
        self.assertIsNone(self.control.take())
        self.assertEqual(self.reason(request()), "already_paused")

    def test_a_refused_request_id_cannot_succeed_later(self):
        item = request(RESUME)
        self.assertEqual(self.reason(item), "not_paused")
        self.control.paused = True
        self.assertEqual(self.reason(item), "duplicate_request")
        self.assertIsNone(self.control.take())

    def test_a_resume_that_is_not_taken_in_time_never_happens(self):
        now = [100.0]
        control = shared(paused=True, monotonic=lambda: now[0])
        item = request(RESUME, issued_at=100.0)
        self.assertEqual(control.submit(item)["state"], ACCEPTED)
        now[0] += control_module.RESUME_MAX_WAIT + 1
        self.assertIsNone(control.take())
        self.assertTrue(control.paused)
        self.assertEqual(control.result(item.request_id),
                         {"state": REJECTED, "reason": "request_expired"})

    def test_a_stop_supersedes_outstanding_requests_also_one_being_performed(self):
        control = shared(paused=True)
        resume = request(RESUME)
        control.submit(resume)
        self.assertIs(control.take(), resume)
        stop = request(STOP)
        self.assertEqual(control.submit(stop)["state"], ACCEPTED)
        self.assertFalse(control.complete(resume))
        self.assertTrue(control.paused)  # Never resumed while stopping.
        self.assertIs(control.take(), stop)
        self.assertEqual(control.submit(request())["reason"], "instance_stopping")
        pending = shared()
        pause = request()
        pending.submit(pause)
        pending.submit(request(STOP))
        self.assertEqual(pending.result(pause.request_id)["reason"], "superseded_by_stop")

    def test_closing_rejects_what_was_not_performed(self):
        item = request()
        self.control.submit(item)
        self.control.close()
        self.assertEqual(self.control.result(item.request_id)["reason"], "instance_stopping")
        self.assertIsNone(self.control.take())
        self.assertEqual(self.reason(request()), "instance_stopping")

    def test_remembered_results_and_audit_records_are_bounded_and_sanitized(self):
        for _ in range(control_module.MAX_RESULTS + 20):
            self.control.submit(request(RESUME))
        self.assertEqual(len(self.control._results), control_module.MAX_RESULTS)
        self.assertEqual(self.control.result(secrets.token_hex(16)),
                         {"state": UNCERTAIN, "reason": "unknown_request"})  # Maybe forgotten.
        for kind, fields in self.events:
            self.assertEqual(schema.event_fields(kind, fields), fields)
            self.assertEqual(set(fields), {"action", "source", "request", "reason"})
            self.assertRegex(fields["request"], r"\A[0-9a-f]{32}\Z")
            self.assertEqual(kind, "control.refused")

    def flood(self, control):
        for _ in range(control_module.MAX_RESULTS + 5):
            self.assertEqual(control.submit(request())["state"], REJECTED)

    def test_outstanding_requests_are_never_forgotten(self):
        item = request()
        self.control.submit(item)
        self.flood(self.control)  # While it is pending ...
        self.assertEqual(self.control.result(item.request_id)["state"], ACCEPTED)
        self.assertEqual(self.reason(item), "duplicate_request")
        self.assertIs(self.control.take(), item)
        self.flood(self.control)  # ... and while it is performed.
        self.assertTrue(self.control.complete(item))
        self.assertEqual(self.control.result(item.request_id)["state"], COMPLETED)
        self.assertEqual([fields["request"] for kind, fields in self.events
                          if kind == "control.completed"], [item.request_id])
        self.control.submit(request(RESUME))  # Its result is remembered from its end on.
        self.assertEqual(self.control.result(item.request_id)["state"], COMPLETED)
        stop = request(STOP)
        self.control.submit(stop)
        self.flood(self.control)
        self.assertEqual(self.control.result(stop.request_id)["state"], ACCEPTED)
        self.assertLessEqual(len(self.control._results), control_module.MAX_RESULTS + 3)

    def test_a_refused_submission_never_replaces_an_outcome(self):
        item = request()
        self.control.submit(item)
        self.assertEqual(self.reason(item), "duplicate_request")
        self.control.complete(self.control.take())
        for _ in range(3):
            self.flood(self.control)  # Refusals do not evict an outcome.
        self.assertEqual(self.reason(item), "duplicate_request")
        self.assertEqual(self.control.result(item.request_id)["state"], COMPLETED)
        self.assertEqual([kind for kind, fields in self.events
                          if fields["request"] == item.request_id],
                         ["control.accepted", "control.refused", "control.completed",
                          "control.refused"])

    def forget(self, control):
        """Perform enough later requests to evict every earlier outcome."""
        for _ in range(control_module.MAX_RESULTS + 1):
            self.assertIsNone(control.submit(request(RESUME if control.paused else PAUSE))["reason"])
            control.complete(control.take())

    def test_a_replay_of_a_forgotten_request_is_uncertain_not_rejected(self):
        item = request()
        self.control.submit(item)
        self.control.complete(self.control.take())
        self.forget(self.control)
        self.assertEqual(self.control.submit(item)["state"], REJECTED)  # Never performed again.
        self.assertEqual(self.control.result(item.request_id),
                         {"state": UNCERTAIN, "reason": "unknown_request"})
        self.assertLessEqual(len(self.control._results), 2 * control_module.MAX_RESULTS + 3)

    def test_live_and_malformed_requests_cannot_be_built(self):
        with self.assertRaises(ControlRefused) as caught:
            ProcessControl(environment="live", instance_id=INSTANCE, run_id=RUN)
        self.assertEqual(caught.exception.reason, "control_demo_only")
        good = vars(request())
        for change in ({"action": "close"}, {"action": ["stop"]}, {"environment": None},
                       {"instance_id": "../x"}, {"run_id": "a b"}, {"request_id": "x"},
                       {"issued_at": float("nan")}, {"issued_at": True}, {"source": "A; rm -rf"}):
            with self.subTest(change=change), self.assertRaises(ControlRefused):
                ActionRequest(**{**good, **change})


class RuntimeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runtime = Path(self._tmp.name) / "rt"
        self.reader = ManagementReader(self.runtime)


@unittest.skipUnless(control_supported(), "needs Unix sockets with peer credentials")
class SocketTests(RuntimeCase):
    """The real server and client; ``perform`` stands in for the trading thread."""

    def setUp(self):
        super().setUp()
        self.store = ManagementStore(self.runtime, "demo", INSTANCE).open()
        self.addCleanup(self.store.close)
        self.control = shared()
        self.server = ControlServer(self.runtime, self.control)
        self.server.open()
        self.addCleanup(self.server.close)
        self.assertIsNone(self.control.wait_ready(1))
        self.publish()

    def publish(self, **changes):
        self.store.write(run_id=RUN, status=status_body(**{
            "control": {"enabled": True, "paused": False, "paused_since": None}, **changes}))

    def perform(self, action=None):
        """Take and complete requests like the engine, until cleaned up."""
        done = threading.Event()

        def loop():
            while not done.is_set():
                item = self.control.take()
                if item is not None and item.action != STOP:
                    self.control.complete(item)
                elif item is not None:
                    self.publish(lifecycle="stopped", stop_reason="shutdown_requested",
                                 position={"state": "open", "side": "BUY", "owned_positions": 1},
                                 orders={"pending_entries": 1, "pending_exits": 0,
                                         "outcome_uncertain": False})
                    return
                sleep(0.01)
        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(done.set)

    def execute(self, action, *, wait=5.0, **changes):
        target = {"environment": "demo", "instance_id": INSTANCE, "run_id": RUN,
                  "request_id": secrets.token_hex(16), "source": "test", **changes}
        return ControlClient(self.reader, wait=wait, poll=0.02).execute(action, **target)

    def raw(self, payload):
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(3)
            connection.connect(str(self.server.path))
            try:
                connection.sendall(payload)
                connection.shutdown(socket.SHUT_WR)
                data = connection.recv(8192)
            except (BrokenPipeError, ConnectionResetError):
                return None  # Closed with unread input: refused without an answer.
        return json.loads(data) if data else None

    def test_the_socket_is_private_and_removed_with_the_run(self):
        info = os.lstat(self.server.path)
        self.assertTrue(stat.S_ISSOCK(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(self.server.path.parent).st_mode), 0o700)
        self.server.close()
        self.assertFalse(os.path.lexists(self.server.path))
        self.assertEqual(self.execute(PAUSE)["reason"], "control_unavailable")

    def test_pause_resume_and_stop_report_the_actual_transition(self):
        self.perform()
        paused = self.execute(PAUSE)
        self.assertEqual((paused["state"], paused["persisted"]), (COMPLETED, True))
        self.assertTrue(left_paused(self.runtime, "demo", INSTANCE))
        self.assertEqual(self.execute(RESUME)["state"], COMPLETED)
        stopped = self.execute(STOP)
        self.assertEqual(stopped["state"], COMPLETED)
        self.assertEqual(stopped["exposure"], {
            "owned_positions": 1, "unowned_positions": None, "pending_orders": 1,
            "outcome_uncertain": False, "unresolved": True})
        self.server.close()
        self.assertFalse(left_paused(self.runtime, "demo", INSTANCE))

    def test_a_transition_that_is_not_acknowledged_is_never_reported_as_done(self):
        waiting = self.execute(PAUSE, wait=0.1)
        self.assertEqual((waiting["state"], waiting["reason"]), (ACCEPTED, "not_confirmed_yet"))
        self.assertEqual(self.execute(STOP, wait=0.1)["state"], ACCEPTED)

    def test_lost_answers_are_resolved_by_reading_never_by_resubmitting(self):
        self.perform()
        exchange, submits = ControlClient._exchange, []

        def lossy(client, instance_id, message):
            reply = exchange(client, instance_id, message)
            if message["op"] == "submit":
                submits.append(message["request_id"])
                raise control_socket._TransportFailure(sent=True)
            return reply

        with patch.object(ControlClient, "_exchange", lossy):
            self.assertEqual(self.execute(PAUSE)["state"], COMPLETED)
        self.assertEqual(len(submits), 1)

        def silent(client, instance_id, message):
            raise control_socket._TransportFailure(sent=True)

        with patch.object(ControlClient, "_exchange", silent):
            unknown = self.execute(RESUME, wait=0.1)
        self.assertEqual((unknown["state"], unknown["reason"]),
                         (UNCERTAIN, "control_response_missing"))

    def audit(self, *entries):
        self.store.write(run_id=RUN, events=[
            {"type": kind, "seq": number, "at": schema.iso(schema.utc_now()), "fields": fields}
            for number, (kind, fields) in enumerate(entries, 1)])

    def test_a_forgotten_outcome_is_read_from_the_audit_events_or_uncertain(self):
        submitted = {"version": 1, "state": ACCEPTED, "reason": None}
        exchange = ControlClient._exchange

        def forgotten(client, instance_id, message):
            # Performed and forgotten before the first poll, or never received.
            return submitted if message["op"] == "submit" else exchange(client, instance_id, message)

        def execute(request_id):
            with patch.object(ControlClient, "_exchange", forgotten):
                outcome = self.execute(PAUSE, request_id=request_id)
            return outcome["state"], outcome["reason"], outcome["persisted"]

        self.assertEqual(execute("a" * 32), (UNCERTAIN, "unknown_request", None))
        fields = {"action": "pause", "source": "test"}
        same_prefix = "a" * 8 + "0" * 24
        self.audit(("control.completed", {**fields, "request": "b" * 32}),
                   ("control.completed", {**fields, "request": "c" * 32,
                                          "reason": "pause_not_recorded"}),
                   ("control.rejected", {**fields, "request": "d" * 32,
                                         "reason": "superseded_by_stop"}),
                   ("control.completed", {**fields, "request": same_prefix}),
                   ("control.refused", {**fields, "request": "e" * 32, "reason": "already_paused"}),
                   ("control.completed", {**fields, "request": "f" * 32}),
                   ("control.rejected", {**fields, "request": "f" * 32, "reason": "safety_halt"}))
        self.assertEqual(execute("a" * 32), (UNCERTAIN, "unknown_request", None))
        self.assertEqual(execute("b" * 32), (COMPLETED, None, True))
        self.assertEqual(execute("c" * 32), (COMPLETED, None, False))
        self.assertEqual(execute("d" * 32), (REJECTED, "superseded_by_stop", None))
        # A refused submission or contradictory events do not establish an outcome.
        self.assertEqual(execute("e" * 32), (UNCERTAIN, "unknown_request", None))
        self.assertEqual(execute("f" * 32), (UNCERTAIN, "unknown_request", None))
        # Another run that answers cannot say what became of the request either.
        self.control.run_id = "run-2"
        self.assertEqual(execute("a" * 32), (UNCERTAIN, "run_replaced", None))
        self.assertEqual(execute("b" * 32), (COMPLETED, None, True))
        # Nor does the end of the run prove that a pause was not performed.
        self.publish(lifecycle="stopped", stop_reason="cycles_complete")
        with patch.object(ControlClient, "_unavailable", return_value=None):
            self.assertEqual(execute("a" * 32), (UNCERTAIN, "run_ended", None))
            self.assertEqual(execute("b" * 32), (COMPLETED, None, True))

    def test_a_rejected_duplicate_never_hides_the_outcome_of_the_original(self):
        """Accepted, duplicate refused while pending, completed, evicted, then polled."""
        recorded = []
        self.control._record = lambda kind, fields: recorded.append((kind, fields))
        exchange, original = ControlClient._exchange, secrets.token_hex(16)

        def meanwhile(client, instance_id, message):
            reply = exchange(client, instance_id, message)
            if message["op"] == "submit":
                self.assertEqual(reply["state"], ACCEPTED)
                again = exchange(client, instance_id, message)
                self.assertEqual((again["state"], again["reason"]), (REJECTED, "duplicate_request"))
                self.control.complete(self.control.take())
                ProcessControlTests.forget(self, self.control)
                again = exchange(client, instance_id, message)  # Also after the eviction.
                self.assertEqual(again["state"], REJECTED)
                self.audit(*recorded)
            return reply

        with patch.object(ControlClient, "_exchange", meanwhile):
            outcome = self.execute(PAUSE, request_id=original)
        self.assertEqual((outcome["state"], outcome["reason"], outcome["persisted"]),
                         (COMPLETED, None, True))
        self.assertEqual([kind for kind, fields in recorded if fields["request"] == original],
                         ["control.accepted", "control.refused", "control.completed",
                          "control.refused"])

    def test_a_pause_that_cannot_be_recorded_is_reported_and_retried(self):
        events = []
        self.control._record = lambda kind, fields: events.append((kind, fields.get("reason")))
        self.perform()
        with patch.object(control_socket, "_private_file", side_effect=OSError), \
                self.assertLogs("trading_bot.management.control_socket", level="WARNING"):
            paused = self.execute(PAUSE)
        self.assertEqual((paused["state"], paused["persisted"]), (COMPLETED, False))
        self.assertIn(("control.completed", "pause_not_recorded"), events)
        deadline = monotonic() + 3
        while not left_paused(self.runtime, "demo", INSTANCE) and monotonic() < deadline:
            sleep(0.02)
        self.assertTrue(left_paused(self.runtime, "demo", INSTANCE))

    def test_a_closed_server_never_touches_the_marker_of_the_next_run(self):
        self.server.close()
        late = {"version": 1, "op": "submit", **vars(request())}
        self.assertEqual(self.server._reply(late)["reason"], "instance_stopping")
        self.assertFalse(left_paused(self.runtime, "demo", INSTANCE))
        paused_path(self.runtime, "demo", INSTANCE).touch()  # The next run was paused.
        self.control.persisted = True
        self.server._sync_marker()
        self.assertTrue(left_paused(self.runtime, "demo", INSTANCE))

    def test_a_process_that_dies_is_uncertain_not_stopped(self):
        self.server.close()

        def submitted(client, instance_id, message):
            self.store._lock.release()  # The process is gone without recording its end.
            return {"version": 1, "state": ACCEPTED, "reason": None}

        with patch.object(ControlClient, "_exchange", submitted):
            outcome = self.execute(STOP)
        self.assertEqual((outcome["state"], outcome["reason"]),
                         (UNCERTAIN, "process_exited_without_record"))

    def test_targets_that_cannot_be_controlled_are_refused_before_sending(self):
        with patch.object(ControlClient, "_exchange", side_effect=AssertionError("sent")):
            self.assertEqual(self.execute(STOP, environment="live")["reason"], "control_demo_only")
            self.assertEqual(self.execute(STOP, run_id="run-0")["reason"], "run_mismatch")
            self.assertEqual(self.execute(STOP, instance_id="none")["reason"], "instance_not_found")
            self.publish(control={"enabled": False, "paused": False, "paused_since": None})
            self.assertEqual(self.execute(STOP)["reason"], "control_not_enabled")
            self.publish(lifecycle="stopped")
            self.assertEqual(self.execute(STOP)["reason"], "instance_not_running")

    def test_malformed_and_foreign_connections_are_refused_and_do_not_end_the_service(self):
        message = {"version": 1, "op": "submit", **vars(request(STOP))}
        cases = ((b"not json\n", "invalid_request"), (b"[" * 4000 + b"\n", "invalid_request"),
                 (b"[]\n", "invalid_request"), (b"{}\n", "unsupported_control_version"))
        for payload, reason in cases:
            self.assertEqual(self.raw(payload)["reason"], reason)
        for change, reason in (({"version": 2}, "unsupported_control_version"),
                               ({"environment": "live"}, "control_demo_only"),
                               ({"instance_id": "other"}, "instance_mismatch"),
                               ({"run_id": "run-0"}, "run_mismatch"),
                               ({"action": "start"}, "unknown_control_action"),
                               ({"action": "close_position"}, "unknown_control_action"),
                               ({"argv": ["--REAL"]}, "invalid_request"),
                               ({"pid": 1}, "invalid_request"), ({"op": "exec"}, "invalid_request")):
            with self.subTest(change=change):
                item = {**message, "request_id": secrets.token_hex(16), **change}
                self.assertEqual(self.raw(json.dumps(item).encode() + b"\n")["reason"], reason)
        self.assertIsNone(self.raw(b"x" * 5000 + b"\n"))  # Too long: no answer.
        self.assertIsNone(self.raw(b""))
        with patch.object(control_socket, "_same_user", return_value=False), \
                self.assertLogs("trading_bot.management.control_socket", level="WARNING") as logs:
            self.assertIsNone(self.raw(json.dumps(message).encode() + b"\n"))
        self.assertIn("peer_not_owner", logs.output[0])
        self.assertIsNone(self.control.take())  # Nothing above reached the engine.
        self.assertEqual(self.raw(json.dumps(message).encode() + b"\n")["state"], ACCEPTED)

    def test_a_silent_client_blocks_the_service_only_briefly(self):
        with patch.object(control_socket, "CONNECTION_TIMEOUT", 0.1), \
                socket.socket(socket.AF_UNIX) as silent:
            silent.connect(str(self.server.path))
            sleep(0.3)
        self.perform()
        self.assertEqual(self.execute(PAUSE)["state"], COMPLETED)

    def test_a_socket_left_by_a_crash_is_replaced_but_nothing_else_is(self):
        self.server.close()
        with socket.socket(socket.AF_UNIX) as crashed:
            crashed.bind(str(self.server.path))
        control = shared()
        replacement = ControlServer(self.runtime, control)
        replacement.open()
        self.addCleanup(replacement.close)
        self.assertIsNone(control.wait_ready(1))
        replacement.close()
        self.server.path.write_text("not a socket")
        occupied = shared()
        ControlServer(self.runtime, occupied).open()
        self.assertEqual(occupied.wait_ready(1), "control_socket_path_occupied")
        self.assertEqual(self.server.path.read_text(), "not a socket")

    def test_unusable_paths_and_platforms_are_reported(self):
        control = shared()
        server = ControlServer(self.runtime / ("d" * 90), control)
        server.open()
        self.assertEqual(control.wait_ready(1), "control_socket_path_too_long")
        control = shared()
        with patch.object(control_socket, "control_supported", return_value=False):
            ControlServer(self.runtime, control).open()
            self.assertEqual(self.execute(PAUSE)["reason"], "control_platform_unsupported")
        self.assertEqual(control.wait_ready(1), "control_platform_unsupported")


@unittest.skipUnless(control_supported(), "needs Unix sockets with peer credentials")
class EngineTests(RuntimeCase):
    """The real engine; requests are submitted at exact points of its cycle."""

    def harness(self, signals, *, reversal=None, **options):
        case = self

        class Controlled(Harness):
            def build(self, *extra):
                execution = super().build("--remote-control", "--management-dir",
                                          str(case.runtime), *extra)
                if reversal is not None:
                    execution.strategy = replace(execution.strategy, reversal=reversal)
                return execution

        self.sent = []
        return Controlled(self, signals, **options)

    def send(self, run, action):
        control = run.execution.control
        item = request(action, run_id=control.run_id)
        outcome = control.submit(item)
        self.sent.append((control, item))
        return outcome

    def result(self, index=-1):
        control, item = self.sent[index]
        return control.result(item.request_id)

    def at(self, **actions):
        """``on_boundary`` hook: submit an action when boundary ``b<index>`` is reached."""
        def hook(run, index):
            if f"b{index}" in actions:
                self.assertEqual(self.send(run, actions[f"b{index}"])["state"], ACCEPTED)
        return hook

    def recorded(self):
        return self.reader.status("demo", INSTANCE), self.reader.events("demo", INSTANCE, limit=500)

    def test_no_order_while_paused_and_resume_uses_only_a_later_boundary(self):
        run = self.harness([BUY, HOLD], boundaries=[BOUNDARY + i * STEP for i in range(6)],
                           on_boundary=self.at(b0=PAUSE, b3=RESUME))
        run.run()
        # Boundaries 0-2 are paused and 3 was reached before the resume: none is evaluated.
        self.assertEqual(run.decisions, 2)
        self.assertEqual(run.orders, [("open", BUY)])  # At boundary 4.
        signals = [entry["fields"]["boundary"] for entry in self.recorded()[1]
                   if entry["type"] == "signal.changed"]
        self.assertEqual(signals[0], schema.iso(BOUNDARY + 4 * STEP))
        self.assertEqual([self.result(i)["state"] for i in range(2)], [COMPLETED, COMPLETED])
        self.assertGreaterEqual(run.broker.calls.count("prepare_trading_cycle"), 4)

    def test_a_pause_blocks_strategy_exits_and_keeps_the_position(self):
        run = self.harness([BUY, FLAT, FLAT], on_boundary=self.at(b1=PAUSE))
        run.run()
        self.assertEqual(run.orders, [("open", BUY)])
        self.assertEqual(len(run.broker.positions), 1)
        status, events = self.recorded()
        self.assertEqual((status["control"]["paused"], status["position"]["owned_positions"]), (True, 1))
        kinds = [entry["type"] for entry in events]
        self.assertLess(kinds.index("control.accepted"), kinds.index("control.completed"))

    def test_a_pause_during_the_evaluation_sends_no_order(self):
        run = self.harness([BUY, BUY], signal_hook=lambda run: self.send(run, PAUSE))
        run.run()
        self.assertEqual((run.decisions, run.orders), (1, []))
        self.assertEqual(self.result()["state"], COMPLETED)

    def test_a_pause_during_an_order_request_leaves_the_order_tracked(self):
        broker = Broker(None)
        states = []

        def hook(name):
            if name == "open":
                broker.lag = True
                self.send(run, PAUSE)
                states.append(self.result()["state"])
        broker.hook = hook

        def later(run, index):
            if index == 1:
                states.append((self.result()["state"], run.execution.status()["phase"]))
            if index == 2:
                broker.release()

        run = self.harness([BUY, SELL, SELL, SELL], broker=broker, on_boundary=later)
        run.run()
        # Not interrupted, recorded as pending, then confirmed and owned while paused.
        self.assertEqual(states, [ACCEPTED, (COMPLETED, "entry_pending")])
        self.assertEqual(run.orders, [("open", BUY)])
        self.assertEqual(run.execution.status()["owned_positions"], 1)
        self.assertEqual(run.execution.status()["pending_entries"], 0)
        self.assertIn("Order confirmed operation=open", run.output)

    def test_an_overdue_confirmation_still_stops_trading_while_paused(self):
        broker = Broker(None)
        broker.lag = True
        run = self.harness([BUY] + [HOLD] * 9, broker=broker, on_boundary=self.at(b1=PAUSE))
        stopped = run.run(expect=TradingUnavailable)
        self.assertEqual(stopped.reason, "order_confirmation_unresolved")
        self.assertEqual(run.orders, [("open", BUY)])
        self.assertTrue(self.recorded()[0]["orders"]["outcome_uncertain"])

    def test_resume_is_refused_while_an_order_is_pending(self):
        broker = Broker(None)
        broker.lag = True
        run = self.harness([BUY, SELL, SELL, SELL], broker=broker,
                           on_boundary=self.at(b1=PAUSE, b2=RESUME))
        run.run()
        self.assertEqual(self.result(), {"state": REJECTED, "reason": "orders_pending_confirmation"})
        self.assertTrue(run.execution.control.paused)
        self.assertEqual(run.orders, [("open", BUY)])

    def test_resume_stays_paused_when_the_session_cannot_be_verified(self):
        broker = Broker(None)

        def hook(run, index):
            self.at(b0=PAUSE, b1=RESUME)(run, index)
            if index == 1:
                broker.unavailable = "network_unavailable"

        run = self.harness([BUY] * 4, broker=broker, on_boundary=hook)
        with patch("trading_bot.utils.network_recovery.is_transient", return_value=True):
            run.run()
        self.assertEqual(self.result(), {"state": REJECTED, "reason": "revalidation_failed"})
        self.assertEqual((broker.recoveries, run.orders), (1, []))
        self.assertTrue(run.execution.control.paused)  # Recovery never resumes a user pause.
        self.assertIn("trading stays PAUSED by the user", run.output)

    def test_a_halted_run_cannot_be_resumed(self):
        broker = Broker(None)
        broker.mutation_error = RuntimeError("lost")
        run = self.harness([BUY, BUY], broker=broker)
        self.assertEqual(run.run(expect=ExecutionHalted).reason, "order_outcome_uncertain")
        outcome = self.send(run, RESUME)
        self.assertEqual((outcome["state"], outcome["reason"]), (REJECTED, "instance_stopping"))
        # Also when the trading thread itself is asked to resume after a halt.
        run.execution.control = shared(paused=True)
        item = request(RESUME)
        run.execution.control.submit(item)
        run.execution._control_tick()
        self.assertEqual(run.execution.control.result(item.request_id)["reason"], "safety_halt")
        self.assertTrue(run.execution.control.paused)

    def test_a_pause_between_the_close_and_the_entry_of_a_reversal_stays_flat(self):
        broker = Broker(None)
        broker.hook = lambda name: name == "close" and self.send(run, PAUSE)
        run = self.harness([BUY, SELL, SELL], broker=broker, reversal=STOP_AND_REVERSE)
        run.run()
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
        self.assertEqual((broker.positions, self.result()["state"]), ([], COMPLETED))
        self.assertEqual(run.execution.status()["pending_exits"], 0)

    def test_stop_is_the_graceful_shutdown_and_closes_nothing(self):
        broker = Broker(None)
        broker.add("manual-1")
        run = self.harness([FLAT, BUY, BUY], broker=broker, on_boundary=self.at(b1=STOP))
        stopped = run.run(expect=SystemExit)
        self.assertEqual((stopped.code, run.orders), (143, []))  # As SIGTERM.
        self.assertEqual(len(broker.positions), 1)
        self.assertIn("Shutdown complete", run.output)
        status, events = self.recorded()
        self.assertEqual((status["lifecycle"], status["stop_reason"]), ("stopped", "shutdown_requested"))
        self.assertIn("control.accepted", [entry["type"] for entry in events])
        self.assertFalse(socket_path(self.runtime, "demo", INSTANCE).exists())

    def test_a_stop_during_an_order_request_surfaces_the_pending_order(self):
        broker = Broker(None)

        def hook(name):
            if name == "open":
                broker.lag = True
                self.send(run, STOP)
        broker.hook = hook
        run = self.harness([BUY, BUY], broker=broker)
        self.assertEqual(run.run(expect=SystemExit).code, 143)
        self.assertEqual(run.orders, [("open", BUY)])
        self.assertIn("1 acknowledged order(s) are not yet confirmed", run.output)
        exposure = schema.exposure(self.recorded()[0])
        self.assertEqual((exposure["pending_orders"], exposure["unresolved"]), (1, True))

    def outage(self, during, signals=(BUY, BUY, BUY)):
        """Run with one outage at boundary 0; ``during(run)`` acts on its first wait."""
        broker = Broker(None)
        run = self.harness(list(signals), broker=broker)
        advance, acted = run.clock.advance, []

        def sleeping(seconds):
            if not acted and run.execution.supervisor.outages:
                acted.append(run.clock.mono)
                during(run)
            advance(seconds)

        run.clock.advance = sleeping
        broker.unavailable = "network_unavailable"
        return run

    def test_control_during_a_network_outage(self):
        with patch("trading_bot.utils.network_recovery.is_transient", return_value=True):
            run = self.outage(lambda run: self.send(run, PAUSE))
            run.run()
            self.assertEqual((run.broker.recoveries, run.orders), (1, []))
            self.assertTrue(run.execution.control.paused)
            # Restarted while paused: a resume during the outage is refused.
            run = self.outage(lambda run: self.send(run, RESUME))
            run.run()
            self.assertEqual(self.result()["reason"], "network_recovery_in_progress")
            self.assertEqual(run.orders, [])
            started = []
            run = self.outage(lambda run: (started.append(run.clock.mono), self.send(run, STOP)))
            self.assertEqual(run.run(expect=SystemExit).code, 143)
            self.assertLessEqual(run.clock.mono - started[0], 2.0)  # Not the 60 s probe interval.
            self.assertEqual(run.broker.recoveries, 0)

    def test_waits_take_requests_within_a_second_and_keep_the_confirmation_cadence(self):
        run = self.harness([HOLD])
        run.run()
        execution, clock = run.execution, run.clock
        control = execution.control = shared()
        execution.pending._monotonic = lambda: clock.mono
        execution.pending.entries = [{"operation": "open", "reference": "ref", "since": clock.mono,
                                      "announced": True, "direction": BUY, "size": 100}]
        run.broker.calls.clear()
        taken, start = [], clock.mono

        def advance(seconds):
            clock.advance(seconds)
            if clock.mono - start >= 30 and not control._results:
                control.submit(request())
            if control.paused and not taken:
                taken.append(clock.mono - start)

        with patch("time.monotonic", side_effect=lambda: clock.mono):
            wait_seconds(60, poll=execution._controlled_poll(), sleep=advance)
        # Every 10 s as without remote control, before and after the pause.
        self.assertEqual(run.broker.calls.count("getPositionOrderConfirmation"), 6)
        self.assertLessEqual(taken[0], 32)
        self.assertEqual(len(execution.pending), 1)  # Still tracked.

    def test_a_restart_never_resumes_a_paused_instance(self):
        self.harness([BUY, BUY], on_boundary=self.at(b0=PAUSE)).run()
        self.assertTrue(left_paused(self.runtime, "demo", INSTANCE))
        run = self.harness([BUY, BUY, BUY], boundaries=[BOUNDARY + i * STEP for i in range(4)],
                           on_boundary=self.at(b2=RESUME))
        run.run()
        self.assertIn("Trading starts PAUSED", run.output)
        self.assertEqual((run.decisions, run.orders), (1, [("open", BUY)]))  # Boundary 3 only.
        self.assertFalse(left_paused(self.runtime, "demo", INSTANCE))

    def test_a_restart_restores_the_state_the_previous_run_left_under_the_lock(self):
        """The next run is constructed while the previous one still runs and changes its state."""
        def overlap(action):
            following = self.harness([HOLD] * 2)
            built = []

            def hook(run, index):
                if index == 0:
                    built.append(following.build())  # Before the state changes.
                    self.assertEqual(self.send(run, action)["state"], ACCEPTED)
            self.harness([HOLD] * 3, on_boundary=hook).run()
            following.build = lambda *extra: built[0]
            following.run()
            return following

        paused = overlap(PAUSE)
        self.assertIn("Trading starts PAUSED", paused.output)
        self.assertEqual(paused.decisions, 0)
        self.assertIs(self.recorded()[0]["control"]["paused"], True)
        resumed = overlap(RESUME)  # The reverse: the previous run was paused at first.
        self.assertNotIn("Trading starts PAUSED", resumed.output)
        self.assertEqual(resumed.decisions, 2)

    def test_a_run_that_cannot_be_controlled_does_not_start(self):
        holder = ManagementStore(self.runtime, "demo", INSTANCE).open()
        run = self.harness([BUY])
        stopped = run.run(expect=SystemExit)
        self.assertIn("remote_control_unavailable: instance_in_use", str(stopped))
        self.assertEqual((run.connects, run.orders), ([], []))
        holder.close()
        with patch("trading_bot.management.monitor.ControlServer", side_effect=RuntimeError), \
                self.assertRaises(SystemExit) as caught:
            self.harness([BUY]).build()
        self.assertIn("monitor_setup_failed", str(caught.exception))

    def test_without_the_opt_in_nothing_changes(self):
        run = Harness(self, [BUY, HOLD])
        run.run("--management-dir", str(self.runtime))
        self.assertIsNone(run.execution.control)
        self.assertIsNone(run.execution.supervisor.tick)
        self.assertEqual(run.execution._pending_poll(), {})
        self.assertNotIn("control", self.recorded()[0])
        self.assertEqual([path.name for path in (self.runtime / "demo").iterdir()
                          if path.suffix in (".sock", ".paused")], [])

    def test_a_failing_control_server_does_not_affect_trading(self):
        def fail(run, index):
            if index == 0:
                self.sent_server = run.execution.monitor.publisher._control_server
                self.sent_server._socket.close()
        run = self.harness([BUY, HOLD, FLAT], on_boundary=fail)
        run.run()
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])

    def test_a_separate_client_controls_a_running_engine_end_to_end(self):
        """Client thread -> socket -> trading thread, and back through the store."""
        interface = ManagementInterface(self.reader, control=ControlClient(self.reader, poll=0.02))
        outcomes, finished = [], threading.Event()
        run = self.harness([BUY] + [HOLD] * 3000,
                           boundaries=[BOUNDARY + i * STEP for i in range(3000)])
        scheduled = run.wait

        def wait(schedule, *, poll=None, **options):
            sleep(0.01)
            return scheduled(schedule, poll=poll, **options)
        run.wait = wait

        def client():
            try:
                deadline = monotonic() + 10
                while monotonic() < deadline:
                    status = self.reader.status("demo", INSTANCE)
                    if status and status["position"]["state"] == "open" \
                            and not status["orders"]["pending_entries"]:
                        break
                    sleep(0.02)
                for command in ("pause_trading", "resume_trading", "request_stop"):
                    outcomes.append(interface.handle({
                        "command": command, "environment": "demo", "instance_id": INSTANCE,
                        "run_id": status["instance"]["run_id"], "source": "test",
                        "request_id": secrets.token_hex(16)}))
            finally:
                finished.set()

        thread = threading.Thread(target=client, daemon=True)
        thread.start()
        self.assertEqual(run.run(expect=SystemExit).code, 143)
        self.assertTrue(finished.wait(10))
        self.assertEqual([(item.ok, item.data["state"]) for item in outcomes], [(True, COMPLETED)] * 3)
        self.assertEqual(outcomes[-1].data["exposure"]["owned_positions"], 1)
        self.assertEqual((run.orders, len(run.broker.positions)), ([("open", BUY)], 1))


class BoundaryTests(RuntimeCase):
    """LIVE, arguments, the contract, private files and the offline runner."""

    def test_live_and_diagnostic_runs_are_never_controllable(self):
        import argparse
        for flags in (("--REAL",), ("--read-only",), ("--no-management",)):
            args = arguments("--remote-control", *flags)
            with self.subTest(flags=flags), patch("sys.stderr"), \
                    self.assertRaises(SystemExit) as caught:
                check_execution_arguments(argparse.ArgumentParser(), args)
            self.assertEqual(caught.exception.code, 2)
        self.assertFalse(arguments().remote_control)
        args = arguments("--remote-control", "--management-dir", str(self.runtime))
        strategy = SimpleNamespace(key="test", symbol="EURUSD", label="", candle_timeframes=())
        with self.assertRaises(SystemExit):  # Also when the parser check was bypassed.
            monitor_for(strategy, args, live=True, schedule_interval=60)
        self.assertFalse(self.runtime.exists())

    def test_the_contract_refuses_live_and_incomplete_targets(self):
        good = {"command": "request_stop", "environment": "demo", "instance_id": INSTANCE,
                "run_id": RUN, "request_id": "a" * 32, "source": "test"}
        interface = ManagementInterface(self.reader)
        self.assertEqual(interface.handle(good).error, "control_not_configured")
        self.assertEqual(interface.handle({**good, "environment": "live"}).error, "control_demo_only")
        self.assertEqual(interface.handle({**good, "command": "close_position"}).error,
                         "command_not_implemented")
        for key in ("environment", "instance_id", "run_id", "request_id", "source"):
            incomplete = {name: value for name, value in good.items() if name != key}
            self.assertEqual(interface.handle(incomplete).error, "invalid_request")
        with self.assertRaises(ContractError):
            ControlRequest.from_dict({"command": "get_status", "run_id": RUN})

    @unittest.skipUnless(shutil.which("git") and (ROOT / ".git").exists(), "needs a Git checkout")
    def test_control_artifacts_are_ignored_but_sources_are_not(self):
        def ignored(path):
            return subprocess.run(["git", "check-ignore", "-q", "--no-index", path], cwd=ROOT,
                                  capture_output=True).returncode == 0
        for path in (socket_path(".runtime", "demo", INSTANCE), paused_path(".runtime", "demo", INSTANCE),
                     ".runtime/management/demo/x.sock", ".runtime/demo/x.sqlite3-wal", ".env.discord"):
            self.assertTrue(ignored(str(path)), path)
        for path in ("src/trading_bot/management/control.py", "tests/test_remote_control.py",
                     "src/trading_bot/management/control_socket.py", ".env.discord.example",
                     "src/trading_bot/discord_monitor/control.py", "tests/fixtures/control.json"):
            self.assertFalse(ignored(path), path)

    @unittest.skipUnless(hasattr(socket, "AF_UNIX"), "needs Unix sockets")
    def test_the_offline_runner_allows_only_control_sockets_of_its_own_run(self):
        run = Path(self._tmp.name) / "run"
        local = socket_path(run / "rt", "demo", INSTANCE)
        other = socket_path(self.runtime, "demo", INSTANCE)  # Same temporary directory, not this run.
        other.parent.mkdir(parents=True)
        run.mkdir()
        (run / "link").symlink_to(self.runtime)
        with socket.socket(socket.AF_UNIX) as unix, socket.socket(socket.AF_INET) as network:
            with patch.object(check_offline, "_run_directory", None), \
                    self.assertRaises(RuntimeError):
                check_offline.audit("socket.connect", (unix, str(local)))
            scope = patch.object(check_offline, "_run_directory", run.resolve())
            scope.start()
            self.addCleanup(scope.stop)
            check_offline.audit("socket.connect", (unix, str(local)))
            for connection, address in (
                    (unix, str(other)), (unix, str(run / "link" / "demo" / other.name)),
                    (unix, str(run / ".." / "rt" / "demo" / other.name)),
                    (network, ("127.0.0.1", 80)), (unix, "/run/docker.sock"),
                    (unix, str(Path.home() / ".local/state/trading-bot/management/demo/hma-eurusd.sock")),
                    (unix, str(run / "live" / "x.sock"))):
                with self.subTest(address=address), self.assertRaises(RuntimeError):
                    check_offline.audit("socket.connect", (connection, address))

    @unittest.skipUnless(hasattr(socket, "AF_UNIX"), "needs Unix sockets")
    def test_the_offline_runner_gives_every_run_its_own_private_directory(self):
        before, seen = tempfile.gettempdir(), []

        def inside():
            state = Path(tempfile.gettempdir())
            seen.append((state, stat.S_IMODE(state.stat().st_mode), os.environ["XDG_STATE_HOME"]))
            with socket.socket(socket.AF_UNIX) as unix:
                for parent, allowed in ((state, True), (Path(before), False)):
                    self.assertIs(check_offline.local_control_socket(
                        (unix, str(parent / "rt" / "demo" / "x.sock"))), allowed)

        with patch("sys.addaudithook"), patch("sys.stderr"), \
                patch.object(unittest.defaultTestLoader, "discover", side_effect=lambda *_, **__:
                             unittest.TestSuite([unittest.FunctionTestCase(inside)])):
            self.assertEqual([check_offline.main([]), check_offline.main([])], [0, 0])
        (first, mode, state_home), (second, *_) = seen
        self.assertEqual((mode, state_home), (0o700, str(first)))
        self.assertNotEqual(first, second)
        self.assertEqual(tempfile.gettempdir(), before)


class FakeInterface:
    """Real reads from a store, and a scripted outcome for control commands."""

    def __init__(self, reader, outcome=None):
        self.reads = ManagementInterface(reader)
        self.outcome = outcome or {}
        self.requests = []

    def handle(self, item):
        if item.run_id is None:
            return self.reads.handle(item)
        self.requests.append(item)
        data = {"state": COMPLETED, "reason": None, "persisted": True, "exposure": {
            "owned_positions": 0, "unowned_positions": 0, "pending_orders": 0,
            "outcome_uncertain": False, "unresolved": False}, **self.outcome}
        return SimpleNamespace(ok=data["state"] == COMPLETED, data=data, error=data["reason"])


def control_config(**overrides):
    return dconfig.parse_text(config_text(**{"DISCORD_CONTROL_USER_IDS": str(USER), **overrides}))


class DiscordCase(RuntimeCase):
    def setUp(self):
        super().setUp()
        self.now = [1000.0]
        self.interface = FakeInterface(self.reader)
        self.controls = Controls(self.interface, monotonic=lambda: self.now[0])

    def record(self, environment="demo", instance=INSTANCE, *, paused=False, enabled=True, **changes):
        store = ManagementStore(self.runtime, environment, instance).open()
        self.addCleanup(store.close)
        control = {} if environment == "live" else {
            "control": {"enabled": enabled, "paused": paused, "paused_since": None}}
        store.write(run_id=RUN, status=status_body(instance, environment, **{**control, **changes}))
        return store

    def prompt(self, action="pause", caller=CONTROLLER, **options):
        return self.controls.prompt(action, caller, **options)


class DiscordControlTests(DiscordCase):
    def test_a_command_only_asks_and_warns_and_a_confirmation_sends_once(self):
        self.record(position={"state": "open", "side": "BUY", "owned_positions": 1})
        for action, command, warning in (
                ("pause", "pause_trading", "Pausing does not close positions"),
                ("stop", "request_stop", "Stopping does not close positions")):
            with self.subTest(action=action):
                self.interface.requests.clear()
                prompt = self.prompt(action)
                shown = text_of(prompt.embeds)
                self.assertIn(warning, shown)
                self.assertIn("[DEMO] test-eurusd · confirm", shown)
                self.assertIn("Strategy-owned positions: 1", shown)
                self.assertEqual(self.interface.requests, [])
                self.assertIn("COMPLETED", text_of(self.controls.confirm(prompt.token, CONTROLLER).embeds))
                again = self.controls.confirm(prompt.token, CONTROLLER)
                self.assertIn("confirmation_invalid", text_of(again.embeds))
                (item,) = self.interface.requests
                self.assertEqual((item.command, item.environment, item.instance_id, item.run_id),
                                 (command, "demo", INSTANCE, RUN))

    def test_confirmations_expire_and_are_bound_to_the_caller(self):
        self.record()
        prompt = self.prompt()
        for other in (Caller(STRANGER, GUILD, CONTROL), Caller(USER, GUILD, OTHER_CHANNEL),
                      Caller(USER, GUILD + 1, CONTROL)):
            self.assertIn("confirmation_invalid", text_of(self.controls.confirm(prompt.token, other).embeds))
        self.now[0] += CONFIRM_TTL + 1
        self.assertIn("confirmation_invalid", text_of(self.controls.confirm(prompt.token, CONTROLLER).embeds))
        replaced = self.prompt()
        self.prompt()  # A newer command invalidates the earlier confirmation.
        self.assertIn("confirmation_invalid", text_of(self.controls.confirm(replaced.token, CONTROLLER).embeds))
        cancelled = self.prompt()
        self.controls.cancel(cancelled.token, CONTROLLER)
        self.controls.confirm(cancelled.token, CONTROLLER)
        for token in (None, "x", ["x"]):
            self.controls.confirm(token, CONTROLLER)
        self.assertEqual(self.interface.requests, [])

    def test_only_one_unambiguous_running_demo_instance_is_offered(self):
        self.assertIn("instance_not_found", text_of(self.prompt().embeds))
        self.record("live", "hma-live")
        live = self.prompt(instance="hma-live")
        self.assertIsNone(live.token)
        self.assertIn("control_demo_only", text_of(live.embeds))
        self.assertIsNone(self.prompt().token)  # A LIVE instance is never picked by default.
        self.record()
        self.assertIsNotNone(self.prompt().token)
        self.record(instance="second")
        self.assertIn("instance_ambiguous", text_of(self.prompt().embeds))
        self.assertIsNotNone(self.prompt(instance="second").token)
        self.assertIn("invalid_request", text_of(self.prompt(instance="../x").embeds))

    def test_states_that_do_not_fit_are_refused_before_a_confirmation(self):
        for instance, action, options, reason in (
                ("a", "pause", {"paused": True}, "already_paused"),
                ("b", "resume", {}, "not_paused"),
                ("c", "stop", {"enabled": False}, "control_not_enabled"),
                ("d", "stop", {"lifecycle": "halted"}, "instance_not_running")):
            with self.subTest(reason=reason):
                self.record(instance=instance, **options)
                refused = self.prompt(action, instance=instance)
                self.assertIsNone(refused.token)
                self.assertIn(reason, text_of(refused.embeds))
        store = self.record(instance="e")
        store.close()  # The process is gone: its last state is not current.
        self.assertIn("instance_not_running", text_of(self.prompt(instance="e").embeds))

    def test_outcomes_never_claim_more_than_the_engine_confirmed(self):
        self.record()
        open_and_pending = {"owned_positions": 1, "unowned_positions": 0, "pending_orders": 1,
                            "outcome_uncertain": True, "unresolved": True}
        cases = (("stop", {"exposure": open_and_pending},
                  ("stop COMPLETED", "Unresolved orders", "Reconcile positions", "still OPEN")),
                 ("stop", {"exposure": None}, ("exposure is UNKNOWN",)),
                 ("stop", {"reason": "order_outcome_uncertain"}, ("already HALTED",)),
                 ("pause", {"persisted": False}, ("would NOT stay paused",)),
                 ("pause", {"state": ACCEPTED, "reason": "not_confirmed_yet"},
                  ("pause ACCEPTED", "has not performed it yet")),
                 ("pause", {"state": UNCERTAIN, "reason": "control_response_missing"},
                  ("pause UNCERTAIN", "UNKNOWN")),
                 ("pause", {"state": UNCERTAIN, "reason": "unknown_request"},
                  ("pause UNCERTAIN", "no longer remembers")),
                 ("pause", {"state": REJECTED, "reason": "instance_stopping"}, ("pause REJECTED",)))
        for action, outcome, expected in cases:
            with self.subTest(action=action, outcome=outcome):
                self.interface.outcome = outcome
                shown = text_of(self.controls.confirm(self.prompt(action).token, CONTROLLER).embeds)
                for text in expected:
                    self.assertIn(text, shown)
                if outcome.get("state", COMPLETED) != COMPLETED:
                    self.assertNotIn("COMPLETED", shown)

    def test_control_needs_its_own_users_and_the_control_channel(self):
        disabled = dconfig.parse_text(config_text())
        self.assertFalse(disabled.control_enabled)
        self.assertEqual(access.control_denial(disabled, CONTROLLER), access.CONTROL_DISABLED)
        config = control_config(DISCORD_ALLOWED_USER_IDS=f"{USER},{STRANGER}",
                                DISCORD_COMMAND_CHANNEL_IDS=f"{CONTROL},{OTHER_CHANNEL}")
        self.assertIsNone(access.control_denial(config, CONTROLLER))
        reader_only = Caller(STRANGER, GUILD, CONTROL)
        self.assertIsNone(access.denial(config, reader_only))
        for caller, reason in ((reader_only, access.USER_NOT_ALLOWED),
                               (Caller(USER, GUILD, OTHER_CHANNEL), access.CHANNEL_NOT_ALLOWED),
                               (Caller(USER, GUILD + 1, CONTROL), access.GUILD_NOT_ALLOWED),
                               (Caller(USER, None, CONTROL), access.DIRECT_MESSAGE)):
            self.assertEqual(access.control_denial(config, caller), reason)
        for overrides, code in (
                ({"DISCORD_CONTROL_USER_IDS": str(STRANGER)}, "discord_control_users_must_be_allowed_users"),
                ({"DISCORD_CONTROL_USER_IDS": "everyone"}, "invalid_discord_control_user_id"),
                ({"DISCORD_CHANNEL_BOT_CONTROL": None, "DISCORD_COMMAND_CHANNEL_IDS": str(CONTROL)},
                 "discord_control_channel_required"),
                ({"DISCORD_ENVIRONMENTS": "live"}, "discord_control_requires_demo_environment")):
            with self.subTest(code=code), self.assertRaisesRegex(dconfig.DiscordConfigError, code):
                control_config(**overrides)
        self.assertEqual(config.summary()["control_users"], 1)
        self.assertNotIn(str(USER), json.dumps(config.summary()))

    def test_the_service_checks_every_step_and_offers_nothing_when_disabled(self):
        self.record()

        async def scenario(service, caller, token=None):
            prompt = await service.control("prompt", caller, "pause", instance=None)
            return prompt, await service.control("confirm", caller, token or "x")

        service = DiscordService(control_config(), self.interface, None)
        prompt, _ = asyncio.run(scenario(service, CONTROLLER))
        self.assertIsNotNone(prompt.token)
        with self.assertLogs("trading_bot.discord_monitor.access", level="WARNING") as logs:
            denied = asyncio.run(scenario(service, Caller(STRANGER, GUILD, CONTROL), prompt.token))
        self.assertEqual(denied, (None, None))
        self.assertNotIn(str(STRANGER), "\n".join(logs.output))
        monitor_only = DiscordService(dconfig.parse_text(config_text()), self.interface, None)
        self.assertEqual(asyncio.run(scenario(monitor_only, CONTROLLER)), (None, None))
        self.assertEqual(self.interface.requests, [])

    def test_audit_events_are_notified_with_their_meaning(self):
        fields = {"action": "pause", "source": "discord", "request": "abcd1234" + "0" * 24}
        for kind, extra, expected in (
                ("control.accepted", {}, "not performed yet"),
                ("control.completed", {}, "Open positions are not closed"),
                ("control.completed", {"reason": "pause_not_recorded"}, "would NOT stay paused"),
                ("control.rejected", {"reason": "superseded_by_stop"}, "Not performed"),
                ("control.refused", {"reason": "duplicate_request"}, "earlier request is not")):
            entry = {"id": 1, "type": kind, "at": schema.iso(schema.utc_now()),
                     "fields": {**fields, **extra}}
            note = classify("demo", INSTANCE, entry)
            self.assertEqual((note.categories, note.critical), (("bot_control",), True))
            self.assertIn(expected, text_of([note.embed]))
            self.assertIn(kind.split(".")[1].upper(), text_of([note.embed]))

    def test_status_shows_a_user_pause_as_needing_attention(self):
        self.record(paused=True)
        data = self.interface.reads.handle({"command": "get_status"}).data
        self.assertEqual(data["assessment"]["health"], "attention")
        self.assertIn("paused_by_user", data["assessment"]["reasons"])
        shown = text_of(DiscordService(control_config(), self.interface, None)
                        .commands.run("status").embeds)
        self.assertIn("PAUSED BY USER", shown)


@unittest.skipUnless(HAS_DISCORD, "the discord extra is not installed")
class GatewayControlTests(DiscordCase, unittest.IsolatedAsyncioTestCase):
    def build(self, config=None):
        from trading_bot.discord_monitor import gateway
        self.config = config or control_config()
        client = gateway.build_client(
            self.config, lambda transport: DiscordService(self.config, self.interface, transport))
        self.addAsyncCleanup(client.close)
        return client

    def interaction(self, client, command="stop", **caller):
        item = discord_fixtures.fake_interaction(command=command, client=client, **caller)
        item.response.edit_message = AsyncMock()
        return item

    def commands(self, client):
        import discord
        return {command.name: command
                for command in client.tree.get_commands(guild=discord.Object(id=GUILD))}

    async def test_control_commands_exist_only_when_enabled(self):
        names = {"pause", "resume", "stop"}
        self.assertFalse(names & set(self.commands(self.build(dconfig.parse_text(config_text())))))
        client = self.build()
        offered = self.commands(client)
        self.assertLessEqual(names, set(offered))
        self.assertFalse({"start", "restart", "buy", "sell", "close"} & set(offered))
        for name in names:
            payload = offered[name].to_dict(client.tree)
            self.assertEqual((payload["contexts"], payload["integration_types"]), ([0], [0]))
            self.assertEqual([option["name"] for option in payload["options"]], ["instance"])

    async def test_the_tree_applies_the_stricter_check_to_control_commands(self):
        client = self.build(control_config(DISCORD_ALLOWED_USER_IDS=f"{USER},{STRANGER}"))
        self.assertTrue(await client.tree.interaction_check(self.interaction(client, user=STRANGER,
                                                                            command="status")))
        with self.assertLogs("trading_bot.discord_monitor.access", level="WARNING"):
            self.assertFalse(await client.tree.interaction_check(
                self.interaction(client, user=STRANGER)))
        self.assertTrue(await client.tree.interaction_check(self.interaction(client)))

    async def test_buttons_are_authorized_single_use_and_ephemeral(self):
        self.record()
        client = self.build()
        asked = self.interaction(client)
        await self.commands(client)["stop"].callback(asked, None)
        sent = asked.followup.send.await_args.kwargs
        self.assertTrue(sent["ephemeral"])
        view = sent["view"]
        self.assertEqual(view.timeout, CONFIRM_TTL)
        confirm = next(item for item in view.children if item.label.startswith("Confirm"))
        self.assertEqual(self.interface.requests, [])
        for caller in ({"user": STRANGER}, {"channel": OTHER_CHANNEL}, {"guild": None}):
            foreign = self.interaction(client, **caller)
            with self.assertLogs("trading_bot.discord_monitor.access", level="WARNING"):
                self.assertFalse(await view.interaction_check(foreign))
                await confirm.callback(foreign)  # Even if the view check were bypassed.
            self.assertEqual(self.interface.requests, [])
        pressed = self.interaction(client)
        self.assertTrue(await view.interaction_check(pressed))
        await confirm.callback(pressed)
        self.assertIsNone(pressed.response.edit_message.await_args.kwargs["view"])
        self.assertIn("REQUESTED", pressed.response.edit_message.await_args.kwargs["content"])
        self.assertIn("stop COMPLETED", pressed.followup.send.await_args.kwargs["embeds"][0].title)
        await confirm.callback(self.interaction(client))
        self.assertEqual(len(self.interface.requests), 1)
        self.assertNotIn(str(USER), json.dumps(vars(self.interface.requests[0]), default=str))

    async def test_a_disconnected_discord_never_sends_a_request(self):
        import discord
        self.record()
        client = self.build()
        asked = self.interaction(client)
        await self.commands(client)["pause"].callback(asked, None)
        view = asked.followup.send.await_args.kwargs["view"]
        lost = self.interaction(client)
        lost.response.edit_message = AsyncMock(side_effect=discord.DiscordException())
        with self.assertRaises(discord.DiscordException):
            await view.children[0].callback(lost)
        self.assertEqual(self.interface.requests, [])


if __name__ == "__main__":
    unittest.main()
