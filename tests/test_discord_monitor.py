"""Read-only Discord monitor (issue #38).

Offline only: a fake Discord transport, temporary management stores with synthetic
status and events, synthetic tokens and IDs. No Discord connection, no broker, no
credentials. The discord.py adapter tests run when the ``discord`` extra is installed
and construct the client without logging in.
"""

import asyncio
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from trading_bot.config.paths import ROOT
from trading_bot.discord_monitor import access, commands as commands_module, config as dconfig
from trading_bot.discord_monitor import render
from trading_bot.discord_monitor.access import Caller
from trading_bot.discord_monitor.commands import Commands
from trading_bot.discord_monitor.notifications import EventFeed, Throttle, classify
from trading_bot.discord_monitor.service import (
    DeliveryRejected, DiscordService, RateLimited, TransportUnavailable)
from trading_bot.management import schema
from trading_bot.management.interface import ControlResponse, ManagementInterface
from trading_bot.management.publisher import ManagementPublisher
from trading_bot.management.store import ManagementReader, ManagementStore, default_runtime_dir

HAS_DISCORD = importlib.util.find_spec("discord") is not None

# Synthetic values only.
TOKEN = "MTAwMDAwMDAwMDAwMDAwMDAx.synthetic." + "a" * 40
GUILD = 100000000000000001
USER = 100000000000000002
STRANGER = 100000000000000003
CONTROL = 100000000000000010
STATUS_CHANNEL = 100000000000000011
ERRORS_CHANNEL = 100000000000000012
ORDERS_CHANNEL = 100000000000000013
LOGS_CHANNEL = 100000000000000014
OTHER_CHANNEL = 100000000000000099
NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
INSTANCE = "hma-eurusd"


def config_text(**overrides):
    values = {"DISCORD_BOT_TOKEN": TOKEN, "DISCORD_GUILD_ID": str(GUILD),
              "DISCORD_ALLOWED_USER_IDS": str(USER),
              "DISCORD_CHANNEL_BOT_CONTROL": str(CONTROL),
              "DISCORD_CHANNEL_BOT_STATUS": str(STATUS_CHANNEL),
              "DISCORD_CHANNEL_ERRORS": str(ERRORS_CHANNEL),
              "DISCORD_CHANNEL_ORDERS": str(ORDERS_CHANNEL)}
    values.update(overrides)
    return "\n".join(f"{key}={value}" for key, value in values.items() if value is not None) + "\n"


def make_config(**overrides):
    return dconfig.parse_text(config_text(**overrides))


def iso(moment):
    return schema.iso(moment)


def status_body(environment="demo", instance=INSTANCE, run_id="run-1", now=NOW, **changes):
    body = {
        "schema_version": 1,
        "instance": {"id": instance, "environment": environment, "run_id": run_id,
                     "strategy": "hma", "label": "HMA(55) | MINUTE_30", "symbol": "EURUSD",
                     "candle_timeframes": ["MINUTE_30"], "schedule_interval_seconds": 1800,
                     "max_signal_delay_seconds": 120.0, "read_only": False,
                     "started_at": iso(now - timedelta(hours=1))},
        "lifecycle": "running", "phase": "open", "halt_reason": None, "stop_reason": None,
        "position": {"state": "open", "side": "BUY", "verified_at": iso(now - timedelta(minutes=1)),
                     "owned_positions": 1, "unowned_positions": 0},
        "orders": {"pending_entries": 0, "pending_exits": 0, "outcome_uncertain": False,
                   "reversal": None},
        "last_signal": {"signal": "BUY", "boundary": iso(now - timedelta(minutes=5)),
                        "at": iso(now - timedelta(minutes=5) + timedelta(seconds=3))},
        "last_boundary": iso(now - timedelta(minutes=5)),
        "next_boundary": iso(now + timedelta(minutes=25)),
        "updated_at": iso(now - timedelta(seconds=10)),
        "heartbeat_interval_seconds": 30.0,
    }
    body.update(changes)
    return body


def event(seq, event_type, at=None, **fields):
    return {"seq": seq, "at": iso(at or NOW - timedelta(seconds=60 - seq)), "type": event_type,
            "fields": schema.event_fields(event_type, fields)}


def text_of(embeds):
    """All displayed text of ``embeds``, as Discord receives it (markdown escapes kept)."""
    parts = []
    for body in embeds:
        parts += [body.get("title", ""), body.get("description", ""),
                  (body.get("footer") or {}).get("text", "")]
        parts += [f"{item['name']}: {item['value']}" for item in body.get("fields", [])]
    return "\n".join(parts)


class StoreCase(unittest.TestCase):
    """A temporary management store written with synthetic status and events."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runtime = Path(self._tmp.name) / "runtime"
        self.now = NOW
        self.stores = {}

    def writer(self, environment="demo", instance=INSTANCE):
        key = (environment, instance)
        if key not in self.stores:
            store = ManagementStore(self.runtime, environment, instance).open()
            self.addCleanup(store.close)
            self.stores[key] = store
        return self.stores[key]

    def record(self, *events, environment="demo", instance=INSTANCE, run_id="run-1", **status):
        self.writer(environment, instance).write(
            run_id=run_id, events=list(events),
            status=status_body(environment, instance, run_id, now=self.now, **status))

    def stop_writer(self, environment="demo", instance=INSTANCE):
        self.stores.pop((environment, instance)).close()

    def interface(self):
        return ManagementInterface(ManagementReader(self.runtime), clock=lambda: self.now)

    def commands(self, environments=schema.ENVIRONMENTS):
        return Commands(self.interface(), environments=environments, clock=lambda: self.now)


# --- configuration --------------------------------------------------------------

class ConfigTests(unittest.TestCase):
    def write(self, text, mode=0o600):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "discord.conf"
        path.write_text(text)
        os.chmod(path, mode)
        return path

    def test_valid_configuration_and_channel_fallback(self):
        config = dconfig.load_config(self.write(config_text()))
        self.assertEqual(config.guild_id, GUILD)
        self.assertEqual(config.allowed_user_ids, frozenset({USER}))
        self.assertEqual(config.command_channel_ids, frozenset({CONTROL}))  # Default.
        self.assertEqual(config.channel_for("orders"), ORDERS_CHANNEL)
        self.assertEqual(config.channel_for("trade_signals"), STATUS_CHANNEL)  # Fallback.
        self.assertIsNone(config.channel_for("system_logs"))  # Never falls back.
        self.assertEqual(config.environments, ("demo", "live"))
        self.assertEqual(config.token.reveal(), TOKEN)

    def test_explicit_command_channels_users_and_environments(self):
        config = make_config(DISCORD_COMMAND_CHANNEL_IDS=f"{CONTROL}, {OTHER_CHANNEL}",
                             DISCORD_ALLOWED_USER_IDS=f"{USER},{STRANGER}",
                             DISCORD_ENVIRONMENTS="live", DISCORD_CHANNEL_BOT_CONTROL=None)
        self.assertEqual(config.command_channel_ids, frozenset({CONTROL, OTHER_CHANNEL}))
        self.assertEqual(config.allowed_user_ids, frozenset({USER, STRANGER}))
        self.assertEqual(config.environments, ("live",))
        self.assertIsNone(make_config(DISCORD_CHANNEL_BOT_STATUS=None).channel_for("positions"))

    def test_invalid_configuration_is_refused_with_fixed_codes(self):
        cases = {
            "broker_credentials_not_allowed_in_discord_configuration":
                config_text() + "X-CAP-API-KEY=abc\n",
            "unexpected_discord_configuration_variable": config_text() + "DISCORD_OTHER=1\n",
            "duplicate_discord_configuration_variable": config_text() + f"DISCORD_GUILD_ID={GUILD}\n",
            "invalid_or_placeholder_discord_token": config_text(DISCORD_BOT_TOKEN="your_discord_bot_token"),
            "invalid_discord_guild_id": config_text(DISCORD_GUILD_ID="12345"),
            "discord_user_allowlist_required": config_text(DISCORD_ALLOWED_USER_IDS=""),
            "discord_command_channel_allowlist_required": config_text(DISCORD_CHANNEL_BOT_CONTROL=None),
            "invalid_discord_channel_id": config_text(DISCORD_CHANNEL_ORDERS="general"),
            "invalid_discord_environments": config_text(DISCORD_ENVIRONMENTS="paper"),
            "placeholder_discord_configuration_value": config_text(DISCORD_GUILD_ID="your_guild_id"),
            "discord_token_repeated_in_configuration": config_text(DISCORD_ENVIRONMENTS=TOKEN),
        }
        for code, text in cases.items():
            with self.subTest(code=code):
                with self.assertRaises(dconfig.DiscordConfigError) as caught:
                    dconfig.parse_text(text)
                self.assertEqual(str(caught.exception), code)
                self.assertNotIn(TOKEN, str(caught.exception))

    def test_file_must_be_private_regular_and_present(self):
        with self.assertRaisesRegex(dconfig.DiscordConfigError, "^discord_configuration_missing$"):
            dconfig.load_config(Path(self._testMethodName) / "absent")
        insecure = self.write(config_text(), mode=0o644)
        with self.assertRaisesRegex(dconfig.DiscordConfigError, "private_regular_file"):
            dconfig.load_config(insecure)
        private = self.write(config_text())
        link = private.with_name("link.conf")
        link.symlink_to(private)
        with self.assertRaisesRegex(dconfig.DiscordConfigError, "private_regular_file"):
            dconfig.load_config(link)

    def test_token_is_never_displayed(self):
        config = make_config()
        for shown in (repr(config), str(config), repr(config.token), str(config.token),
                      f"{config.token}", json.dumps(config.summary())):
            self.assertNotIn(TOKEN, shown)
        for identifier in (GUILD, USER, CONTROL):
            self.assertNotIn(str(identifier), json.dumps(config.summary()))

    def test_example_is_trackable_and_placeholder_only(self):
        example = ROOT / ".env.discord.example"
        text = example.read_text()
        with self.assertRaises(dconfig.DiscordConfigError):
            dconfig.parse_text(text)  # Placeholders are refused, so it cannot be used as is.
        import io
        from dotenv.parser import parse_stream
        bindings = [b for b in parse_stream(io.StringIO(text)) if b.key is not None]
        self.assertEqual({b.key for b in bindings}, set(dconfig.ALLOWED_KEYS))
        for binding in bindings:
            self.assertTrue(binding.value in ("", None) or binding.value.startswith("your_"),
                            binding.key)
        self.assertNotRegex(text, r"\d{17,20}")  # No real-looking IDs.

    @unittest.skipUnless(shutil.which("git") and (ROOT / ".git").exists(), "needs a Git checkout")
    def test_git_ignores_private_configuration_but_not_the_example(self):
        def ignored(path, *options):
            return subprocess.run(["git", "check-ignore", "-q", *options, path], cwd=ROOT,
                                  capture_output=True).returncode == 0
        self.assertTrue(ignored(".env.discord"))
        self.assertTrue(ignored(".env.discord.local"))
        self.assertFalse(ignored(".env.discord.example", "--no-index"))


# --- authorization --------------------------------------------------------------

class AccessTests(unittest.TestCase):
    def setUp(self):
        self.config = make_config()

    def test_only_allowlisted_users_in_the_guild_and_command_channels(self):
        allowed = Caller(USER, GUILD, CONTROL)
        self.assertIsNone(access.denial(self.config, allowed))
        cases = {
            access.DIRECT_MESSAGE: Caller(USER, None, CONTROL),
            access.GUILD_NOT_ALLOWED: Caller(USER, GUILD + 1, CONTROL),
            access.CHANNEL_NOT_ALLOWED: Caller(USER, GUILD, OTHER_CHANNEL),
            access.USER_NOT_ALLOWED: Caller(STRANGER, GUILD, CONTROL),
            access.CALLER_UNKNOWN: Caller(None, GUILD, CONTROL),
        }
        for reason, caller in cases.items():
            with self.subTest(reason=reason):
                self.assertEqual(access.denial(self.config, caller), reason)
        for caller in (None, Caller(True, GUILD, CONTROL), Caller(str(USER), GUILD, CONTROL),
                       Caller(USER, str(GUILD), CONTROL), Caller(USER, GUILD, None)):
            self.assertIsNotNone(access.denial(self.config, caller))

    def test_denials_log_a_reason_without_ids(self):
        with self.assertLogs("trading_bot.discord_monitor.access", level="WARNING") as logs:
            self.assertFalse(access.authorized(self.config, Caller(STRANGER, GUILD, CONTROL), "status"))
        self.assertIn("reason=user_not_allowed", logs.output[0])
        self.assertNotIn(str(STRANGER), logs.output[0])


# --- commands -------------------------------------------------------------------

class CommandTests(StoreCase):
    def test_all_seven_commands_answer_for_a_current_demo_instance(self):
        self.record(event(1, "market.status", status="open", source="trading_schedule"),
                    event(2, "order.requested", operation="open", direction="BUY", reversal=False),
                    event(3, "order.submitted", operation="open", direction="BUY", reversal=False,
                          awaiting="broker_confirmation"),
                    event(4, "order.confirmed", operation="open", direction="BUY",
                          confirmed_by="broker_confirmation"))
        commands = self.commands()
        self.assertEqual(set(commands_module.COMMANDS),
                         {"status", "strategy", "signal", "positions", "market", "orders", "logs"})
        expected = {
            "status": ["Current", "healthy", "running", "OPEN BUY", "HMA(55)"],
            "strategy": ["hma", "EURUSD", "MINUTE\\_30", "30 min"],
            "signal": ["BUY", "<t:"],
            "positions": ["OPEN BUY", "Strategy-owned"],
            "market": ["OPEN as of", "trading\\_schedule"],
            "orders": ["REQUESTED open BUY", "SUBMITTED open BUY: awaiting broker confirmation",
                       "CONFIRMED open BUY"],
            "logs": ["order.confirmed", "market.status"],
        }
        for name, needles in expected.items():
            with self.subTest(command=name):
                embeds = commands.run(name).embeds
                self.assertEqual(len(embeds), 1)
                shown = text_of(embeds)
                self.assertIn("[DEMO] hma-eurusd", embeds[0]["title"])
                self.assertIn("DEMO (simulated money)", shown)
                for needle in needles:
                    self.assertIn(needle, shown)
                self.assertIn("timestamp", embeds[0])

    def test_live_and_demo_are_distinguished(self):
        self.record(instance="hma-live", environment="live")
        self.record()
        embeds = self.commands().run("status").embeds
        titles = sorted(body["title"] for body in embeds)
        self.assertEqual(titles, ["[DEMO] hma-eurusd · status", "[LIVE] hma-live · status"])
        live = next(body for body in embeds if body["title"].startswith("[LIVE]"))
        self.assertIn("LIVE (real money)", text_of([live]))
        only_demo = self.commands(environments=("demo",)).run("status").embeds
        self.assertEqual([body["title"] for body in only_demo], ["[DEMO] hma-eurusd · status"])
        refused = self.commands(environments=("demo",)).run("status", environment="live").embeds
        self.assertIn("environment_not_monitored", text_of(refused))

    def test_no_store_and_no_instances_are_unknown(self):
        for name in commands_module.COMMANDS:
            with self.subTest(command=name):
                embeds = self.commands().run(name).embeds
                self.assertEqual(embeds[0]["title"], "No matching instance recorded")
                self.assertIn("UNKNOWN", embeds[0]["description"])

    def test_stale_status_is_labelled_and_the_position_unknown(self):
        self.record(event(1, "market.status", status="open", source="trading_schedule"))
        self.stop_writer()  # The process exited without recording a stop (crash).
        commands = self.commands()
        status = text_of(commands.run("status").embeds)
        self.assertIn("STALE", status)
        self.assertIn("process\\_not\\_running", status)
        positions = text_of(commands.run("positions").embeds)
        self.assertIn("UNKNOWN (status not current)", positions)
        self.assertIn("LAST RECORDED", positions + text_of(commands.run("signal").embeds))
        self.assertIn("(last recorded; status not current)", text_of(commands.run("market").embeds))
        self.assertIn("UNKNOWN (status not current)", text_of(commands.run("orders").embeds))
        self.now = NOW + timedelta(minutes=10)
        self.record(instance="other")  # Old heartbeat, writer still holding its lock.
        self.assertIn("STALE", text_of(self.commands().run("status", instance=INSTANCE).embeds))

    def test_uncertain_and_pending_orders_are_explicit(self):
        self.record(event(1, "order.requested", operation="close", reversal=False),
                    event(2, "trading.halted", reason="order_outcome_uncertain", phase="halted",
                          outcome_uncertain=True),
                    lifecycle="halted", phase="halted",
                    orders={"pending_entries": 0, "pending_exits": 1, "outcome_uncertain": True,
                            "reversal": None})
        commands = self.commands()
        orders = commands.run("orders").embeds[0]
        self.assertEqual(orders["color"], render.COLORS["critical"])
        self.assertIn("YES: reconcile on Capital.com", text_of([orders]))
        self.assertIn("UNCERTAIN outcome", text_of([orders]))
        self.assertIn("REQUESTED close", text_of([orders]))
        self.assertIn("UNCERTAIN: an order outcome is uncertain", text_of(commands.run("positions").embeds))

    def test_market_status_of_a_previous_run_is_not_shown_as_current(self):
        self.record(event(1, "market.status", status="closed", source="trading_schedule"))
        self.record(event(1, "lifecycle.starting", read_only=False), run_id="run-2")
        shown = text_of(self.commands().run("market").embeds)
        self.assertIn("Market: UNKNOWN: no market status recorded in this run", shown)
        self.assertIn("Previous run (historical, not current): CLOSED as of", shown)
        self.record(event(2, "market.status", status="open", source="trading_schedule"),
                    run_id="run-2")
        shown = text_of(self.commands().run("market").embeds)
        self.assertIn("Market: OPEN as of", shown)
        self.assertNotIn("Previous run", shown)

    def test_market_without_a_schedule_event_is_unknown(self):
        self.record()
        self.assertIn("UNKNOWN: no market status recorded", text_of(self.commands().run("market").embeds))

    def test_instance_selection_and_logs(self):
        self.record(*[event(i, "cycle.skipped", reason="stale_signal") for i in range(1, 31)])
        self.record(instance="sma-eurusd")
        commands = self.commands()
        choose = commands.run("logs").embeds[0]
        self.assertEqual(choose["title"], "Choose one instance")
        self.assertIn("sma-eurusd", choose["description"])
        logs = commands.run("logs", instance=INSTANCE, limit=100).embeds[0]
        self.assertEqual(logs["title"], "[DEMO] hma-eurusd · last 25 events")
        self.assertEqual(commands.run("logs", instance=INSTANCE).embeds[0]["title"],
                         "[DEMO] hma-eurusd · last 10 events")
        self.assertEqual(len(commands.run("status").embeds), 2)
        self.assertEqual(len(commands.run("status", instance="sma-eurusd").embeds), 1)
        self.assertIn("invalid_request", text_of(commands.run("status", instance="../x").embeds))
        self.assertEqual(commands.run("status", instance="absent").embeds[0]["title"],
                         "No matching instance recorded")

    def test_store_errors_are_reported_as_unknown(self):
        failing = MagicMock()
        failing.handle.return_value = ControlResponse(False, "list_instances", error="store_read_failed")
        embeds = Commands(failing).run("status").embeds
        self.assertEqual(embeds[0]["title"], "Management store unavailable")
        self.assertIn("store_read_failed", embeds[0]["description"])

    def test_store_values_cannot_format_or_mention(self):
        self.record(last_signal={"signal": "@everyone **BUY** [x](http://a)", "boundary": None,
                                 "at": None})
        shown = text_of(self.commands().run("signal").embeds)
        self.assertNotIn("@everyone", shown)
        self.assertIn("\\*\\*BUY", shown)
        self.assertIn("\\[x\\](http", shown)  # Escaped: not a masked link.

    def test_embeds_respect_discord_limits(self):
        long = "x" * 5000
        body = render.embed("t" * 300, long, fields=[(f"n{i}", long, False) for i in range(40)],
                            footer=long)
        self.assertLessEqual(len(body["title"]), render.TITLE_LIMIT)
        self.assertLessEqual(len(body["fields"]), render.FIELD_COUNT_LIMIT)
        self.assertLessEqual(render.size(body), render.EMBED_TOTAL_LIMIT)
        batches = render.messages([render.embed(f"e{i}", "y" * 3000) for i in range(25)])
        self.assertTrue(all(len(batch) <= 10 and sum(map(render.size, batch)) <= 6000
                            for batch in batches))
        self.assertEqual(sum(map(len, batches)), 25)


# --- notifications --------------------------------------------------------------

class NotificationTests(StoreCase):
    def classify(self, event_type, **fields):
        return classify("demo", INSTANCE, {"id": 7, **event(1, event_type, **fields)})

    def test_order_outcomes_are_distinct(self):
        cases = [
            (self.classify("order.requested", operation="open", direction="BUY", reversal=False),
             "REQUESTED open BUY", ("orders",)),
            (self.classify("order.not_sent", operation="open", direction="BUY", reason="cycle_expired"),
             "NOT SENT open BUY", ("orders",)),
            (self.classify("order.submitted", operation="open", direction="BUY", reversal=False,
                           awaiting="broker_confirmation"),
             "SUBMITTED open BUY: awaiting broker confirmation", ("orders",)),
            (self.classify("order.confirmed", operation="open", direction="BUY",
                           confirmed_by="broker_confirmation"),
             "CONFIRMED open BUY", ("orders", "positions")),
            (self.classify("trading.halted", reason="order_outcome_uncertain", phase="halted",
                           outcome_uncertain=True),
             "trading HALTED: order outcome UNCERTAIN", ("errors", "orders")),
            (self.classify("lifecycle.stopped", reason="network_unavailable", lifecycle="stopped",
                           owned_positions=1, pending_orders=1, outcome_uncertain=True),
             "stopped", ("bot_status", "errors", "orders")),
        ]
        for note, needle, categories in cases:
            with self.subTest(needle=needle):
                self.assertIn(needle, note.embed["title"])
                self.assertEqual(note.categories, categories)
                self.assertTrue(note.critical)
                self.assertIsNone(note.key)  # Never throttled.
        self.assertIn("UNCERTAIN", cases[-1][0].embed["description"])

    def test_routine_events_and_normal_stops(self):
        normal = self.classify("lifecycle.stopped", reason="cycles_complete", lifecycle="stopped",
                               owned_positions=0, pending_orders=0, outcome_uncertain=False)
        self.assertEqual((normal.categories, normal.critical), (("bot_status",), False))
        signal = self.classify("signal.changed", signal="SELL", previous="BUY")
        self.assertEqual(signal.categories, ("trade_signals",))
        skipped = self.classify("cycle.skipped", reason="stale_signal")
        self.assertEqual((skipped.categories, skipped.key[-1]), (("system_logs",), "stale_signal"))
        market = self.classify("market.status", status="closed", source="trading_schedule")
        self.assertEqual(market.categories, ("market_status",))
        for kind in ("recovery.paused", "recovery.resumed", "cycle.failed"):
            self.assertIsNotNone(self.classify(kind).key, kind)

    def test_repeated_warnings_are_aggregated(self):
        throttle = Throttle(window=300)
        notes = [self.classify("cycle.skipped", reason="stale_signal") for _ in range(5)]
        admitted = [throttle.admit(note, now=float(index)) for index, note in enumerate(notes)]
        self.assertEqual(admitted, [True, False, False, False, False])
        other = self.classify("cycle.skipped", reason="signal_unavailable")
        self.assertTrue(throttle.admit(other, now=5.0))
        self.assertEqual(throttle.summaries(now=100.0), [])
        summaries = throttle.summaries(now=301.0)
        self.assertEqual(len(summaries), 1)
        self.assertIn("Repeated 4 more times", summaries[0].embed["description"])
        self.assertTrue(throttle.admit(notes[0], now=302.0))  # A new window.

    def test_feed_starts_after_recorded_history(self):
        self.record(event(1, "order.requested", operation="open", direction="BUY", reversal=False))
        feed = EventFeed(self.interface(), clock=lambda: self.now)
        first = feed.poll()
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].categories, ("bot_control",))
        self.assertIn("Monitoring 1 recorded instance", first[0].embed["description"])
        self.assertEqual(feed.poll(), [])  # Nothing replayed.
        self.record(event(2, "signal.changed", signal="SELL", previous="BUY"))
        self.assertEqual([note.embed["title"] for note in feed.poll()],
                         ["[DEMO] hma-eurusd · signal SELL"])
        self.assertEqual(feed.poll(), [])

    def test_feed_reads_new_instances_from_their_start_and_detects_crashes(self):
        feed = EventFeed(self.interface(), clock=lambda: self.now)
        feed.poll()
        self.record(event(1, "lifecycle.starting", read_only=False), event(2, "lifecycle.running"))
        self.assertEqual([note.embed["title"] for note in feed.poll()],
                         ["[DEMO] hma-eurusd · starting", "[DEMO] hma-eurusd · running"])
        self.stop_writer()  # Exits without a stop event.
        alerts = feed.poll()
        self.assertEqual(len(alerts), 1)
        self.assertIn("exited without recording a stop", alerts[0].embed["title"])
        self.assertEqual(alerts[0].categories, ("errors",))
        self.assertEqual(feed.poll(), [])  # Reported once.
        self.record(event(3, "lifecycle.starting", read_only=False), run_id="run-2")
        titles = [note.embed["title"] for note in feed.poll()]
        self.assertEqual(titles, ["[DEMO] hma-eurusd · starting",
                                  "[DEMO] hma-eurusd · condition cleared"])

    def test_feed_reads_a_recreated_store_from_its_start(self):
        self.record(*[event(i, "cycle.skipped", reason="stale_signal") for i in range(1, 6)])
        feed = EventFeed(self.interface(), clock=lambda: self.now)
        feed.poll()
        self.stop_writer()
        shutil.rmtree(self.runtime)
        self.record(event(1, "lifecycle.starting", read_only=False))
        feed.poll()  # Detects that the newest event ID went backwards.
        titles = [note.embed["title"] for note in feed.poll()]
        self.assertIn("[DEMO] hma-eurusd · starting", titles)

    def test_store_unavailable_is_reported_once_and_its_recovery(self):
        flaky = FlakyInterface(self.interface(), fail={"list_instances"})
        feed = EventFeed(flaky, clock=lambda: self.now)
        self.assertEqual([feed.poll(), feed.poll()], [[], []])  # Transient so far.
        warning = feed.poll()
        self.assertEqual([note.embed["title"] for note in warning], ["Management store unavailable"])
        self.assertIn("store_read_failed", warning[0].embed["description"])
        self.assertEqual(feed.poll(), [])  # Reported once.
        flaky.fail.clear()
        titles = [note.embed["title"] for note in feed.poll()]
        self.assertEqual(titles, ["Discord monitor online (read-only)",
                                  "Management store readable again"])

    def test_persistent_instance_read_errors_are_reported_and_cursors_kept(self):
        self.record(event(1, "lifecycle.running"))
        flaky = FlakyInterface(self.interface())
        feed = EventFeed(flaky, clock=lambda: self.now)
        feed.poll()
        for seq, failing in enumerate(({"get_status"}, {"get_events"}), start=2):
            with self.subTest(failing=failing):
                flaky.fail = set(failing)
                self.record(event(seq, "signal.changed", signal=f"S{seq}", previous="x"))
                self.assertEqual(feed.poll(), [])
                self.assertEqual(feed.poll(), [])
                titles = [note.embed["title"] for note in feed.poll()]
                self.assertEqual(titles, ["[DEMO] hma-eurusd · monitoring unavailable"])
                self.assertEqual(feed.poll(), [])
                flaky.fail.clear()
                titles = [note.embed["title"] for note in feed.poll()]
                # The event recorded during the failures is delivered once, then the recovery.
                self.assertEqual(titles, [f"[DEMO] hma-eurusd · signal S{seq}",
                                          "[DEMO] hma-eurusd · monitoring restored"])
                self.assertEqual(feed.poll(), [])

    def test_events_during_a_failed_initial_read_are_delivered_not_skipped(self):
        self.record(event(1, "signal.changed", signal="OLD", previous="x"))
        flaky = FlakyInterface(self.interface(), fail={"get_status"})
        feed = EventFeed(flaky, clock=lambda: self.now)
        online = feed.poll()
        self.assertIn("status unreadable now: UNKNOWN", online[0].embed["description"])
        later = NOW + timedelta(minutes=1)
        self.record(event(2, "order.requested", at=later, operation="open", direction="BUY",
                          reversal=False))
        flaky.fail.clear()
        titles = [note.embed["title"] for note in feed.poll()]
        self.assertEqual(titles, ["[DEMO] hma-eurusd · REQUESTED open BUY: outcome not yet known"])
        self.assertEqual(feed.poll(), [])

    def test_a_delayed_start_with_a_full_page_reports_a_possible_gap(self):
        self.record(event(1, "lifecycle.running"))
        flaky = FlakyInterface(self.interface(), fail={"get_status"})
        feed = EventFeed(flaky, page=3, clock=lambda: self.now)
        feed.poll()
        later = NOW + timedelta(minutes=1)
        self.record(*[event(i, "signal.changed", at=later, signal=f"S{i}", previous="x")
                      for i in range(2, 7)])
        flaky.fail.clear()
        titles = [note.embed["title"] for note in feed.poll()]
        self.assertEqual(titles, ["[DEMO] hma-eurusd · events may be missing",
                                  "[DEMO] hma-eurusd · signal S4", "[DEMO] hma-eurusd · signal S5",
                                  "[DEMO] hma-eurusd · signal S6"])

    def test_events_during_a_failed_initial_listing_are_delivered_not_skipped(self):
        self.record(event(1, "signal.changed", signal="OLD", previous="x"))
        flaky = FlakyInterface(self.interface(), fail={"list_instances"})
        feed = EventFeed(flaky, clock=lambda: self.now)
        self.assertEqual(feed.poll(), [])
        self.record(event(2, "order.confirmed", at=NOW + timedelta(minutes=1), operation="open",
                          direction="BUY", confirmed_by="broker_confirmation"))
        self.assertEqual(feed.poll(), [])
        flaky.fail.clear()
        titles = [note.embed["title"] for note in feed.poll()]
        self.assertEqual(titles, ["Discord monitor online (read-only)",
                                  "[DEMO] hma-eurusd · CONFIRMED open BUY (by broker\\_confirmation)"])
        self.assertEqual(feed.poll(), [])  # Once; the old signal is never replayed.

    def test_a_truncated_recovery_after_a_failed_listing_reports_a_gap(self):
        self.record(event(1, "signal.changed", signal="OLD", previous="x"))
        flaky = FlakyInterface(self.interface(), fail={"list_instances"})
        feed = EventFeed(flaky, page=3, clock=lambda: self.now)
        feed.poll()
        self.record(*[event(i, "signal.changed", at=NOW + timedelta(minutes=1), signal=f"S{i}",
                            previous="x") for i in range(2, 7)])
        flaky.fail.clear()
        titles = [note.embed["title"] for note in feed.poll()]
        self.assertEqual(titles, ["Discord monitor online (read-only)",
                                  "[DEMO] hma-eurusd · events may be missing",
                                  "[DEMO] hma-eurusd · signal S4", "[DEMO] hma-eurusd · signal S5",
                                  "[DEMO] hma-eurusd · signal S6"])
        self.assertEqual(feed.poll(), [])

    def damage(self, table, body, instance="bad", where=""):
        """Overwrite a stored JSON body, as disk damage or a foreign writer would."""
        self.writer(instance=instance)._connection.execute(
            f"UPDATE {table} SET body = ? {where}", (body,))

    def test_a_malformed_status_does_not_affect_other_instances(self):
        secret = "raw-payload-text"
        for body in ('{"' + secret, f'["{secret}"]', "null", '{"instance": "' + secret + '"}'):
            with self.subTest(body=body):
                self.record(event(1, "lifecycle.running"), instance="bad")
                self.record(event(1, "lifecycle.running"), instance="good")
                feed = EventFeed(self.interface(), clock=lambda: self.now)
                feed.poll()
                self.damage("status", body)
                shown = []
                for seq in range(2, 6):
                    self.record(event(seq, "signal.changed", signal=f"S{seq}", previous="x"),
                                instance="good")
                    shown.append(feed.poll())
                self.assertEqual([[note.embed["title"] for note in notes] for notes in shown], [
                    ["[DEMO] good · signal S2"], ["[DEMO] good · signal S3"],
                    ["[DEMO] bad · monitoring unavailable", "[DEMO] good · signal S4"],
                    ["[DEMO] good · signal S5"]])
                self.assertIn("store_record_invalid", shown[2][0].embed["description"])
                for name in ("status", "strategy", "signal", "positions", "market", "orders"):
                    bad, good = self.commands().run(name).embeds
                    self.assertIn("status unavailable", bad["title"])
                    self.assertIn("UNKNOWN", bad["description"])
                    self.assertIn("good", good["title"])
                    self.assertNotIn("unavailable", good["title"])
                    self.assertNotIn(secret, text_of([bad]))
                self.record(event(2, "signal.changed", signal="BACK", previous="x"), instance="bad")
                self.assertEqual([note.embed["title"] for note in feed.poll()],
                                 ["[DEMO] bad · signal BACK", "[DEMO] bad · monitoring restored"])
                self.assertEqual(feed.poll(), [])

    def test_a_malformed_event_is_never_skipped_and_only_pauses_its_instance(self):
        for instance in ("bad", "good"):
            self.record(event(1, "lifecycle.running"), instance=instance)
        feed = EventFeed(self.interface(), clock=lambda: self.now)
        feed.poll()
        self.record(*[event(seq, "signal.changed", signal=f"S{seq}", previous="x")
                      for seq in range(2, 6)], instance="bad")
        self.record(event(2, "signal.changed", signal="G2", previous="x"), instance="good")
        original = json.dumps({"signal": "S4", "previous": "x", "boundary": None})
        self.damage("events", '{"signal": ["raw-payload-text"]}', where="WHERE seq = 4")
        titles = []
        for _ in range(8):
            titles += [note.embed["title"] for note in feed.poll()]
        # The sound events before the malformed one, then one warning; nothing after it.
        self.assertEqual(titles, ["[DEMO] bad · signal S2", "[DEMO] good · signal G2",
                                  "[DEMO] bad · signal S3", "[DEMO] bad · monitoring unavailable"])
        for name in ("market", "orders", "logs"):
            embed = self.commands().run(name, instance="bad").embeds[0]
            self.assertIn("store_record_invalid", embed["description"])
            self.assertNotIn("raw-payload-text", text_of([embed]))
        self.damage("events", original, where="WHERE seq = 4")
        self.assertEqual([note.embed["title"] for note in feed.poll()],
                         ["[DEMO] bad · signal S4", "[DEMO] bad · signal S5",
                          "[DEMO] bad · monitoring restored"])
        self.assertEqual(feed.poll(), [])

    def test_a_malformed_old_event_at_start_does_not_hide_later_ones(self):
        self.record(event(1, "lifecycle.running"), instance="bad")
        self.damage("events", "{")
        feed = EventFeed(self.interface(), clock=lambda: self.now)
        self.assertIn("status unreadable now: UNKNOWN", feed.poll()[0].embed["description"])
        self.record(event(2, "signal.changed", at=NOW + timedelta(minutes=1), signal="NEW",
                          previous="x"), instance="bad")
        self.assertEqual([note.embed["title"] for note in feed.poll()],
                         ["[DEMO] bad · events may be missing", "[DEMO] bad · signal NEW"])
        self.assertEqual(feed.poll(), [])

    def test_a_malformed_recreated_store_is_not_reported_as_readable(self):
        self.record(*[event(i, "lifecycle.running") for i in range(1, 6)], instance="bad")
        feed = EventFeed(self.interface(), clock=lambda: self.now)
        feed.poll()
        self.stop_writer(instance="bad")
        shutil.rmtree(self.runtime)
        self.record(event(1, "lifecycle.starting", read_only=False), instance="bad")
        self.damage("events", "{")
        titles = [note.embed["title"] for _ in range(4) for note in feed.poll()]
        self.assertEqual(titles, ["[DEMO] bad · monitoring unavailable"])

    def test_unrecognized_event_content_is_never_sent(self):
        secret = "example-sensitive-value"
        for instance in ("odd", "good"):
            self.record(event(1, "lifecycle.running"), instance=instance)
        feed = EventFeed(self.interface(), clock=lambda: self.now)
        feed.poll()
        foreign = [
            {**event(2, "cycle.skipped", reason="stale_signal")},
            {**event(3, "lifecycle.running"), "type": secret.replace("-", "_"),
             "fields": {"reason": secret, secret: 1}}]
        foreign[0]["fields"].update({"raw_payload": secret, secret: 1})
        self.record(*foreign, instance="odd")
        self.record(event(2, "cycle.skipped", reason="stale_signal"), instance="good")
        notes = feed.poll()
        self.assertEqual([note.embed["title"] for note in notes], [
            "[DEMO] good · cycle skipped (stale\\_signal)",
            "[DEMO] odd · cycle skipped (stale\\_signal)", "[DEMO] odd · unrecognized event type"])
        self.assertEqual(feed.poll(), [])
        logs = self.commands().run("logs", instance="odd").embeds
        # The renderer does not rely on the reader: the same events unfiltered.
        interface = MagicMock()
        interface.handle.side_effect = lambda request: ControlResponse(
            True, request.command.value, {
                "instances": [{"environment": "demo", "instance_id": "odd"}],
                "events": [{"id": entry["seq"], "run_id": "run-1", **entry} for entry in foreign]})
        logs += Commands(interface, clock=lambda: self.now).run("logs").embeds
        notes += [classify("demo", "odd", {"id": 9, **entry}) for entry in foreign]
        for embed in logs:
            self.assertIn("reason=stale\\_signal", embed["description"])
            self.assertIn("unrecognized event type", embed["description"])
        shown = text_of([*logs, *(note.embed for note in notes)]).replace("\\", "")
        for hidden in (secret, secret.replace("-", "_"), "raw_payload"):
            self.assertNotIn(hidden, shown)
        self.assertIn("reason=stale\\_signal", text_of(
            self.commands().run("logs", instance="good").embeds))

    def test_a_snapshot_without_its_pending_count_is_unknown_not_healthy(self):
        self.record(event(1, "lifecycle.running"), phase="entry_pending",
                    orders={"pending_entries": 1, "pending_exits": 0, "outcome_uncertain": False,
                            "reversal": None}, instance="bad")
        self.assertIn("CHANGING", text_of(self.commands().run("positions").embeds))
        body = status_body(instance="bad", phase="flat")
        del body["orders"]["pending_entries"]
        self.damage("status", json.dumps(body))
        for name in ("status", "positions", "orders"):
            embed = self.commands().run(name).embeds[0]
            self.assertIn("store_record_invalid", embed["description"])
            self.assertIn("UNKNOWN", embed["description"])

    def test_an_unexpected_processing_error_is_isolated_and_loses_no_event(self):
        for instance in ("bad", "good"):
            self.record(event(1, "lifecycle.running"), instance=instance)
        feed = EventFeed(self.interface(), clock=lambda: self.now)
        feed.poll()
        for instance in ("bad", "good"):
            self.record(event(2, "signal.changed", signal="S2", previous="x"), instance=instance)

        def failing(environment, instance_id, entry, **options):
            if instance_id == "bad":
                raise RuntimeError("raw-payload-text")
            return classify(environment, instance_id, entry, **options)

        with patch("trading_bot.discord_monitor.notifications.classify", failing), \
                self.assertLogs("trading_bot.discord_monitor.notifications", "WARNING") as logs:
            notes = [note for _ in range(3) for note in feed.poll()]
        self.assertEqual([note.embed["title"] for note in notes],
                         ["[DEMO] good · signal S2", "[DEMO] bad · monitoring unavailable"])
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn("raw-payload-text", logs.output[0] + text_of([n.embed for n in notes]))
        self.assertEqual([note.embed["title"] for note in feed.poll()],
                         ["[DEMO] bad · signal S2", "[DEMO] bad · monitoring restored"])


class FlakyInterface:
    """A management interface whose listed commands fail with store_read_failed."""

    def __init__(self, interface, fail=()):
        self.interface = interface
        self.fail = set(fail)

    def handle(self, request):
        if request.command.value in self.fail:
            return ControlResponse(False, request.command.value, error="store_read_failed")
        return self.interface.handle(request)


# --- service: routing, delivery and failure isolation ---------------------------

class FakeTransport:
    """Records accepted messages; ``failures`` are raised in order before accepting."""

    def __init__(self):
        self.sent = []
        self.failures = []
        self.attempts = 0

    async def send(self, channel_id, embeds):
        self.attempts += 1
        if self.failures:
            failure = self.failures.pop(0)
            if failure is not None:
                raise failure
        self.sent.append((channel_id, [body["title"] for body in embeds]))

    def titles(self, channel=None):
        return [title for sent_channel, titles in self.sent for title in titles
                if channel in (None, sent_channel)]


class ServiceTests(StoreCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.t = 1000.0
        self.transport = FakeTransport()

    def service(self, **options):
        return DiscordService(make_config(**options.pop("config", {})), self.interface(),
                              self.transport, clock=lambda: self.now, monotonic=lambda: self.t,
                              **options)

    async def drain(self, service, rounds=50, step=1.0):
        for _ in range(rounds):
            await service.deliver_once()
            self.t += step

    async def test_routing_fallback_and_unconfigured_channels(self):
        service = self.service(config={"DISCORD_CHANNEL_SYSTEM_LOGS": None})
        await service.poll_once()
        self.record(event(1, "lifecycle.starting", read_only=False),
                    event(2, "signal.changed", signal="BUY", previous="FLAT"),
                    event(3, "order.confirmed", operation="open", direction="BUY",
                          confirmed_by="broker_confirmation"),
                    event(4, "cycle.skipped", reason="stale_signal"))
        await service.poll_once()
        await self.drain(service)
        self.assertEqual(self.transport.titles(CONTROL)[0], "Discord monitor online (read-only)")
        self.assertEqual(self.transport.titles(STATUS_CHANNEL), [
            "[DEMO] hma-eurusd · starting", "[DEMO] hma-eurusd · signal BUY",
            "[DEMO] hma-eurusd · CONFIRMED open BUY (by broker\\_confirmation)"])  # positions
        self.assertEqual(self.transport.titles(ORDERS_CHANNEL),
                         ["[DEMO] hma-eurusd · CONFIRMED open BUY (by broker\\_confirmation)"])
        self.assertEqual(service.unrouted, 1)  # system_logs has no channel and no fallback.
        self.assertEqual(len(service.outbox), 0)

    async def test_discord_downtime_queues_and_delivers_each_notification_once(self):
        service = self.service()
        await service.poll_once()
        await self.drain(service)
        self.transport.sent.clear()
        self.transport.failures = [TransportUnavailable("network_error")] * 4
        self.record(*[event(i, "order.requested", operation="open", direction="BUY", reversal=False)
                      for i in range(1, 4)])
        await service.poll_once()
        with self.assertLogs("trading_bot.discord_monitor.service", level="WARNING") as logs:
            await self.drain(service, rounds=40, step=0.5)
        self.assertIn("Discord delivery unavailable reason=network_error", logs.output[0])
        self.assertTrue(any("delivery restored" in line for line in logs.output))
        self.assertEqual(self.transport.titles(ORDERS_CHANNEL),
                         ["[DEMO] hma-eurusd · REQUESTED open BUY: outcome not yet known"] * 3)
        self.assertEqual(len(self.transport.sent), 1)  # One message, three embeds, sent once.
        self.assertEqual(len(service.outbox), 0)
        await service.poll_once()  # A later poll (or a reconnection) replays nothing.
        await self.drain(service)
        self.assertEqual(len(self.transport.sent), 1)

    async def test_backoff_grows_and_is_bounded(self):
        service = self.service(max_backoff=8.0)
        await service.poll_once()
        self.transport.failures = [TransportUnavailable()] * 10
        attempts = []
        for _ in range(60):
            before = self.transport.attempts
            await service.deliver_once()
            if self.transport.attempts > before:
                attempts.append(self.t)
            self.t += 0.5
        gaps = [later - earlier for earlier, later in zip(attempts, attempts[1:])]
        self.assertEqual(gaps[:5], [1.0, 2.0, 4.0, 8.0, 8.0])

    async def test_rate_limits_delay_only_their_channel_without_loss(self):
        service = self.service()
        await service.poll_once()
        await self.drain(service)
        self.transport.sent.clear()
        self.record(event(1, "lifecycle.running"),
                    event(2, "order.requested", operation="close", reversal=False))
        await service.poll_once()
        # The first send (bot-status) is rate limited for 5 s; orders go first.
        self.transport.failures = [RateLimited(5.0)]
        await service.deliver_once()
        self.t += 0.1
        await service.deliver_once()
        self.assertEqual(self.transport.titles(), [
            "[DEMO] hma-eurusd · REQUESTED close: outcome not yet known"])
        self.t += 2
        await service.deliver_once()
        self.assertEqual(len(self.transport.sent), 1)  # Still waiting for retry_after.
        self.t += 3
        await service.deliver_once()
        self.assertEqual(self.transport.titles(STATUS_CHANNEL), ["[DEMO] hma-eurusd · running"])

    async def test_channel_pacing(self):
        service = self.service(channel_interval=1.0)
        await service.poll_once()
        await self.drain(service)
        self.transport.sent.clear()
        for batch in range(3):
            self.record(event(batch + 1, "lifecycle.running"))
            await service.poll_once()
            await service.deliver_once()
        self.assertEqual(len(self.transport.sent), 1)  # The others wait for the interval.
        self.t += 1.0
        await service.deliver_once()
        self.assertEqual(len(self.transport.sent), 2)
        self.assertEqual(len(self.transport.sent[1][1]), 2)  # Batched into one message.

    async def test_refused_messages_are_dropped_and_logged_once(self):
        service = self.service()
        await service.poll_once()
        self.transport.failures = [DeliveryRejected("missing_access")] * 2
        with self.assertLogs("trading_bot.discord_monitor.service", level="WARNING") as logs:
            await self.drain(service, rounds=3)
        self.assertEqual(service.rejected, 1)
        self.assertEqual(len(service.outbox), 0)
        self.assertEqual(len([line for line in logs.output if "missing_access" in line]), 1)

    async def test_a_long_outage_is_summarized_but_orders_are_kept(self):
        service = self.service(stale_after=60.0)
        await service.poll_once()
        await self.drain(service)
        self.transport.sent.clear()
        self.transport.failures = [TransportUnavailable()] * 1000
        for index in range(1, 21):
            self.record(event(index, "signal.changed", signal=f"S{index}", previous="x"))
            await service.poll_once()
        self.record(event(21, "order.submitted", operation="open", direction="SELL",
                          reversal=False, awaiting="broker_confirmation"))
        await service.poll_once()
        await self.drain(service, rounds=40, step=5.0)  # 200 s of outage.
        self.transport.failures = []
        await self.drain(service, rounds=10)
        titles = self.transport.titles()
        self.assertEqual(titles.count("Notifications not delivered in time"), 1)
        self.assertIn("[DEMO] hma-eurusd · SUBMITTED open SELL: awaiting broker confirmation",
                      titles)
        self.assertFalse(any("signal S" in title for title in titles))
        self.assertEqual(len(service.outbox), 0)

    async def test_a_full_outbox_drops_routine_notifications_first(self):
        service = self.service(outbox_capacity=5)
        await service.poll_once()
        await self.drain(service)
        self.transport.sent.clear()
        self.transport.failures = [TransportUnavailable()] * 1000
        self.record(event(1, "order.requested", operation="open", direction="BUY", reversal=False),
                    *[event(i, "signal.changed", signal=f"S{i}", previous="x") for i in range(2, 12)])
        await service.poll_once()
        self.assertEqual(len(service.outbox), 5)
        self.assertTrue(any(item.critical for item in service.outbox.queue))
        self.transport.failures = []
        self.t += 100
        await self.drain(service, rounds=10)
        titles = self.transport.titles()
        self.assertIn("Notifications not delivered in time", titles)
        self.assertIn("[DEMO] hma-eurusd · REQUESTED open BUY: outcome not yet known", titles)

    async def test_in_flight_messages_survive_concurrent_polls(self):
        # A send blocks while the poll loop fills the outbox far past its capacity.
        for outcome in ("accepted", "refused", "unavailable"):
            with self.subTest(outcome=outcome):
                self.setUp()
                service = self.service(outbox_capacity=4)
                await service.poll_once()
                await self.drain(service)
                self.transport.sent.clear()
                self.record(event(1, "order.requested", operation="open", direction="BUY",
                                  reversal=False))
                await service.poll_once()
                gate = asyncio.Event()
                sent = self.transport.send

                async def blocked(channel_id, embeds):
                    await gate.wait()
                    if outcome == "refused":
                        raise DeliveryRejected("missing_access")
                    if outcome == "unavailable":
                        raise TransportUnavailable("network_error")
                    await sent(channel_id, embeds)

                self.transport.send = blocked
                delivery = asyncio.create_task(service.deliver_once())
                await asyncio.sleep(0)
                self.assertEqual(len(service.outbox.in_flight), 1)
                for index in range(2, 12):
                    self.record(event(index, "order.submitted", operation="open",
                                      direction="BUY", reversal=False,
                                      awaiting="broker_confirmation"))
                    await service.poll_once()
                    self.assertLessEqual(len(service.outbox), 4)
                self.assertEqual(len(service.outbox.in_flight), 1)  # Never evicted.
                gate.set()
                await delivery  # No ValueError from a concurrently evicted entry.
                self.transport.send = sent
                self.assertLessEqual(len(service.outbox), 4)
                self.assertEqual(service.outbox.in_flight, [])
                self.t += 100
                await self.drain(service, rounds=20)
                titles = self.transport.titles(ORDERS_CHANNEL)
                requested = "[DEMO] hma-eurusd · REQUESTED open BUY: outcome not yet known"
                self.assertEqual(titles.count(requested), 0 if outcome == "refused" else 1)
                self.assertIn("[DEMO] hma-eurusd · SUBMITTED open BUY: awaiting broker "
                              "confirmation", titles)  # Later notifications still deliver.
                self.assertEqual(titles.count("Notifications not delivered in time"), 1)
                self.assertEqual(len(service.outbox), 0)

    async def test_backoff_saturates_after_any_number_of_failures(self):
        service = self.service(max_backoff=60.0)
        await service.poll_once()
        self.transport.failures = [TransportUnavailable()] * 1100
        while self.transport.failures:
            await service.deliver_once()
            self.assertLessEqual(service._backoff_until - self.t, 60.0)
            self.t += 61.0
        self.assertEqual(service._failures, 1100)
        await service.deliver_once()  # Recovers; the late routine notice is summarized.
        self.assertEqual(self.transport.titles(), ["Notifications not delivered in time"])
        self.assertEqual(service._failures, 0)

    def test_outbox_summaries_stay_within_capacity_and_priority(self):
        from trading_bot.discord_monitor.notifications import Outbox, Pending
        outbox = Outbox(capacity=3)
        critical = [Pending(ORDERS_CHANNEL, {"title": f"c{i}"}, "info", True, 0.0)
                    for i in range(3)]
        for item in critical:
            outbox.put(item)
        routine = Pending(STATUS_CHANNEL, {"title": "r"}, "info", False, 0.0)
        outbox.put(routine)  # Everything queued outranks it: the new entry is dropped.
        self.assertEqual(list(outbox.queue), critical)
        outbox.collapse(1000.0, 60.0, lambda count: {"title": f"summary {count}"})
        self.assertEqual(len(outbox), 3)  # The summary cannot evict critical entries ...
        self.assertEqual(outbox.dropped[STATUS_CHANNEL], 1)  # ... and stays counted.
        outbox.reserve(lambda channel: True)
        outbox.complete(outbox.in_flight)  # Three critical entries delivered in one message.
        outbox.collapse(1000.0, 60.0, lambda count: {"title": f"summary {count}"})
        self.assertEqual([entry.embed["title"] for entry in outbox.queue], ["summary 1"])
        # Equal entries are distinct: completing one never removes its twin.
        twins = [Pending(ORDERS_CHANNEL, {"title": "same"}, "info", True, 0.0) for _ in range(2)]
        outbox = Outbox(capacity=5)
        for item in twins:
            outbox.put(item)
        outbox.in_flight.append(outbox.queue.popleft())
        outbox.complete([twins[0]])
        self.assertEqual((list(outbox.queue), outbox.in_flight), ([twins[1]], []))

    async def test_commands_are_authorized_before_any_read(self):
        interface = MagicMock()
        service = DiscordService(make_config(), interface, self.transport)
        self.assertIsNone(await service.command("status", Caller(STRANGER, GUILD, CONTROL)))
        self.assertIsNone(await service.command("status", Caller(USER, None, CONTROL)))
        self.assertIsNone(await service.command("status", Caller(USER, GUILD, OTHER_CHANNEL)))
        interface.handle.assert_not_called()
        self.record()
        allowed = await self.service().command("status", Caller(USER, GUILD, CONTROL))
        self.assertEqual(allowed.embeds[0]["title"], "[DEMO] hma-eurusd · status")

    async def test_the_monitor_never_writes_the_store(self):
        self.record(event(1, "lifecycle.running"))
        self.stop_writer()
        files = sorted(path for path in self.runtime.rglob("*") if path.is_file())
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files}
        service = self.service()
        for name in commands_module.COMMANDS:
            await service.command(name, Caller(USER, GUILD, CONTROL))
        await service.poll_once()
        await service.poll_once()
        self.assertEqual(sorted(path for path in self.runtime.rglob("*") if path.is_file()), files)
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files},
                         before)

    async def test_discord_failures_do_not_affect_the_trading_publisher(self):
        publisher = ManagementPublisher(lambda: ManagementStore(self.runtime, "demo", INSTANCE),
                                        run_id="run-1", heartbeat_interval=0.05)
        publisher.start()
        self.addCleanup(publisher.close)
        publisher.status(status_body(now=schema.utc_now()))
        self.now = schema.utc_now()
        service = self.service()
        self.transport.failures = [TransportUnavailable()] * 1000
        await service.poll_once()
        for index in range(20):
            publisher.event("cycle.skipped", {"reason": "stale_signal"})
            publisher.status(status_body(now=schema.utc_now()))
            await service.poll_once()
            await service.deliver_once()
            self.t += 0.5
            await asyncio.sleep(0.01)
        publisher.close()
        self.assertIsNone(publisher.disabled)
        self.assertEqual((publisher.write_failures, publisher.dropped_events), (0, 0))
        events = ManagementReader(self.runtime).events("demo", INSTANCE, limit=100)
        self.assertEqual(len([e for e in events if e["type"] == "cycle.skipped"]), 20)
        self.assertGreater(self.transport.attempts, 0)
        self.assertEqual(self.transport.sent, [])

    async def test_a_default_trading_run_is_observed_and_notified(self):
        """No management option: the monitor reads the shared default store (issue #43)."""
        from test_single_position_execution import BUY, FLAT, HOLD, Harness

        with patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(self._tmp.name) / "state")}):
            interface = ManagementInterface(ManagementReader(default_runtime_dir()))
            service = DiscordService(make_config(), interface, self.transport,
                                     monotonic=lambda: self.t)
            await service.poll_once()  # Running before the strategy starts.
            run = Harness(self, [BUY, HOLD, FLAT, HOLD])
            run.run()
            self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
            await service.poll_once()
            await self.drain(service)
            self.assertEqual(self.transport.titles(CONTROL), ["Discord monitor online (read-only)"])
            orders = self.transport.titles(ORDERS_CHANNEL)
            self.assertIn("[DEMO] test-eurusd · CONFIRMED open BUY (by broker\\_confirmation)", orders)
            self.assertIn("[DEMO] test-eurusd · starting", self.transport.titles(STATUS_CHANNEL))
            sent = len(self.transport.sent)
            # An opted-out run adds nothing.
            Harness(self, [BUY, FLAT]).run("--no-management")
            await service.poll_once()
            await self.drain(service)
            self.assertEqual(len(self.transport.sent), sent)
            shown = text_of(Commands(interface, environments=("demo",)).run("status").embeds)
            self.assertIn("test-eurusd", shown)

    async def test_run_stops_promptly(self):
        service = DiscordService(make_config(), self.interface(), self.transport,
                                 poll_interval=0.01)
        stopping = asyncio.Event()
        task = asyncio.create_task(service.run(stopping))
        for _ in range(200):
            if self.transport.sent:
                break
            await asyncio.sleep(0.01)
        stopping.set()
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.transport.titles()[0], "Discord monitor online (read-only)")


# --- isolation and the command-line tool ----------------------------------------

FORBIDDEN_PREFIXES = ("trading_bot.api", "trading_bot.execution", "trading_bot.risk",
                      "trading_bot.strategies", "trading_bot.config.trading_config",
                      "trading_bot.management.monitor", "requests", "websockets")


def run_python(code, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("DISCORD_")}
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), env.get("PYTHONPATH", "")])
    return subprocess.run([sys.executable, "-c", code, *args], capture_output=True, text=True,
                          cwd=tempfile.gettempdir(), env=env, timeout=60)


class IsolationTests(unittest.TestCase):
    def test_the_monitor_imports_no_broker_credential_or_order_module(self):
        result = run_python(
            "import sys\n"
            "import trading_bot.discord_monitor.config, trading_bot.discord_monitor.access\n"
            "import trading_bot.discord_monitor.render, trading_bot.discord_monitor.commands\n"
            "import trading_bot.discord_monitor.notifications, trading_bot.discord_monitor.service\n"
            "import trading_bot.discord_monitor.gateway, trading_bot.tools.discord_bot\n"
            "print('\\n'.join(sorted(sys.modules)))\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        loaded = result.stdout.split()
        self.assertNotIn("discord", loaded)  # discord.py is imported only when running.
        leaked = [name for name in loaded if name.startswith(FORBIDDEN_PREFIXES)]
        self.assertEqual(leaked, [])

    def test_no_order_capable_calls_in_the_monitor(self):
        package = ROOT / "src/trading_bot/discord_monitor"
        sources = [path.read_text() for path in package.glob("*.py")]
        sources.append((ROOT / "src/trading_bot/tools/discord_bot.py").read_text())
        for needle in ("createPosition", "closePosition", "TradingApi", "load_credentials",
                       "ManagementStore(", "ManagementPublisher", ".env\"", "Intents.all",
                       "message_content"):
            self.assertFalse(any(needle in source for source in sources), needle)


class ToolTests(unittest.TestCase):
    def config_file(self, text=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "discord.conf"
        path.write_text(text or config_text())
        os.chmod(path, 0o600)
        return path, Path(directory.name) / "runtime"

    def test_help_and_missing_extra_work_without_discord(self):
        path, runtime = self.config_file()
        result = run_python(
            "import sys\n"
            "sys.modules['discord'] = None  # As if the extra were not installed.\n"
            "from trading_bot.tools import discord_bot\n"
            "code = discord_bot.main(['--config', sys.argv[1], '--runtime-dir', sys.argv[2]])\n"
            "print('exit', code)\n"
            "discord_bot.main(['--help'])\n", str(path), str(runtime))
        self.assertIn("exit 2", result.stdout)
        self.assertIn("usage: tb-discord", result.stdout)
        self.assertIn("discord_extra_not_installed", result.stderr)
        self.assertIn("uv sync --locked --extra discord", result.stderr)
        self.assertNotIn(TOKEN, result.stdout + result.stderr)

    def test_check_config_prints_a_summary_without_secrets(self):
        from trading_bot.tools import discord_bot
        path, runtime = self.config_file()
        import io
        from contextlib import redirect_stdout
        with redirect_stdout(io.StringIO()) as output, \
                self.assertLogs("trading_bot", level="DEBUG") as logs:
            logging.getLogger("trading_bot").debug("start")
            code = discord_bot.main(["--config", str(path), "--runtime-dir", str(runtime),
                                     "--check-config"])
        self.assertEqual(code, 0)
        summary = json.loads(output.getvalue())
        self.assertEqual(summary["recorded_instances"], 0)
        self.assertTrue(summary["notification_channels"]["orders"])
        shown = output.getvalue() + "\n".join(logs.output)
        for secret in (TOKEN, str(GUILD), str(USER), str(CONTROL)):
            self.assertNotIn(secret, shown)

    def test_configuration_errors_exit_2_with_a_code(self):
        from trading_bot.tools import discord_bot
        path, runtime = self.config_file(config_text(DISCORD_ALLOWED_USER_IDS=""))
        import io
        from contextlib import redirect_stderr
        with redirect_stderr(io.StringIO()) as errors:
            code = discord_bot.main(["--config", str(path), "--check-config"])
        self.assertEqual(code, 2)
        self.assertEqual(errors.getvalue().strip(), "tb-discord: discord_user_allowlist_required")


# --- discord.py adapter ---------------------------------------------------------

def guild_channel(kind="TextChannel", guild=GUILD):
    """A fetched channel of ``kind`` (a discord.py class name) in ``guild``."""
    import discord
    channel = MagicMock(spec=getattr(discord, kind))
    channel.guild = SimpleNamespace(id=guild) if guild is not None else None
    return channel


def fake_interaction(user=USER, guild=GUILD, channel=CONTROL, command="status", client=None):
    import discord
    response = SimpleNamespace(is_done=MagicMock(return_value=False), send_message=AsyncMock(),
                               defer=AsyncMock())
    return SimpleNamespace(user=SimpleNamespace(id=user) if user else None, guild_id=guild,
                           channel_id=channel, command=SimpleNamespace(name=command),
                           type=discord.InteractionType.application_command, response=response,
                           followup=SimpleNamespace(send=AsyncMock()), client=client)


@unittest.skipUnless(HAS_DISCORD, "the discord extra is not installed")
class GatewayTests(StoreCase, unittest.IsolatedAsyncioTestCase):
    def build(self):
        from trading_bot.discord_monitor import gateway
        self.config = make_config()
        services = []

        def factory(transport):
            service = DiscordService(self.config, self.interface(), transport,
                                     clock=lambda: self.now)
            services.append(service)
            return service

        client = gateway.build_client(self.config, factory)
        self.addAsyncCleanup(client.close)
        return client, services[0]

    async def test_least_privilege_guild_commands(self):
        import discord
        client, service = self.build()
        self.assertEqual(client.intents.value, discord.Intents.none().value)
        self.assertFalse(client.intents.message_content)
        commands = client.tree.get_commands(guild=discord.Object(id=GUILD))
        self.assertEqual({command.name for command in commands}, set(commands_module.COMMANDS))
        self.assertEqual(client.tree.get_commands(), [])  # Nothing global.
        for command in commands:
            payload = command.to_dict(client.tree)
            self.assertEqual(payload["contexts"], [0], command.name)  # Guild only.
            self.assertEqual(payload["integration_types"], [0], command.name)
            self.assertIsNone(payload.get("default_member_permissions"))
        self.assertIsInstance(service.transport.client, discord.Client)

    async def test_every_interaction_is_authorized(self):
        from trading_bot.discord_monitor import access as access_module
        client, _ = self.build()
        self.assertTrue(await client.tree.interaction_check(fake_interaction()))
        for interaction in (fake_interaction(guild=None), fake_interaction(user=STRANGER),
                            fake_interaction(guild=GUILD + 5), fake_interaction(channel=OTHER_CHANNEL),
                            fake_interaction(user=None)):
            with self.assertLogs("trading_bot.discord_monitor.access", level="WARNING"):
                self.assertFalse(await client.tree.interaction_check(interaction))
            interaction.response.send_message.assert_awaited_once_with(
                access_module.DENIED_TEXT, ephemeral=True)

    async def test_commands_reply_ephemerally_without_mentions(self):
        import discord
        self.record()
        client, _ = self.build()
        command = client.tree.get_command("status", guild=discord.Object(id=GUILD))
        interaction = fake_interaction(client=client)
        await command.callback(interaction, None, None)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        kwargs = interaction.followup.send.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertEqual(kwargs["allowed_mentions"].to_dict()["parse"], [])
        self.assertEqual(kwargs["embeds"][0].title, "[DEMO] hma-eurusd · status")
        denied = fake_interaction(user=STRANGER, client=client)
        with self.assertLogs("trading_bot.discord_monitor.access", level="WARNING"):
            await command.callback(denied, None, None)
        denied.response.defer.assert_not_awaited()
        denied.followup.send.assert_not_awaited()

    async def test_transport_maps_discord_failures(self):
        import aiohttp
        import discord
        from trading_bot.discord_monitor.gateway import DiscordTransport
        channel = SimpleNamespace(send=AsyncMock())
        client = SimpleNamespace(get_partial_messageable=MagicMock(return_value=channel),
                                 fetch_channel=AsyncMock(return_value=guild_channel()))
        transport = DiscordTransport(client, GUILD)
        await transport.send(ORDERS_CHANNEL, [render.embed("title", "body")])
        sent = channel.send.await_args.kwargs
        self.assertEqual(sent["embeds"][0].title, "title")
        self.assertEqual(sent["allowed_mentions"].to_dict()["parse"], [])

        def http(status):
            return SimpleNamespace(status=status, reason="synthetic")

        cases = [(discord.Forbidden(http(403), "no"), DeliveryRejected, "missing_access"),
                 (discord.NotFound(http(404), "no"), DeliveryRejected, "unknown_channel"),
                 (discord.HTTPException(http(400), "no"), DeliveryRejected, "message_refused"),
                 (discord.DiscordServerError(http(503), "no"), TransportUnavailable, None),
                 (discord.RateLimited(12.5), RateLimited, None),
                 (aiohttp.ClientConnectionError(), TransportUnavailable, "network_error"),
                 (asyncio.TimeoutError(), TransportUnavailable, "network_error")]
        for failure, expected, reason in cases:
            with self.subTest(failure=type(failure).__name__):
                channel.send = AsyncMock(side_effect=failure)
                with self.assertRaises(expected) as caught:
                    await transport.send(ORDERS_CHANNEL, [render.embed("t")])
                if reason:
                    self.assertEqual(caught.exception.reason, reason)
                if expected is RateLimited:
                    self.assertEqual(caught.exception.retry_after, 12.5)

    async def test_notifications_go_only_to_verified_channels_of_the_guild(self):
        import aiohttp
        import discord
        from trading_bot.discord_monitor.gateway import DiscordTransport
        channel = SimpleNamespace(send=AsyncMock())
        client = SimpleNamespace(get_partial_messageable=MagicMock(return_value=channel),
                                 fetch_channel=AsyncMock())
        clock = [0.0]
        transport = DiscordTransport(client, GUILD, revalidate_after=60.0,
                                     monotonic=lambda: clock[0])

        def http(status):
            return SimpleNamespace(status=status, reason="synthetic")

        refused = [
            (guild_channel(guild=GUILD + 1), DeliveryRejected, "channel_not_in_guild"),
            (guild_channel("DMChannel", guild=None), DeliveryRejected, "channel_not_in_guild"),
            (guild_channel("GroupChannel", guild=None), DeliveryRejected, "channel_not_in_guild"),
            (guild_channel("ForumChannel"), DeliveryRejected, "unsupported_channel"),
            (guild_channel("CategoryChannel"), DeliveryRejected, "unsupported_channel"),
            (discord.Forbidden(http(403), "no"), DeliveryRejected, "channel_not_verifiable"),
            (discord.NotFound(http(404), "no"), DeliveryRejected, "unknown_channel"),
            (discord.InvalidData("unknown type"), DeliveryRejected, "unsupported_channel"),
            (discord.DiscordServerError(http(502), "no"), TransportUnavailable, None),
            (aiohttp.ClientConnectionError(), TransportUnavailable, "network_error"),
            (discord.RateLimited(40.0), RateLimited, None),
        ]
        for outcome, expected, reason in refused:
            with self.subTest(outcome=outcome):
                client.fetch_channel = AsyncMock(
                    **({"side_effect": outcome} if isinstance(outcome, BaseException)
                       else {"return_value": outcome}))
                with self.assertRaises(expected) as caught:
                    await transport.send(ORDERS_CHANNEL, [render.embed("private")])
                if reason:
                    self.assertEqual(caught.exception.reason, reason)
                channel.send.assert_not_awaited()  # Nothing sent before verification.
                client.get_partial_messageable.assert_not_called()

        for kind in ("TextChannel", "Thread", "VoiceChannel"):
            with self.subTest(kind=kind):
                transport._verified.clear()
                client.fetch_channel = AsyncMock(return_value=guild_channel(kind))
                await transport.send(ORDERS_CHANNEL, [render.embed("ok")])
                client.get_partial_messageable.assert_called_with(ORDERS_CHANNEL, guild_id=GUILD)
        # Reused until revalidation; dropped when Discord refuses a send.
        fetches = client.fetch_channel.await_count
        await transport.send(ORDERS_CHANNEL, [render.embed("ok")])
        self.assertEqual(client.fetch_channel.await_count, fetches)
        clock[0] += 61
        await transport.send(ORDERS_CHANNEL, [render.embed("ok")])
        self.assertEqual(client.fetch_channel.await_count, fetches + 1)
        channel.send = AsyncMock(side_effect=discord.Forbidden(http(403), "no"))
        with self.assertRaises(DeliveryRejected):
            await transport.send(ORDERS_CHANNEL, [render.embed("ok")])
        channel.send = AsyncMock()
        await transport.send(ORDERS_CHANNEL, [render.embed("ok")])
        self.assertEqual(client.fetch_channel.await_count, fetches + 2)

    async def test_startup_reports_misconfigured_notification_channels(self):
        import discord
        client, _ = self.build()

        async def fetch(channel_id):
            return guild_channel(guild=GUILD if channel_id != ERRORS_CHANNEL else GUILD + 1)

        client.fetch_channel = fetch
        with self.assertLogs("trading_bot.discord_monitor.gateway", level="WARNING") as logs:
            await client._check_channels()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("channel errors refused reason=channel_not_in_guild", logs.output[0])
        self.assertNotIn(str(ERRORS_CHANNEL), logs.output[0])


if __name__ == "__main__":
    unittest.main()
