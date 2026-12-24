"""Management status, events and local store (issue #37).

Offline only: the real execution engine against the fake DEMO broker of
test_single_position_execution, private temporary runtime directories, and child
processes for separate local readers. No credentials, broker or Discord connections.
"""

from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
import importlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import isolated_state  # noqa: F401 (temporary default management store)

from trading_bot.config.paths import ROOT
from trading_bot.execution import single_position as engine
from trading_bot.execution.single_position import BUY, FLAT, HOLD, ExecutionHalted
from trading_bot.utils.network_recovery import ShutdownRequested
from trading_bot.management import schema
from trading_bot.management.interface import (
    Command, ContractError, ControlRequest, ManagementInterface,
)
from trading_bot.management.monitor import ExecutionMonitor, Monitor, management_enabled
from trading_bot.management.publisher import ManagementPublisher
from trading_bot.management.store import (
    ManagementReader, ManagementStore, StoreUnavailable, database_path, default_runtime_dir,
)
from trading_bot.strategies import registry
from trading_bot.tools import trade
from trading_bot.api.network_errors import TradingUnavailable

from test_single_position_execution import Broker, Harness, arguments

INSTANCE = "test-eurusd"  # Default instance ID of the harness strategy (key test, EURUSD).


class RuntimeDir(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runtime = Path(self._tmp.name) / "runtime"

    def store(self, environment="demo", instance=INSTANCE, **options):
        store = ManagementStore(self.runtime, environment, instance, **options).open()
        self.addCleanup(store.close)
        return store

    def reader(self):
        return ManagementReader(self.runtime)

    def recorded(self, environment="demo", instance=INSTANCE):
        reader = self.reader()
        return (reader.status(environment, instance),
                reader.events(environment, instance, limit=500))


def run_boundary(index):
    from test_single_position_execution import BOUNDARY, STEP

    return BOUNDARY + index * STEP


def status_body(instance=INSTANCE, environment="demo", run_id="run-1", **changes):
    now = schema.utc_now()
    body = {"schema_version": 1, "lifecycle": schema.RUNNING, "phase": "flat",
            "instance": {"id": instance, "environment": environment, "run_id": run_id,
                         "strategy": "test", "label": "Test", "symbol": "EURUSD",
                         "candle_timeframes": ["MINUTE_30"], "schedule_interval_seconds": 1800,
                         "max_signal_delay_seconds": 120, "read_only": False,
                         "started_at": schema.iso(now)},
            "halt_reason": None, "stop_reason": None, "last_signal": None, "last_boundary": None,
            "position": {"state": "flat", "side": None, "unowned_positions": 0},
            "orders": {"pending_entries": 0, "pending_exits": 0, "outcome_uncertain": False},
            "next_boundary": schema.iso(now + timedelta(minutes=1)),
            "updated_at": schema.iso(now), "heartbeat_interval_seconds": 30,
            "heartbeat_at": schema.iso(now)}
    body.update(changes)
    # As the writer does: every key is present, and null where nothing is known.
    body["position"] = {"side": None, "verified_at": None, "owned_positions": None,
                        "unowned_positions": None, **body["position"]}
    body["orders"] = {"reversal": None, **body["orders"]}
    return body


def event(seq, event_type="cycle.skipped", **fields):
    return {"seq": seq, "at": schema.iso(schema.utc_now()), "type": event_type,
            "fields": schema.event_fields(event_type, fields or {"reason": "stale_signal"})}


def types(events):
    return [entry["type"] for entry in events]


def of_type(events, event_type):
    return [entry["fields"] for entry in events if entry["type"] == event_type]


class SchemaTests(unittest.TestCase):
    def test_only_allowlisted_fields_of_fixed_types_are_kept(self):
        fields = schema.event_fields("order.submitted", {
            "operation": "open", "direction": "BUY", "reversal": False,
            "awaiting": "broker_confirmation", "deal_id": "deal-1", "dealReference": "ref-1"})
        self.assertEqual(fields, {"operation": "open", "direction": "BUY", "reversal": False,
                                  "awaiting": "broker_confirmation"})
        coerced = schema.event_fields("order.confirmed", {"operation": "delete", "direction": "LONG",
                                                          "confirmed_by": "Token abc=1"})
        self.assertEqual(coerced, {"operation": None, "direction": None,
                                   "confirmed_by": schema.UNSPECIFIED})
        with self.assertRaises(schema.SchemaError):
            schema.event_fields("order.cancelled", {})

    def test_codes_and_text_never_carry_exception_or_control_text(self):
        self.assertEqual(schema.code("HTTPSConnectionPool(host='x'): token=abc"), schema.UNSPECIFIED)
        self.assertEqual(schema.code("order_outcome_uncertain"), "order_outcome_uncertain")
        self.assertEqual(schema.text("EMA trend BUY\x1b[31m\n| HMA trigger SELL"),
                         "EMA trend BUY [31m | HMA trigger SELL")
        self.assertEqual(len(schema.text("x" * 500)), 80)
        self.assertEqual(schema.instance_id_for("moving-average", "US 500"), "moving-average-us-500")
        self.assertFalse(schema.valid_instance_id("../demo"))
        self.assertEqual(schema.instance_id_for("hma", "EURUSD", read_only=True),
                         "hma-eurusd-readonly")
        for symbol in ("X" * 100, "X" * 50 + "--" + "Y" * 50, "€"):  # Long or without a usable name.
            with self.subTest(symbol=symbol):
                trading = schema.instance_id_for("moving-average", symbol)
                diagnostic = schema.instance_id_for("moving-average", symbol, read_only=True)
                self.assertTrue(schema.valid_instance_id(trading))
                self.assertTrue(schema.valid_instance_id(diagnostic))
                self.assertTrue(diagnostic.endswith("-readonly"))
                self.assertNotEqual(diagnostic, trading)


class StoredRecordTests(RuntimeDir):
    """Malformed persisted data becomes one fixed error, never an exception or a value."""

    SECRET = "raw-payload-text"

    def assert_invalid(self, command, **fields):
        response = ManagementInterface(self.reader()).handle(
            {"command": command, "instance_id": INSTANCE, **fields})
        self.assertEqual((response.ok, response.error), (False, "store_record_invalid"))
        self.assertNotIn(self.SECRET, json.dumps(response.to_dict()))

    def test_malformed_status_is_refused(self):
        store = self.store()
        store.write(run_id="run-1", status=status_body())
        good = status_body()
        position, orders, instance = good["position"], good["orders"], good["instance"]
        bodies = ["{" + self.SECRET, "null", "[]", "1", '"x"', "[" * 100000, "", b"\x00\xff"]
        bodies += [json.dumps({**good, **change}) for change in (
            {"instance": self.SECRET}, {"instance": []}, {"position": [self.SECRET]},
            {"orders": None}, {"orders": {**orders, "outcome_uncertain": self.SECRET}},
            {"orders": {**orders, "pending_entries": "1"}},
            {"position": {**position, "state": self.SECRET}},
            {"position": {**position, "unowned_positions": "0"}},
            {"position": {**position, "side": {}}}, {"lifecycle": [self.SECRET]},
            {"lifecycle": None}, {"phase": 1}, {"last_signal": self.SECRET},
            {"last_signal": {"signal": {"a": 1}}}, {"updated_at": "yesterday"},
            {"next_boundary": 5}, {"heartbeat_interval_seconds": float("inf")},
            {"heartbeat_interval_seconds": float("nan")}, {"heartbeat_interval_seconds": "30"},
            {"heartbeat_interval_seconds": 10**400},
            {"instance": {**instance, "label": {"x": self.SECRET}}},
            {"instance": {**instance, "candle_timeframes": self.SECRET}},
            {"instance": {**instance, "max_signal_delay_seconds": 1e300}})]
        for body in bodies:
            with self.subTest(body=body[:60]):
                store._connection.execute("UPDATE status SET body = ?", (body,))
                self.assert_invalid("get_status")
        store.write(run_id="run-1", status=good)
        store._connection.execute("UPDATE status SET heartbeat_at = 'x'")
        self.assert_invalid("get_status")
        store.write(run_id="run-1", status=good)
        self.assertEqual(self.reader().status("demo", INSTANCE)["lifecycle"], "running")

    def test_malformed_events_are_refused(self):
        store = self.store()
        store.write(run_id="run-1", status=status_body(), events=[event(1), event(2), event(3)])
        for column, value in (
                ("body", "{" + self.SECRET), ("body", "null"), ("body", "[]"),
                ("body", '{"reason": ["raw-payload-text"]}'), ("body", '{"reason": "Not A Code"}'),
                ("at", self.SECRET),
                ("type", "Not a type"), ("type", b"\x01"), ("seq", self.SECRET), ("run_id", ""),
                ("type", "order.confirmed"),  # No operation: open or closed is unknown.
                ("type", "trading.halted"), ("type", "lifecycle.stopped")):  # Uncertain or not?
            with self.subTest(column=column, value=value):
                original = store._connection.execute(
                    f"SELECT {column} FROM events WHERE id = 2").fetchone()[0]
                store._connection.execute(f"UPDATE events SET {column} = ? WHERE id = 2", (value,))
                self.assert_invalid("get_events")
                self.assert_invalid("get_events", after_id=1)
                self.assertEqual(len(self.reader().events("demo", INSTANCE, limit=1)), 1)
                store._connection.execute(f"UPDATE events SET {column} = ? WHERE id = 2",
                                          (original,))
        self.assertEqual(len(self.reader().events("demo", INSTANCE)), 3)

    def test_what_the_writer_produces_is_accepted(self):
        edge = schema.text("a" * 79 + " b")  # Clipped to a trailing space.
        self.assertTrue(edge.endswith(" "))
        store = self.store()
        store.write(run_id="run-1", status=status_body(last_signal={
            "signal": edge, "boundary": None, "at": None}), events=[
            event(1, "signal.changed", signal=edge, previous=None),
            event(2, "cycle.skipped", reason="Not a code")])  # Stored as unspecified.
        status, events = self.recorded()
        self.assertEqual(status["last_signal"]["signal"], edge)
        self.assertEqual(len(events), 2)

    @staticmethod
    def written_snapshot(state):
        """A snapshot built by the real writer around the execution ``state``."""
        identity = status_body()["instance"]
        monitor = ExecutionMonitor(ManagementPublisher(lambda: None, run_id="run-1"), identity)
        monitor.bind(lambda: state)
        monitor.lifecycle = schema.RUNNING
        monitor.position = {"state": "flat", "side": None, "verified_at": identity["started_at"],
                            "unowned_positions": 0}
        monitor.last_signal = {"signal": "BUY", "boundary": None, "at": None}
        return monitor.snapshot()

    def test_every_key_the_writer_emits_is_required(self):
        store = self.store()
        snapshot = self.written_snapshot({
            "phase": "flat", "owned_positions": 0, "pending_entries": 1, "pending_exits": 0,
            "outcome_uncertain": False, "reversal": None})
        paths = [(key,) for key in snapshot]
        paths += [(outer, key) for outer, part in snapshot.items() if isinstance(part, dict)
                  for key in part]
        self.assertIn(("orders", "pending_entries"), paths)
        for path in paths:
            with self.subTest(missing=path):
                damaged = json.loads(json.dumps(snapshot))
                part = damaged
                for key in path[:-1]:
                    part = part[key]
                del part[path[-1]]
                store.write(run_id="run-1", status=snapshot)
                self.assertEqual(self.reader().status("demo", INSTANCE)["orders"],
                                 snapshot["orders"])
                store._connection.execute("UPDATE status SET body = ?", (json.dumps(damaged),))
                self.assert_invalid("get_status")

    def test_an_unknown_pending_count_is_read_but_never_as_zero(self):
        snapshot = self.written_snapshot({})  # The writer has no execution state.
        self.assertIsNone(snapshot["orders"]["pending_entries"])
        self.store().write(run_id="run-1", status=snapshot)
        data = ManagementInterface(self.reader()).handle({"command": "get_status"}).data
        self.assertEqual((data["assessment"]["health"], data["assessment"]["position"]),
                         ("attention", "unknown"))
        self.assertIn("pending_orders_unknown", data["assessment"]["reasons"])

    def test_only_allowlisted_event_fields_reach_a_reader(self):
        self.store().write(run_id="run-1", status=status_body(), events=[
            {**event(1), "fields": {"reason": "stale_signal", "raw_payload": self.SECRET,
                                    self.SECRET: {"nested": self.SECRET}}},
            {**event(2), "type": "newer.event", "fields": {"count": -5, "note": self.SECRET}},
            event(3)])
        response = ManagementInterface(self.reader()).handle({"command": "get_events"})
        self.assertEqual([entry["fields"] for entry in response.data["events"]],
                         [{"reason": "stale_signal"}, {}, {"reason": "stale_signal"}])
        self.assertNotIn(self.SECRET, json.dumps(response.to_dict()))

    def test_an_unreadable_directory_is_an_error_not_an_empty_store(self):
        self.store()
        with patch("trading_bot.management.store.os.listdir", side_effect=PermissionError("x")):
            response = ManagementInterface(self.reader()).handle({"command": "list_instances"})
        self.assertEqual((response.ok, response.error), (False, "store_read_failed"))


class AssessmentTests(unittest.TestCase):
    def assess(self, body, **options):
        return schema.assess(body, **options)

    def test_no_snapshot_is_unknown_never_flat_or_healthy(self):
        self.assertEqual(self.assess(None), {
            "availability": "unknown", "health": "unknown", "position": "unknown",
            "heartbeat_age_seconds": None, "reasons": ["no_status_recorded"]})

    def test_a_current_running_flat_instance_is_healthy(self):
        result = self.assess(status_body(), process="running")
        self.assertEqual((result["availability"], result["health"], result["position"]),
                         ("current", "healthy", "flat"))

    def test_stale_heartbeat_or_a_dead_process_hides_the_last_recorded_state(self):
        now = schema.utc_now()
        old = status_body(heartbeat_at=schema.iso(now - timedelta(seconds=91)))
        for body, process, reason in ((old, "running", "heartbeat_stale"),
                                      (status_body(), "not_running", "process_not_running"),
                                      (status_body(heartbeat_at=None), None, "heartbeat_stale")):
            with self.subTest(reason=reason):
                result = self.assess(body, now=now, process=process)
                self.assertEqual((result["availability"], result["health"], result["position"]),
                                 ("stale", "unknown", "unknown"))
                self.assertIn(reason, result["reasons"])
        # Within three intervals the snapshot is still current.
        fresh = status_body(heartbeat_at=schema.iso(now - timedelta(seconds=89)))
        self.assertEqual(self.assess(fresh, now=now)["availability"], "current")

    def test_unverified_pending_and_uncertain_positions_are_not_confirmed_states(self):
        cases = (
            ({"position": {"state": "unverified"}}, "unverified", "healthy"),
            ({"orders": {"pending_entries": 1, "pending_exits": 0, "outcome_uncertain": False}},
             "changing", "attention"),
            ({"orders": {"pending_entries": 0, "pending_exits": 1, "outcome_uncertain": True}},
             "uncertain", "attention"),
            ({"position": {"state": "flat", "unowned_positions": 1}}, "flat", "attention"),
            ({"lifecycle": schema.PAUSED}, "flat", "attention"),
            ({"lifecycle": schema.WAITING_MARKET_OPEN}, "flat", "healthy"),
        )
        for changes, position, health in cases:
            with self.subTest(changes=changes):
                result = self.assess(status_body(**changes))
                self.assertEqual((result["position"], result["health"]), (position, health))

    def test_an_overdue_boundary_needs_attention(self):
        now = schema.utc_now()
        body = status_body(next_boundary=schema.iso(now - timedelta(seconds=181)))
        self.assertIn("boundary_overdue", self.assess(body, now=now)["reasons"])
        body = status_body(next_boundary=schema.iso(now - timedelta(seconds=179)))
        self.assertEqual(self.assess(body, now=now)["health"], "healthy")

    def test_a_finished_run_reports_stopped_with_its_last_verified_state(self):
        result = self.assess(status_body(lifecycle=schema.HALTED, phase="halted",
                                         heartbeat_at=schema.iso(schema.utc_now()
                                                                 - timedelta(days=1))))
        self.assertEqual((result["availability"], result["health"], result["position"]),
                         ("stopped", "stopped", "flat"))
        self.assertIn("trading_halted", result["reasons"])

    def test_a_position_contradicting_its_ownership_or_phase_is_unknown(self):
        def position(state, owned, side=None):
            return {"state": state, "side": side, "owned_positions": owned,
                    "unowned_positions": 0}

        for body in (
                status_body(phase="open", position=position("flat", 1)),   # Open, unreported.
                status_body(phase="flat", position=position("open", 0, "BUY")),  # Close.
                status_body(position=position("flat", 1)),  # The count alone.
                status_body(phase="open", position=position("flat", None)),  # The phase alone.
                status_body(phase="open", position=position("unknown", 1)),  # Writer's verdict.
                status_body(phase="flat", position=position("unknown", 0)),  # Never flat by count.
                status_body(lifecycle=schema.STOPPED, phase="open",
                            position=position("flat", 1))):
            with self.subTest(phase=body["phase"], position=body["position"],
                              lifecycle=body["lifecycle"]):
                result = self.assess(body, process="running")
                self.assertEqual(result["position"], "unknown")
                self.assertIn("position_state_inconsistent", result["reasons"])
                self.assertNotEqual(result["health"], "healthy")

    def test_uncertainty_and_pending_orders_take_precedence_over_a_conflict(self):
        conflict = {"state": "flat", "side": None, "owned_positions": 1}
        uncertain = self.assess(status_body(phase="halted", position=conflict, orders={
            "pending_entries": 0, "pending_exits": 0, "outcome_uncertain": True}))
        pending = self.assess(status_body(phase="exit_pending", position=conflict, orders={
            "pending_entries": 0, "pending_exits": 1, "outcome_uncertain": False}))
        self.assertEqual((uncertain["position"], pending["position"]), ("uncertain", "changing"))
        for result in (uncertain, pending):
            self.assertNotIn("position_state_inconsistent", result["reasons"])

    def test_consistent_and_unverified_positions_are_not_conflicts(self):
        for body, expected in (
                (status_body(phase="open", position={"state": "open", "side": "BUY",
                                                     "owned_positions": 1}), "open"),
                (status_body(position={"state": "flat", "side": None,
                                       "owned_positions": 0}), "flat"),
                (status_body(phase="open", position={"state": "unverified", "side": None,
                                                     "owned_positions": 1}), "unverified")):
            with self.subTest(position=body["position"]):
                result = self.assess(body, process="running")
                self.assertEqual(result["position"], expected)
                self.assertNotIn("position_state_inconsistent", result["reasons"])


class StoreTests(RuntimeDir):
    def test_a_new_database_appears_only_once_initialized(self):
        # Readers must never find a database without its tables (formerly a race in which
        # a reader saw store_read_failed while the writer was creating the store).
        from trading_bot.management import store as store_module
        reader = self.reader()
        moved = []
        replace = os.replace

        def checked(source, target):
            moved.append(Path(target).name)
            self.assertTrue(Path(source).name.endswith(".sqlite3.init"))
            self.assertFalse(Path(target).exists())
            self.assertEqual(reader.instances(), [])  # The temporary file is never listed.
            self.assertIsNone(reader.status("demo", INSTANCE))
            self.assertEqual(stat.S_IMODE(os.stat(source).st_mode), 0o600)
            return replace(source, target)

        with patch.object(store_module.os, "replace", side_effect=checked):
            self.store()
        self.assertEqual(moved, [f"{INSTANCE}.sqlite3"])
        self.assertIsNone(reader.status("demo", INSTANCE))  # Initialized, nothing recorded.
        self.assertEqual(reader.events("demo", INSTANCE), [])
        self.assertEqual([entry["instance_id"] for entry in reader.instances()], [INSTANCE])
        store_module.ManagementStore(self.runtime, "live", INSTANCE).open().close()
        with patch.object(store_module.os, "replace", side_effect=AssertionError):
            self.store("live")  # An existing database is opened in place.

    def test_an_interrupted_creation_is_cleaned_up(self):
        directory = self.runtime / "demo"
        directory.mkdir(parents=True, mode=0o700)
        os.chmod(self.runtime, 0o700)
        leftovers = [directory / f"{INSTANCE}.sqlite3.init",
                     directory / f"{INSTANCE}.sqlite3.init-journal"]
        for path in leftovers:
            path.write_bytes(b"partial")
        self.assertEqual(self.reader().instances(), [])
        self.store().write(run_id="run-1", status=status_body())
        self.assertFalse(any(path.exists() for path in leftovers))
        self.assertEqual(self.reader().status("demo", INSTANCE)["lifecycle"], "running")

    def test_runtime_files_are_private_including_sqlite_sidecars(self):
        store = self.store()
        store.write(run_id="run-1", events=[event(1)], status=status_body(),
                    heartbeat_at=schema.iso(schema.utc_now()))
        modes = {path.name: stat.S_IMODE(os.lstat(path).st_mode) for path in self.runtime.rglob("*")}
        self.assertEqual(stat.S_IMODE(os.lstat(self.runtime).st_mode), 0o700)
        self.assertEqual(modes.pop("demo"), 0o700)
        self.assertIn(f"{INSTANCE}.sqlite3-wal", modes)
        self.assertEqual(set(modes.values()), {0o600}, modes)

    def test_a_shared_runtime_directory_and_links_are_refused(self):
        self.runtime.mkdir(mode=0o755)
        os.chmod(self.runtime, 0o755)
        with self.assertRaises(StoreUnavailable) as caught:
            ManagementStore(self.runtime, "demo", INSTANCE).open()
        self.assertEqual(caught.exception.reason, "runtime_directory_not_private")
        self.assertEqual(stat.S_IMODE(os.lstat(self.runtime).st_mode), 0o755)  # Never loosened or adopted.
        os.chmod(self.runtime, 0o700)
        (self.runtime / "demo").mkdir(mode=0o700)
        target = Path(self._tmp.name) / "elsewhere.sqlite3"
        target.write_bytes(b"")
        database_path(self.runtime, "demo", INSTANCE).symlink_to(target)
        with self.assertRaises(StoreUnavailable) as caught:
            ManagementStore(self.runtime, "demo", INSTANCE).open()
        self.assertEqual(caught.exception.reason, "runtime_file_unavailable")

    def test_retention_keeps_the_newest_events_by_count_and_age(self):
        store = self.store(max_events=3)
        old = {**event(0), "at": schema.iso(schema.utc_now() - timedelta(days=31))}
        store.write(run_id="run-1", events=[old], status=status_body())
        store.write(run_id="run-1", events=[event(1)], heartbeat_at=None)
        self.assertEqual([entry["seq"] for entry in self.recorded()[1]], [1])  # Aged out.
        for seq in range(2, 8):
            store.write(run_id="run-1", events=[event(seq)])
        self.assertEqual([entry["seq"] for entry in self.recorded()[1]], [5, 6, 7])

    def test_old_events_age_out_without_new_events(self):
        store = self.store()
        now = schema.utc_now()
        later = now + timedelta(days=31)
        store.write(run_id="run-1", events=[event(1), {**event(2), "at": schema.iso(later)}],
                    status=status_body())
        with patch("trading_bot.management.store.schema.utc_now", return_value=later):
            store.write(run_id="run-1", heartbeat_at=schema.iso(later))  # Heartbeat only.
        self.assertEqual([entry["seq"] for entry in self.recorded()[1]], [2])
        with patch("trading_bot.management.store.schema.utc_now",
                   return_value=later + timedelta(days=31)):
            store.write(run_id="run-1", status=status_body())  # Status only.
        self.assertEqual(self.recorded()[1], [])

    def test_instances_and_environments_never_share_or_overwrite_data(self):
        demo, live = self.store("demo"), self.store("live")
        other = self.store("demo", "other")
        demo.write(run_id="run-1", events=[event(1)], status=status_body())
        live.write(run_id="run-2", events=[event(1, reason="stale_boundary")],
                   status=status_body(environment="live", run_id="run-2"))
        other.write(run_id="run-3", events=[], status=status_body(instance="other", run_id="run-3"))
        self.assertEqual(self.recorded("demo")[0]["instance"]["run_id"], "run-1")
        self.assertEqual(self.recorded("live")[0]["instance"]["run_id"], "run-2")
        self.assertEqual(self.recorded("live")[1][0]["fields"], {"reason": "stale_boundary"})
        self.assertEqual(self.recorded("demo", "other")[1], [])
        # A second writer for the same instance and environment is refused.
        with self.assertRaises(StoreUnavailable) as caught:
            ManagementStore(self.runtime, "demo", INSTANCE).open()
        self.assertEqual(caught.exception.reason, "instance_in_use")

    def test_a_database_under_another_name_is_never_attributed_to_it(self):
        store = self.store("demo", "first")
        store.write(run_id="run-1", events=[event(1)], status=status_body(instance="first"))
        store.close()
        copied = database_path(self.runtime, "live", "second")
        copied.parent.mkdir(mode=0o700)
        copied.write_bytes(database_path(self.runtime, "demo", "first").read_bytes())
        for call in (lambda: self.reader().status("live", "second"),
                     lambda: self.reader().events("live", "second"),
                     lambda: ManagementStore(self.runtime, "live", "second").open()):
            with self.assertRaises(StoreUnavailable) as caught:
                call()
            self.assertEqual(caught.exception.reason, "store_identity_mismatch")

    def test_a_reader_creates_nothing_and_finds_nothing_without_a_store(self):
        reader = self.reader()
        self.assertEqual(reader.instances(), [])
        self.assertIsNone(reader.status("demo", INSTANCE))
        self.assertEqual(reader.events("demo", INSTANCE), [])
        self.assertFalse(self.runtime.exists())

    def test_a_crashed_writer_leaves_a_readable_store_and_no_lock(self):
        code = (
            "import os, sys\n"
            "from trading_bot.management.store import ManagementStore\n"
            "from trading_bot.management import schema\n"
            "store = ManagementStore(sys.argv[1], 'demo', sys.argv[2]).open()\n"
            "body = json_body = __import__('json').loads(sys.argv[3])\n"
            "store.write(run_id='run-1', events=[], status=body, heartbeat_at=body['heartbeat_at'])\n"
            "os._exit(0)\n"  # No close: WAL and lock left as after a crash.
        )
        subprocess.run([sys.executable, "-c", code, str(self.runtime), INSTANCE,
                        json.dumps(status_body())], check=True, timeout=60)
        self.assertEqual(self.recorded()[0]["lifecycle"], schema.RUNNING)
        self.assertEqual(self.reader().process("demo", INSTANCE), "not_running")
        result = schema.assess(self.recorded()[0], process="not_running")
        self.assertEqual((result["availability"], result["position"]), ("stale", "unknown"))


class FakeStore:
    def __init__(self, *, fail=None, block=None):
        self.fail, self.block = fail, block
        self.writes = []
        self.closed = False

    def open(self):
        return self

    def write(self, **write):
        if self.block is not None:
            self.block.wait(10)
        if self.fail is not None:
            raise self.fail
        self.writes.append(write)

    def close(self):
        self.closed = True


class PublisherTests(RuntimeDir):
    def publisher(self, factory, **options):
        publisher = ManagementPublisher(factory, run_id="run-1", **options)
        self.addCleanup(publisher.close)
        return publisher

    def test_a_full_queue_drops_and_counts_events_without_blocking(self):
        publisher = self.publisher(
            lambda: ManagementStore(self.runtime, "demo", INSTANCE), capacity=2)
        accepted = [publisher.event("cycle.skipped", {"reason": f"r{i}"}) for i in range(4)]
        self.assertEqual(accepted, [True, True, False, False])
        publisher.status(status_body())
        publisher.start()
        publisher.close()
        status, events = self.recorded()
        self.assertEqual([entry["seq"] for entry in events], [1, 2])  # 3 and 4: a visible gap.
        self.assertEqual(status["publisher"], {"dropped_events": 2, "write_failures": 0})

    def test_a_failed_snapshot_is_never_refreshed_by_a_later_heartbeat(self):
        """Deterministic writer passes (``_flush``) instead of the thread's timing."""
        class Flaky:
            def __init__(self, store):
                self.store, self.fail = store, False

            def write(self, **write):
                if self.fail:
                    raise sqlite3.OperationalError("disk I/O error")
                return self.store.write(**write)

        store = Flaky(self.store())
        publisher = ManagementPublisher(lambda: store, run_id="run-1", heartbeat_interval=30.0)
        flat = status_body(position={"state": "flat", "side": None, "unowned_positions": 0})
        opened = status_body(phase="open",
                             position={"state": "open", "side": "BUY", "unowned_positions": 0})
        publisher.status(flat)
        publisher._flush(store)
        first_beat = self.recorded()[0]["heartbeat_at"]
        # The trading state changes to open, but that write fails.
        publisher.status(opened)
        publisher.event("order.confirmed", {"operation": "open", "direction": "BUY",
                                            "confirmed_by": "broker_confirmation"})
        store.fail = True
        publisher._flush(store)
        stale = self.recorded()[0]
        self.assertEqual((stale["position"]["state"], stale["heartbeat_at"]), ("flat", first_beat))
        self.assertEqual(schema.assess(stale, now=schema.parse_time(first_beat)
                                       + timedelta(seconds=91))["position"], "unknown")
        # Storage recovers; no further trading transition. A due heartbeat pass must
        # write the unwritten open snapshot, not refresh the old flat one.
        store.fail = False
        with patch("trading_bot.management.publisher._monotonic", return_value=10.0**9):
            publisher._flush(store)
        status, events = self.recorded()
        self.assertEqual((status["position"]["state"], status["phase"]), ("open", "open"))
        self.assertEqual(schema.assess(status)["position"], "open")
        self.assertEqual(status["publisher"]["write_failures"], 1)
        self.assertEqual(events, [])  # The failed write's events are not replayed.

    def test_write_failures_disable_publishing_without_retries_or_raising(self):
        store = FakeStore(fail=sqlite3.OperationalError("disk I/O error"))
        publisher = self.publisher(lambda: store, max_failures=1)
        with self.assertLogs("trading_bot.management", level="WARNING") as logs:
            publisher.start()
            publisher.event("lifecycle.running", {})
            for _ in range(100):
                if publisher.disabled:
                    break
                time.sleep(0.01)
        self.assertEqual(publisher.disabled, "store_write_failed")
        self.assertIn("Management publishing disabled reason=store_write_failed", logs.output[0])
        self.assertFalse(publisher.event("lifecycle.running", {}))  # Nothing queued any more.
        self.assertEqual(publisher.write_failures, 1)
        self.assertTrue(store.closed)

    def test_an_unavailable_store_disables_publishing(self):
        with self.assertLogs("trading_bot.management", level="WARNING") as logs:
            publisher = self.publisher(lambda: ManagementStore(self.runtime, "demo", "../x"))
            publisher.start()
            publisher.close()
        self.assertEqual(publisher.disabled, "invalid_instance_id")
        self.assertIn("trading continues", logs.output[0])

    def test_close_is_bounded_when_the_store_hangs(self):
        release = threading.Event()
        publisher = self.publisher(lambda: FakeStore(block=release), close_timeout=0.2)
        self.addCleanup(release.set)  # Runs before the publisher's cleanup.
        publisher.start()
        publisher.event("lifecycle.running", {})
        started = time.monotonic()
        with self.assertLogs("trading_bot.management", level="WARNING") as logs:
            publisher.close()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertIn("did not finish within 0.2 seconds", logs.output[0])
        self.assertTrue(publisher._thread.daemon)

    def test_the_heartbeat_advances_while_the_trading_thread_is_idle(self):
        publisher = self.publisher(lambda: ManagementStore(self.runtime, "demo", INSTANCE),
                                   heartbeat_interval=0.05)
        publisher.start()
        publisher.status(status_body())
        beats = set()
        for _ in range(200):
            status = self.reader().status("demo", INSTANCE)
            if status is not None:
                beats.add(status["heartbeat_at"])
            if len(beats) >= 3:
                break
            time.sleep(0.02)
        self.assertGreaterEqual(len(beats), 3)


class Recorder(Monitor):
    """Collects the order reports of an engine."""

    def __init__(self):
        self.calls = []

    def submitted(self, *args, **kwargs):
        self.calls.append(("submitted", args, kwargs))

    def confirmed(self, *args, **kwargs):
        self.calls.append(("confirmed", args, kwargs))


class EngineIntegrationTests(RuntimeDir):
    """The real engine publishes its own transitions; trading is unchanged by them."""

    def run_managed(self, signals, *extra, expect=None, **options):
        run = Harness(self, signals, **options)
        run.run("--management-dir", str(self.runtime), *extra, expect=expect)
        return run

    def default_store(self):
        """Redirect the default runtime directory to a fresh one; self.runtime names it."""
        home = Path(self._tmp.name) / "state"
        redirected = patch.dict(os.environ, {"XDG_STATE_HOME": str(home)})
        redirected.start()
        self.addCleanup(redirected.stop)
        self.runtime = home / "trading-bot" / "management"
        self.assertEqual(self.runtime, default_runtime_dir())
        return home

    def test_a_default_run_publishes_the_same_as_an_explicit_one(self):
        records = []
        home = self.default_store()
        for flags in ((), ("--management",)):
            with self.subTest(flags=flags):
                run = Harness(self, [BUY, HOLD, FLAT, HOLD])
                run.run(*flags)
                self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
                status, events = self.recorded()
                self.assertEqual(status["lifecycle"], "stopped")
                records.append((
                    [(entry["type"], entry["fields"]) for entry in events], status["position"]["state"],
                    status["orders"], {k: v for k, v in status["instance"].items()
                                       if k not in ("run_id", "started_at")}))
                shutil.rmtree(home)
        self.assertIn("order.confirmed", [name for name, _ in records[0][0]])
        self.assertEqual(records[0], records[1])

    def test_an_opted_out_run_creates_and_modifies_no_records(self):
        home = self.default_store()
        run = Harness(self, [BUY, FLAT])
        with patch.object(ManagementPublisher, "start", side_effect=AssertionError("no thread")):
            run.run("--no-management")
        self.assertIs(type(run.execution.monitor), Monitor)
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
        self.assertFalse(home.exists())
        # The records of an earlier run stay exactly as they are.
        Harness(self, [BUY]).run()

        def contents():
            return {path: (path.stat().st_mtime_ns, path.read_bytes())
                    for path in home.rglob("*") if path.is_file()}

        before = contents()
        self.assertTrue(before)
        Harness(self, [BUY, FLAT]).run("--no-management")
        self.assertEqual(contents(), before)

    def test_a_read_only_diagnostic_never_replaces_a_halted_trading_record(self):
        """PR #44 review: the unresolved-order warning of a halted run must survive."""
        self.default_store()
        trading = Harness(self, [BUY])
        trading.broker.mutation_error = RuntimeError("connection reset")
        trading.run(expect=ExecutionHalted)
        halted, events = self.recorded()
        self.assertEqual(halted["lifecycle"], "halted")
        self.assertIs(halted["orders"]["outcome_uncertain"], True)
        self.assertEqual(schema.assess(halted)["position"], "uncertain")

        diagnostic = Harness(self, [None, None])
        diagnostic.run("--read-only")
        self.assertEqual(self.recorded(), (halted, events))
        status, own_events = self.recorded(instance=f"{INSTANCE}-readonly")
        self.assertEqual((status["lifecycle"], status["instance"]["read_only"]), ("stopped", True))
        self.assertEqual(types(own_events)[0], "lifecycle.starting")
        self.assertNotEqual(status["instance"]["run_id"], halted["instance"]["run_id"])

    def test_concurrent_trading_and_read_only_runs_both_publish(self):
        self.default_store()
        holder = self.store(instance=f"{INSTANCE}-readonly")  # A diagnostic in progress.
        run = Harness(self, [BUY])
        run.run()
        self.assertNotIn("Management publishing disabled", run.output)
        self.assertEqual(self.recorded()[0]["lifecycle"], "stopped")
        holder.close()
        self.store()  # A trading run in progress.
        diagnostic = Harness(self, [None])
        diagnostic.run("--read-only")
        self.assertNotIn("Management publishing disabled", diagnostic.output)
        self.assertIs(self.recorded(instance=f"{INSTANCE}-readonly")[0]["instance"]["read_only"], True)

    def test_an_explicit_instance_id_is_used_unchanged_for_read_only_runs(self):
        self.default_store()
        Harness(self, [None]).run("--read-only", "--instance-id", "diagnostic")
        self.assertEqual([entry["instance_id"] for entry in self.reader().instances()], ["diagnostic"])

    def test_default_publishing_failures_never_change_trading(self):
        baseline = Harness(self, [BUY, HOLD, FLAT, BUY])
        baseline.run("--no-management")

        def shared(home):
            self.runtime.mkdir(parents=True)
            self.runtime.chmod(0o755)

        def in_use(home):
            self.store()

        def unwritable(home):
            home.write_text("a file, not a directory")

        cases = {"runtime_directory_not_private": shared, "instance_in_use": in_use,
                 "runtime_directory_unavailable": unwritable}
        for reason, prepare in cases.items():
            with self.subTest(reason=reason):
                self.setUp()
                prepare(self.default_store())
                run = Harness(self, [BUY, HOLD, FLAT, BUY])
                run.run()
                self.assertEqual((run.orders, run.seen), (baseline.orders, baseline.seen))
                self.assertEqual(run.output.count("Management publishing disabled"), 1)
                self.assertIn(f"Management publishing disabled reason={reason}", run.output)
        with self.subTest(reason="unsupported platform"), \
                patch("trading_bot.management.store.fcntl", None):
            self.setUp()
            home = self.default_store()
            run = Harness(self, [BUY, HOLD, FLAT, BUY])
            run.run()
            self.assertEqual((run.orders, run.seen), (baseline.orders, baseline.seen))
            self.assertIn("reason=management_platform_unsupported", run.output)
            self.assertFalse(home.exists())
        with self.subTest(reason="no home directory"), \
                patch("trading_bot.management.monitor.default_runtime_dir",
                      side_effect=RuntimeError("no home")):
            run = Harness(self, [BUY, HOLD, FLAT, BUY])
            with self.assertLogs("trading_bot.management", level="WARNING") as logs:
                execution = run.build()
            self.assertIs(type(execution.monitor), Monitor)
            self.assertIn("reason=monitor_setup_failed", logs.output[0])

    def test_submitted_and_confirmed_orders_are_distinct_events(self):
        run = self.run_managed([BUY, HOLD, FLAT, HOLD])
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
        status, events = self.recorded()
        # Each confirmation is found while waiting for the following boundary.
        self.assertEqual(types(events), [
            "lifecycle.starting", "lifecycle.running", "signal.changed", "order.requested",
            "order.submitted", "order.confirmed", "signal.changed", "signal.changed",
            "order.requested", "order.submitted", "order.confirmed", "signal.changed",
            "lifecycle.stopped"])
        self.assertEqual(of_type(events, "order.requested"), [
            {"operation": "open", "direction": "BUY", "reversal": False},
            {"operation": "close", "direction": None, "reversal": False}])
        self.assertEqual(of_type(events, "order.submitted")[0], {
            "operation": "open", "direction": "BUY", "reversal": False,
            "awaiting": "broker_confirmation"})
        self.assertEqual(of_type(events, "order.confirmed"), [
            {"operation": "open", "direction": "BUY", "confirmed_by": "broker_confirmation"},
            {"operation": "close", "direction": None, "confirmed_by": "broker_confirmation"}])
        self.assertEqual(of_type(events, "signal.changed")[1]["previous"], "BUY")
        self.assertEqual(of_type(events, "lifecycle.stopped"), [{
            "reason": "cycles_complete", "lifecycle": "stopped", "owned_positions": 0,
            "pending_orders": 0, "outcome_uncertain": False}])
        self.assertEqual((status["lifecycle"], status["position"]["state"], status["phase"]),
                         ("stopped", "flat", "flat"))
        self.assertEqual(status["instance"]["environment"], "demo")
        self.assertEqual(len({entry["run_id"] for entry in events}), 1)

    def test_requested_orders_report_withdrawn_and_uncertain_outcomes(self):
        # The LIVE gate answers (None, None) when the cycle expired during its checks.
        run = Harness(self, [BUY])
        run.broker.createPosition = lambda epic, direction, size: (None, None)
        run.run("--management-dir", str(self.runtime))
        _, events = self.recorded()
        self.assertEqual(of_type(events, "order.requested"),
                         [{"operation": "open", "direction": "BUY", "reversal": False}])
        self.assertEqual(of_type(events, "order.not_sent"), [
            {"operation": "open", "direction": "BUY", "reason": "cycle_expired"}])
        self.assertNotIn("order.submitted", types(events))

        # A request that fails unexpectedly: requested, never submitted, halted uncertain.
        shutil.rmtree(self.runtime)
        run = Harness(self, [BUY])
        run.broker.mutation_error = RuntimeError("connection reset")
        run.run("--management-dir", str(self.runtime), expect=ExecutionHalted)
        _, events = self.recorded()
        self.assertEqual(types(events)[-3:],
                         ["order.requested", "trading.halted", "lifecycle.stopped"])
        self.assertIs(of_type(events, "trading.halted")[0]["outcome_uncertain"], True)
        self.assertNotIn("order.submitted", types(events))

    def test_confirmations_between_boundaries_publish_consistent_snapshots(self):
        published = []

        def record_event(publisher, event_type, fields, _original=ManagementPublisher.event):
            published.append(("event", event_type))
            return _original(publisher, event_type, fields)

        def record_status(publisher, snapshot, _original=ManagementPublisher.status):
            published.append(("status", snapshot))
            return _original(publisher, snapshot)

        def stop(run, index):
            if index == 3:  # After the wait confirmed the close: no further cycle.
                signal.raise_signal(signal.SIGTERM)

        with patch.object(ManagementPublisher, "event", autospec=True, side_effect=record_event), \
                patch.object(ManagementPublisher, "status", autospec=True,
                             side_effect=record_status):
            run = self.run_managed([BUY, HOLD, FLAT], on_boundary=stop,
                                   boundaries=[run_boundary(i) for i in range(4)],
                                   expect=SystemExit)
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
        confirmed = [published[index + 1][1] for index, item in enumerate(published)
                     if item == ("event", "order.confirmed")]
        self.assertEqual(
            [(snap["phase"], snap["orders"]["pending_entries"], snap["orders"]["pending_exits"],
              snap["position"]["state"], snap["position"]["owned_positions"])
             for snap in confirmed],
            [("open", 0, 0, "open", 1), ("flat", 0, 0, "flat", 0)])
        status, _ = self.recorded()
        self.assertEqual((status["orders"]["pending_exits"], status["position"]["state"]),
                         (0, "flat"))

    def interrupt_confirmation_report(self, signals, operation):
        """Stop after ``operation`` is reconciled (ownership recorded, no longer pending)
        but before the monitor hears of its confirmation."""
        def interrupted(execution, entry, _original=engine.SinglePositionExecution._confirmed):
            if entry["operation"] == operation:
                raise ShutdownRequested(signal.SIGTERM)
            return _original(execution, entry)

        with patch.object(engine.SinglePositionExecution, "_confirmed", autospec=True,
                          side_effect=interrupted):
            return self.run_managed(signals, expect=SystemExit)

    def test_an_open_reconciled_before_its_report_is_not_published_as_flat(self):
        run = self.interrupt_confirmation_report([BUY, HOLD], "open")
        self.assertEqual((run.raised.code, run.orders), (143, [("open", BUY)]))
        self.assertIn("strategy_owned_positions=1 pending_orders=0", run.output)
        status, events = self.recorded()
        self.assertNotIn("order.confirmed", types(events))
        self.assertEqual(
            (status["phase"], status["position"]["owned_positions"],
             status["orders"]["pending_entries"], status["position"]["state"],
             status["position"]["side"], status["position"]["verified_at"]),
            ("open", 1, 0, "unknown", None, None))
        result = schema.assess(status)
        self.assertEqual((result["availability"], result["position"]), ("stopped", "unknown"))
        self.assertIn("position_state_inconsistent", result["reasons"])

    def test_a_close_reconciled_before_its_report_is_not_published_as_open(self):
        run = self.interrupt_confirmation_report([BUY, HOLD, FLAT, HOLD], "close")
        self.assertEqual((run.raised.code, run.orders), (143, [("open", BUY), ("close", "deal-1")]))
        self.assertIn("strategy_owned_positions=0 pending_orders=0", run.output)
        status, events = self.recorded()
        self.assertEqual([fields["operation"] for fields in of_type(events, "order.confirmed")],
                         ["open"])
        self.assertEqual(
            (status["phase"], status["position"]["owned_positions"],
             status["orders"]["pending_exits"], status["position"]["state"],
             status["position"]["side"]),
            ("flat", 0, 0, "unknown", None))
        result = schema.assess(status)
        self.assertEqual(result["position"], "unknown")  # Never flat from the count alone.
        self.assertIn("position_state_inconsistent", result["reasons"])

    def test_an_interrupted_ownership_update_keeps_the_order_pending(self):
        def interrupted(ownership, entry):
            raise ShutdownRequested(signal.SIGTERM)  # Before ownership is recorded.

        with patch.object(engine.Ownership, "reconciled", autospec=True, side_effect=interrupted):
            run = self.run_managed([BUY, HOLD], expect=SystemExit)
        self.assertEqual((run.raised.code, run.orders), (143, [("open", BUY)]))
        self.assertIn("strategy_owned_positions=0 pending_orders=1", run.output)
        self.assertIn("1 acknowledged order(s) are not yet confirmed", run.output)
        status, events = self.recorded()
        self.assertNotIn("order.confirmed", types(events))
        self.assertEqual(of_type(events, "lifecycle.stopped")[0]["pending_orders"], 1)
        self.assertEqual((status["orders"]["pending_entries"], status["position"]["state"]),
                         (1, "flat"))
        self.assertEqual(schema.assess(status)["position"], "changing")

    def test_a_failed_ownership_update_is_reconciled_again_without_a_new_order(self):
        calls = []

        def fail_once(ownership, entry, _original=engine.Ownership.reconciled):
            calls.append(entry["operation"])
            if len(calls) == 1:
                raise RuntimeError("callback failed")
            return _original(ownership, entry)

        with patch.object(engine.Ownership, "reconciled", autospec=True, side_effect=fail_once):
            # A failed wait is not a completed cycle: three cycles use four boundaries.
            run = self.run_managed([BUY, BUY, HOLD], "--cycles", "3",
                                   boundaries=[run_boundary(i) for i in range(4)])
        self.assertEqual(run.orders, [("open", BUY)])  # Never resubmitted.
        self.assertEqual(calls, ["open", "open"])
        self.assertIn("Scheduled cycle failed", run.output)
        self.assertEqual([side for _, side in run.seen], [None, BUY, BUY])
        status, events = self.recorded()
        self.assertEqual(of_type(events, "order.confirmed"), [
            {"operation": "open", "direction": "BUY", "confirmed_by": "broker_confirmation"}])
        self.assertEqual((status["orders"]["pending_entries"], status["position"]["owned_positions"]),
                         (0, 1))

    def test_pending_orders_are_shown_as_pending_not_as_positions(self):
        snapshots = []
        broker = Broker(None)
        broker.lag = True
        run = self.run_managed(
            [BUY, BUY], broker=broker,
            on_boundary=lambda run, index: snapshots.append(run.execution.monitor.snapshot()))
        self.assertEqual(run.orders, [("open", BUY)])
        pending = snapshots[1]
        self.assertEqual((pending["phase"], pending["orders"]["pending_entries"]),
                         ("entry_pending", 1))
        self.assertEqual(pending["position"]["state"], "flat")  # Verified flat before the order.
        self.assertEqual(schema.assess({**pending, "heartbeat_at": pending["updated_at"]})["position"],
                         "changing")
        status, events = self.recorded()
        self.assertNotIn("order.confirmed", types(events))
        self.assertEqual(of_type(events, "cycle.skipped"), [
            {"reason": "order_confirmation_pending",
             "boundary": schema.iso(run.boundaries[1])}])
        self.assertEqual(of_type(events, "lifecycle.stopped")[0]["pending_orders"], 1)
        self.assertEqual(status["orders"]["pending_entries"], 1)

    def test_a_halt_is_recorded_with_its_fixed_reason(self):
        run = self.run_managed(["LONG"], expect=ExecutionHalted)
        status, events = self.recorded()
        self.assertEqual(of_type(events, "trading.halted"), [
            {"reason": "invalid_strategy_target", "phase": "halted", "outcome_uncertain": False}])
        self.assertEqual(of_type(events, "lifecycle.stopped")[0]["lifecycle"], "halted")
        self.assertEqual((status["lifecycle"], status["halt_reason"]),
                         ("halted", "invalid_strategy_target"))
        self.assertEqual(run.orders, [])

    def test_an_uncertain_order_outcome_is_recorded(self):
        broker = Broker(None)
        broker.mutation_error = RuntimeError("connection reset token=secret-value")
        self.run_managed([BUY], broker=broker, expect=ExecutionHalted)
        status, events = self.recorded()
        self.assertEqual(of_type(events, "trading.halted")[0]["outcome_uncertain"], True)
        self.assertEqual(of_type(events, "lifecycle.stopped")[0]["outcome_uncertain"], True)
        self.assertTrue(status["orders"]["outcome_uncertain"])
        self.assertEqual(schema.assess(status)["position"], "uncertain")

    def test_shutdown_is_recorded(self):
        def stop(run, index):
            if index == 1:
                signal.raise_signal(signal.SIGTERM)

        run = self.run_managed([BUY, HOLD], on_boundary=stop, expect=SystemExit)
        self.assertEqual(run.raised.code, 143)
        status, events = self.recorded()
        self.assertEqual(of_type(events, "lifecycle.stopped")[0]["reason"], "shutdown_requested")
        self.assertEqual(of_type(events, "lifecycle.stopped")[0]["owned_positions"], 1)
        self.assertEqual((status["lifecycle"], status["position"]["state"]), ("stopped", "open"))

    def test_skipped_cycles_failures_and_recovery_are_recorded(self):
        def events_at(run, index):
            if index == 1:
                run.broker.unavailable = "connection_failed"

        def fail(run):
            if run.decisions == 2:
                raise RuntimeError("secret-token-in-exception")

        run = self.run_managed([None, BUY, BUY], on_boundary=events_at, signal_hook=fail,
                               boundaries=None)
        _, events = self.recorded()
        self.assertEqual(of_type(events, "cycle.skipped")[0]["reason"], "signal_unavailable")
        self.assertEqual(of_type(events, "recovery.paused"),
                         [{"reason": "connection_failed", "phase": "scheduled"}])
        self.assertEqual(of_type(events, "recovery.resumed"),
                         [{"phase": "scheduled", "pending_orders": 0}])
        self.assertEqual(of_type(events, "cycle.failed"), [{"boundary": None}])
        self.assertEqual(run.orders, [])

    def test_market_status_comes_only_from_the_trading_schedule(self):
        run = Harness(self, [HOLD], days=5)
        run.broker.is_market_open = lambda: False
        run.broker.wait_until_open = lambda **kwargs: None
        run.run("--management-dir", str(self.runtime))
        _, events = self.recorded()
        self.assertEqual(of_type(events, "market.status"), [
            {"status": "closed", "source": "trading_schedule"},
            {"status": "open", "source": "trading_schedule"}])
        # Without a closed schedule, a missing candle is never reported as a closed market.
        self.setUp()
        self.run_managed([None])
        self.assertEqual(of_type(self.recorded()[1], "market.status"), [])

    def test_nothing_private_is_persisted(self):
        traded = self.run_managed([BUY, HOLD, FLAT, HOLD])  # Deal IDs and order references.
        self.assertEqual(traded.orders, [("open", BUY), ("close", "deal-1")])

        def fail(run):
            if run.decisions == 2:
                raise RuntimeError("password=hunter2")

        broker = Broker(None)
        broker.add("manual-deal-7")  # An unowned position on the instrument.
        run = self.run_managed([BUY, None], "--instance-id", INSTANCE, broker=broker,
                               signal_hook=fail)
        self.assertEqual(run.orders, [])  # The unowned position blocks the entry.
        stored = b"".join(path.read_bytes() for path in self.runtime.rglob("*") if path.is_file())
        for private in (b"manual-deal-7", b"hunter2", b"password", b"ref-", b"deal-", b"dealId",
                        b"dealReference", b"accountId", b"CST", b"X-SECURITY"):
            self.assertNotIn(private, stored)
        status, _ = self.recorded()
        self.assertEqual(status["position"]["unowned_positions"], 1)
        self.assertIn("unowned_positions_on_instrument",
                      schema.assess({**status, "lifecycle": schema.RUNNING})["reasons"])

    def test_storage_failures_never_change_trading(self):
        baseline = Harness(self, [BUY, HOLD, FLAT, BUY])
        baseline.run("--no-management")
        failures = (
            patch.object(ManagementStore, "write", side_effect=sqlite3.OperationalError("locked")),
            patch.object(ManagementStore, "open", side_effect=OSError("read-only file system")),
            patch.object(ExecutionMonitor, "snapshot", side_effect=RuntimeError("bug")),
            patch.object(ManagementPublisher, "event", side_effect=MemoryError()),
        )
        for failure in failures:
            with self.subTest(failure=failure.attribute), failure:
                run = self.run_managed([BUY, HOLD, FLAT, BUY])
                self.assertEqual(run.orders, baseline.orders)
                self.assertEqual(run.seen, baseline.seen)

    def test_a_second_process_with_the_same_instance_trades_but_cannot_write(self):
        holder = self.store()
        holder.write(run_id="run-0", events=[], status=status_body(run_id="run-0"))
        run = self.run_managed([BUY, FLAT])
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
        self.assertIn("Management publishing disabled reason=instance_in_use", run.output)
        status, events = self.recorded()
        self.assertEqual((status["instance"]["run_id"], events), ("run-0", []))
        # A distinct instance ID, or the other environment, is isolated.
        run = self.run_managed([BUY], "--instance-id", "second")
        self.assertEqual(self.recorded("demo", "second")[0]["lifecycle"], "stopped")

    def test_an_unsupported_platform_disables_publishing_only(self):
        baseline = Harness(self, [BUY, FLAT])
        baseline.run("--no-management")
        for name, value in (("fcntl", None), ("_NOFOLLOW", None)):
            with self.subTest(missing=name), \
                    patch(f"trading_bot.management.store.{name}", value):
                run = self.run_managed([BUY, FLAT])
                self.assertEqual(run.orders, baseline.orders)
                self.assertIn("Management publishing disabled "
                              "reason=management_platform_unsupported", run.output)
                self.assertFalse(self.runtime.exists())  # No insecure fallback files.

    def test_live_orders_are_reported_confirmed_by_the_gate(self):
        harness = Harness(self, [BUY])
        harness.flags = (*harness.flags, "--REAL")
        execution = harness.build()
        recorder = Recorder()
        execution.monitor = recorder
        execution._submitted("open", BUY)
        self.assertEqual(recorder.calls, [
            ("submitted", ("open", BUY), {"reversal": False, "awaiting": "none"}),
            ("confirmed", ("open", BUY), {"confirmed_by": "live_gate"})])


class StartupReached(BaseException):
    """Raised instead of authenticating: a run that starts, then stops."""


class EntryPointTests(RuntimeDir):
    """Every order-capable strategy, by tb-trade and by its legacy command."""

    KEYS = tuple(s.key for s in registry.with_mode(registry.DEMO))

    def setUp(self):
        super().setUp()
        self.home = Path(self._tmp.name) / "state"
        redirected = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.home)})
        redirected.start()
        self.addCleanup(redirected.stop)
        self.runtime = default_runtime_dir()

    def start(self, key, *flags, legacy=False, expect=StartupReached):
        """Run the entry point up to the mocked broker startup; return (startups, stderr)."""
        name = f"trading_bot.strategies.{key.replace('-', '_')}"
        module = importlib.import_module(name)
        with patch.object(module, "create_trading_api", side_effect=StartupReached) as startup, \
                patch("sys.argv", [f"trading-bot-{key}", *flags]), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err, \
                self.assertRaises(expect):
            if legacy:
                module.main()
            else:
                trade.main(["--strategy", key, *flags])
        return startup.call_count, err.getvalue()

    def test_default_demo_live_and_read_only_runs_publish(self):
        self.assertEqual(len(self.KEYS), 5)
        for key in self.KEYS:
            for legacy in (False, True):
                for flags, environment, read_only in (((), "demo", False), (("--REAL",), "live", False),
                                                      (("--read-only",), "demo", True)):
                    with self.subTest(key=key, legacy=legacy, flags=flags):
                        self.start(key, *flags, legacy=legacy)
                        instance = f"{key}-eurusd" + ("-readonly" if read_only else "")
                        status, events = self.recorded(environment, instance)
                        self.assertEqual(types(events), ["lifecycle.starting", "lifecycle.stopped"])
                        self.assertEqual(status["instance"]["strategy"], key.replace("-", "_"))
                        self.assertIs(status["instance"]["read_only"], read_only)
                        shutil.rmtree(self.home)

    def test_opted_out_runs_record_nothing(self):
        for key in self.KEYS:
            for legacy in (False, True):
                for flags in ((), ("--REAL",), ("--read-only",)):
                    with self.subTest(key=key, legacy=legacy, flags=flags):
                        self.assertEqual(
                            self.start(key, "--no-management", *flags, legacy=legacy)[0], 1)
                        self.assertFalse(self.home.exists())

    def test_custom_directory_and_instance_with_and_without_the_explicit_switch(self):
        custom = Path(self._tmp.name) / "custom"
        for key in self.KEYS:
            for switch in ((), ("--management",)):
                with self.subTest(key=key, switch=switch):
                    self.start(key, *switch, "--management-dir", str(custom), "--instance-id", "own")
                    status = ManagementReader(custom).status("demo", "own")
                    self.assertEqual(status["instance"]["strategy"], key.replace("-", "_"))
                    self.assertFalse(self.home.exists())
                    shutil.rmtree(custom)

    def test_the_legacy_hma_backtest_records_nothing(self):
        from trading_bot.strategies import hma

        with patch("sys.argv", ["trading-bot-hma", "--backtest"]), \
                patch("trading_bot.backtesting.cli.execute", return_value=0) as execute, \
                patch.object(engine, "monitor_for", side_effect=AssertionError("no publishing")):
            hma.main()
        execute.assert_called_once()
        self.assertFalse(self.home.exists())

    def test_conflicting_options_stop_before_startup_and_record_nothing(self):
        custom = Path(self._tmp.name) / "custom"
        for key in self.KEYS:
            for flags, message in (
                    (("--management", "--no-management"), "not allowed with argument"),
                    (("--no-management", "--management-dir", str(custom)),
                     "--management-dir is not allowed with --no-management"),
                    (("--instance-id", "own", "--no-management"),
                     "--instance-id is not allowed with --no-management")):
                with self.subTest(key=key, flags=flags):
                    startups, err = self.start(key, *flags, expect=SystemExit)
                    self.assertEqual(startups, 0)
                    self.assertIn(message, err)
                    self.assertFalse(self.home.exists() or custom.exists())


class PlatformTests(unittest.TestCase):
    def test_imports_and_reads_work_without_posix_only_facilities(self):
        """Simulates native Windows: no fcntl, os.O_NOFOLLOW, os.getuid or os.fchmod."""
        code = (
            "import os, sys, tempfile\n"
            "sys.modules['fcntl'] = None\n"
            "for name in ('O_NOFOLLOW', 'getuid', 'fchmod'):\n"
            "    delattr(os, name)\n"
            "import trading_bot.execution.single_position\n"
            "import trading_bot.strategies.hma\n"
            "from trading_bot.management import store\n"
            "from trading_bot.tools import manage\n"
            "assert not store.platform_supported()\n"
            "runtime = os.path.join(tempfile.mkdtemp(), 'runtime')\n"
            "try:\n"
            "    store.ManagementStore(runtime, 'demo', 'hma-eurusd').open()\n"
            "except store.StoreUnavailable as error:\n"
            "    assert error.reason == 'management_platform_unsupported', error.reason\n"
            "else:\n"
            "    raise AssertionError('writer opened without its protections')\n"
            "assert not os.path.exists(runtime)\n"
            "assert store.process_state(os.path.join(runtime, 'x.lock')) == 'unknown'\n"
            "assert manage.main(['--runtime-dir', runtime, 'list']) == 0\n"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No recorded instances.", result.stdout)


class InterfaceTests(RuntimeDir):
    def setUp(self):
        super().setUp()
        store = self.store()
        store.write(run_id="run-1", events=[event(1), event(2, "lifecycle.running")],
                    status=status_body(), heartbeat_at=schema.iso(schema.utc_now()))
        self.interface = ManagementInterface(self.reader())

    def test_requests_are_typed_and_control_commands_are_reserved(self):
        for data, code in (({"command": "request_stop"}, "invalid_request"),  # No target (issue #39).
                           ({"command": "close_position"}, "command_not_implemented"),
                           ({"command": "drop_tables"}, "unknown_command"),
                           ({"command": "get_status", "account": "x"}, "invalid_request"),
                           ({"command": "get_events", "limit": 10**6}, "invalid_request"),
                           ({"command": "ping", "version": 2}, "unsupported_contract_version")):
            with self.subTest(data=data):
                response = self.interface.handle(data)
                self.assertEqual((response.ok, response.error), (False, code))
        malformed = ({"command": ["get_status"]}, {"command": {"name": "get_status"}},
                     {"command": None}, {"command": 7}, {}, [], "get_status", None,
                     {"command": "get_status", "environment": ["demo"]},
                     {"command": "get_status", "environment": {"demo": 1}},
                     {"command": "get_status", "instance_id": ["x"]},
                     {"command": "get_events", "limit": "10"},
                     {"command": "get_events", "limit": True},
                     {"command": "get_events", "after_id": 1.5},
                     {"command": "get_events", "after_id": -1},
                     {"command": "ping", "version": "1"}, {"command": "ping", "version": True},
                     {"command": "ping", 1: "x"})
        for data in malformed:
            with self.subTest(data=data):
                response = self.interface.handle(data)
                self.assertEqual((response.ok, response.error), (False, "invalid_request"))
        request = ControlRequest.from_dict({"command": "get_events", "limit": 1})
        self.assertEqual((request.command, request.limit), (Command.GET_EVENTS, 1))
        with self.assertRaises(ContractError):
            ControlRequest(command=Command.GET_STATUS, instance_id="../x")

    def test_status_and_events_of_the_recorded_instance(self):
        response = self.interface.handle({"command": "get_status"}).to_dict()
        self.assertTrue(response["ok"])
        self.assertEqual(response["data"]["process"], "running")
        self.assertEqual(response["data"]["assessment"]["health"], "healthy")
        events = self.interface.handle({"command": "get_events", "limit": 1}).data["events"]
        self.assertEqual(types(events), ["lifecycle.running"])
        after = self.interface.handle({"command": "get_events", "after_id": events[0]["id"] - 1})
        self.assertEqual(types(after.data["events"]), ["lifecycle.running"])

    def test_selection_is_never_guessed(self):
        self.store("live").write(run_id="run-2", events=[],
                                 status=status_body(environment="live", run_id="run-2"))
        self.assertEqual(self.interface.handle({"command": "get_status"}).error, "instance_ambiguous")
        live = self.interface.handle({"command": "get_status", "environment": "live"})
        self.assertEqual(live.data["status"]["instance"]["run_id"], "run-2")
        missing = self.interface.handle({"command": "get_status", "instance_id": "none"})
        self.assertEqual(missing.error, "instance_not_found")

    def test_a_separate_reader_process_needs_no_credentials_or_broker(self):
        code = (
            "import os, sys\n"
            "def audit(event, args):\n"
            "    if event in {'socket.connect', 'socket.getaddrinfo'}:\n"
            "        raise RuntimeError('network blocked')\n"
            "    if event == 'open' and isinstance(args[0], str) \\\n"
            "            and os.path.basename(args[0]).startswith('.env'):\n"
            "        raise RuntimeError('credentials blocked')\n"
            "sys.addaudithook(audit)\n"
            "from trading_bot.tools import manage\n"
            "status = manage.main(['--runtime-dir', sys.argv[1], '--json', 'status'])\n"
            "manage.main(['--runtime-dir', sys.argv[1], 'events', '--limit', '5'])\n"
            "loaded = [m for m in ('requests', 'dotenv', 'trading_bot.api', 'trading_bot.risk',\n"
            "                      'trading_bot.execution') if m in sys.modules]\n"
            "assert not loaded, loaded\n"
            "sys.exit(status)\n"
        )
        result = subprocess.run([sys.executable, "-c", code, str(self.runtime)],
                                capture_output=True, text=True, timeout=60, cwd=self._tmp.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        response = json.loads(result.stdout[:result.stdout.rindex("}") + 1])
        self.assertEqual(response["data"]["status"]["lifecycle"], "running")
        self.assertEqual(response["data"]["process"], "running")  # This process holds the lock.
        self.assertIn("lifecycle.running", result.stdout)

    def test_cli_reports_errors_with_fixed_codes(self):
        from trading_bot.tools import manage

        with patch("sys.stderr") as stderr, patch("sys.stdout"):
            status = manage.main(["--runtime-dir", str(self.runtime), "status", "--instance", "none"])
        self.assertEqual(status, 1)
        self.assertIn("instance_not_found", "".join(call.args[0] for call in stderr.write.call_args_list))


class ArgumentTests(unittest.TestCase):
    def test_management_options_are_validated_before_any_broker_access(self):
        args = arguments("--instance-id", "hma-1")
        self.assertEqual((args.instance_id, args.management), ("hma-1", None))
        relative = arguments("--management-dir", "runtime")
        self.assertTrue(relative.management_dir.is_absolute())
        for value in ("../x", "Upper", "", "a" * 65):
            with self.subTest(value=value), patch("sys.stderr"), self.assertRaises(SystemExit):
                arguments("--instance-id", value)

    def test_enabling_and_disabling_are_explicit_and_exclusive(self):
        for flags, given, enabled in (((), None, True), (("--management",), True, True),
                                      (("--no-management",), False, False),
                                      (("--instance-id", "a"), None, True),
                                      (("--management", "--management-dir", "x"), True, True)):
            with self.subTest(flags=flags):
                args = arguments(*flags)
                self.assertIs(args.management, given)
                self.assertIs(management_enabled(args), enabled)
        self.assertFalse(management_enabled(object()))  # Not from add_management_arguments.
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            arguments("--management", "--no-management")

    def test_backtests_refuse_management_options(self):
        from trading_bot.strategies import hma

        for option in ("--management", "--no-management"):
            with self.subTest(option=option), \
                    patch("sys.argv", ["trading-bot-hma", "--backtest", option]), \
                    patch("sys.stderr") as stderr, self.assertRaises(SystemExit) as caught:
                hma.main()
            self.assertEqual(caught.exception.code, 2)
            self.assertIn("available for online trading",
                          "".join(call.args[0] for call in stderr.write.call_args_list))

    def test_runtime_paths_are_git_ignored_when_used_inside_the_checkout(self):
        ignore = (ROOT / ".gitignore").read_text().splitlines()
        self.assertIn("/.runtime/", ignore)


if __name__ == "__main__":
    unittest.main()
