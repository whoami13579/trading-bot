"""Offline tests of the issue #17 collection harness: guard, plan, collector. No network."""

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import requests

from trading_bot.api.network_errors import TradingUnavailable
from trading_bot.config.paths import ROOT

RESEARCH = ROOT / "research" / "candle-publication-latency"
sys.path.insert(0, str(RESEARCH))

from candle_latency import candles, collector, plan  # noqa: E402
from candle_latency.guard import DEMO_HOST, BlockedRequest, ReadOnlyDemoGuard, check  # noqa: E402

B = int(datetime(2026, 12, 15, 8, tzinfo=timezone.utc).timestamp())  # A HOUR_4 boundary.


def config(**changes):
    values = dict(name="t", series=(("EURUSD", "MINUTE_5"), ("EURUSD", "HOUR_4"), ("GOLD", "MINUTE_5")),
                  offsets={"MINUTE_5": (2, 5, 10, 300), "HOUR_4": (2, 5, 10, 300)},
                  rows={"MINUTE_5": 4, "HOUR_4": 4}, workers=2, max_rate=8.0)
    return plan.Config(**{**values, **changes})


def candle(start, close=1.1, **changes):
    price = {"bid": close, "ask": round(close + 0.0001, 5)}
    return {"snapshotTimeUTC": candles.iso(start)[:-1], "snapshotTime": "2000-01-01T00:00:00",
            "openPrice": price, "highPrice": price, "lowPrice": price, "closePrice": price,
            "lastTradedVolume": 1, **changes}


class CandleTests(unittest.TestCase):
    def test_timestamps_are_utc_interval_starts(self):
        self.assertEqual(candles.epoch("2026-12-15T08:00:00"), B)
        self.assertEqual(candles.epoch("2026-12-15T16:00:00+08:00"), B)
        self.assertEqual(candles.iso(B), "2026-12-15T08:00:00Z")
        with self.assertRaises(candles.MalformedCandles):
            candles.epoch("2026-12-15T08:00:00.500")

    def test_local_snapshot_time_is_never_used(self):
        self.assertEqual(candles.parse({"prices": [candle(B)]})[0][candles.START], B)

    def test_malformed_unordered_and_non_finite_responses_are_rejected(self):
        bad = [{}, {"prices": None}, {"prices": [{}]}, {"prices": [candle(B), candle(B)]},
               {"prices": [candle(B + 300), candle(B)]}, {"prices": [candle(B, float("nan"))]},
               {"prices": [candle(B, openPrice={"bid": True, "ask": 1})]}]
        for payload in bad:
            with self.subTest(payload=payload), self.assertRaises(candles.MalformedCandles):
                candles.parse(payload)

    def test_fingerprint_covers_prices_not_volume(self):
        one, same, other = candles.parse({"prices": [
            candle(B), candle(B + 300, lastTradedVolume=9), candle(B + 600, 1.2)]})
        self.assertEqual(candles.fingerprint(one), candles.fingerprint(same))
        self.assertNotEqual(candles.fingerprint(one), candles.fingerprint(other))

    def test_completed_forming_missing_and_misaligned_are_distinct(self):
        def seen(*starts):
            return candles.classify(candles.parse({"prices": [candle(s) for s in starts]}), "MINUTE_5", B)
        both = seen(B - 300, B)
        self.assertTrue(both["expected"] and both["forming"])
        waiting = seen(B - 600, B - 300)
        self.assertTrue(waiting["expected"] and not waiting["forming"])
        missing = seen(B - 900, B - 600)
        self.assertFalse(missing["expected"] or missing["forming"])
        self.assertEqual(seen(B - 450)["misaligned"], 1)
        self.assertEqual(seen(B, B + 300)["later"], 1)


class PlanTests(unittest.TestCase):
    def test_points_are_boundary_plus_offset_in_due_order(self):
        points = list(plan.plan(config(), B - 10, B + 620))
        self.assertEqual([p.due for p in points], sorted(p.due for p in points))
        self.assertTrue(all(p.due == p.boundary + p.offset for p in points))
        self.assertEqual({p.boundary for p in points if p.timeframe == "HOUR_4"}, {B})
        self.assertEqual({p.boundary for p in points if p.timeframe == "MINUTE_5"}, {B, B + 300})

    def test_only_boundaries_with_a_complete_window_and_none_in_the_past(self):
        points = list(plan.plan(config(), B + 1, B + 899))
        self.assertEqual({p.boundary for p in points}, {B + 300})  # B is past; B+600 would be cut.

    def test_no_series_is_always_read_last(self):
        first = {plan.boundary_points(config(), B + 300 * i)[0].epic for i in range(1, 5)}
        self.assertEqual(first, {"EURUSD", "GOLD"})

    def test_rarest_timeframe_first_at_equal_due_time(self):
        self.assertEqual(plan.boundary_points(config(), B)[0].timeframe, "HOUR_4")

    def test_tolerance_never_reaches_the_next_offset(self):
        offsets = (2, 5, 10, 300)
        for i, offset in enumerate(offsets[:-1]):
            self.assertLess(offset + plan.tolerance(offsets, i), offsets[i + 1])

    def test_budget(self):
        result = plan.budget(config(), B, B + 300)
        self.assertEqual((result["requests"], result["peak_requests"]), (12, 9))
        self.assertEqual(result["peak_capacity"], 80)

    def test_rate_must_stay_below_the_broker_limit(self):
        for rate in (0, 10, 50):
            with self.assertRaises(ValueError):
                config(max_rate=rate)

    def test_committed_configurations_are_valid_and_within_budget(self):
        for path in sorted((RESEARCH / "config").glob("*.json")):
            loaded = plan.load(path)
            result = plan.budget(loaded, B, B + 86400)
            self.assertLess(result["per_second"], loaded.max_rate / 4, path.name)


class GuardTests(unittest.TestCase):
    BASE = f"https://{DEMO_HOST}/api/v1"

    def test_allowlist(self):
        for method, path in (("POST", "/session"), ("GET", "/time"), ("GET", "/prices/EURUSD?max=4"),
                             ("GET", "/markets?epics=A,B"), ("GET", "/accounts")):
            check(method, self.BASE + path)

    def test_every_other_host_operation_and_path_is_blocked(self):
        blocked = [("GET", "https://api-capital.backend-capital.com/api/v1/time"),
                   ("GET", self.BASE.replace("https", "http") + "/time"),
                   ("GET", f"https://{DEMO_HOST}@example.com/api/v1/time"),
                   ("GET", f"https://user:x@{DEMO_HOST}/api/v1/time"),
                   ("GET", self.BASE + "/positions"), ("GET", self.BASE + "/prices/../positions"),
                   ("PUT", self.BASE + "/session"), ("DELETE", self.BASE + "/session"),
                   ("PUT", self.BASE + "/accounts/preferences"), ("POST", self.BASE + "/accounts/topUp")]
        blocked += [(m, self.BASE + p) for p in ("/positions", "/workingorders", "/positions/x")
                    for m in ("POST", "PUT", "DELETE", "PATCH")]
        for method, url in blocked:
            with self.subTest(method=method, url=url), self.assertRaises(BlockedRequest):
                check(method, url)

    def test_a_blocked_request_is_never_sent_and_latches_the_process(self):
        sent = []
        with patch.object(requests.sessions.Session, "send", lambda s, r, **k: sent.append(r.url)):
            with ReadOnlyDemoGuard(10):
                with self.assertRaises(BlockedRequest):
                    requests.post(self.BASE + "/positions", json={})
                with self.assertRaises(BlockedRequest):  # Even an allowed read, afterwards.
                    requests.get(self.BASE + "/time")
        self.assertEqual(sent, [])

    def test_blocked_request_is_not_an_ordinary_exception(self):
        self.assertFalse(issubclass(BlockedRequest, Exception))

    def test_request_budget_and_transport_options(self):
        seen = []

        def send(session, request, **options):
            seen.append(options)
            response = requests.Response()
            response.status_code = 200
            return response
        with patch.object(requests.sessions.Session, "send", send):
            with ReadOnlyDemoGuard(1) as guard:
                requests.get(self.BASE + "/time", verify=False)
                with self.assertRaisesRegex(BlockedRequest, "budget"):
                    requests.get(self.BASE + "/time")
        self.assertEqual((seen[0]["verify"], seen[0]["allow_redirects"]), (True, False))
        self.assertEqual((guard.sent, guard.by_endpoint), (1, {"GET /time": 1}))
        self.assertEqual(guard.exchange()["status"], 200)


class FakeGuard:
    sent, by_endpoint = 0, {}

    def clear(self):
        self.last = None

    def exchange(self):
        now = datetime.now(timezone.utc)
        return {"sent_utc": now, "done_utc": now, "sent_mono": 0.0, "done_mono": 0.1, "status": 200}


class FakeClient:
    """Serves candles up to the current virtual time; can fail once or crash."""

    def __init__(self, failures=()):
        self.failures = list(failures)
        self.mutations_forbidden = False
        self.recoveries = 0

    def forbid_mutations(self):
        self.mutations_forbidden = True

    def configure_read_retries(self, policy):
        assert policy is None

    def getServerTime(self):
        return {"serverTime": B * 1000}

    def getHistoricalPrices(self, epic, timeframe, count):
        if self.failures and count != 1000:
            raise self.failures.pop(0)
        return {"prices": [candle(B - 300), candle(B)]}, 200

    def getMarketsDetails(self, epics):
        return {"marketDetails": [{"instrument": {"epic": e}, "snapshot": {
            "marketStatus": "TRADEABLE", "bid": 1, "offer": 2, "updateTime": "x"}} for e in epics]}

    def recovered_client(self):
        self.recoveries += 1
        return self


class CollectorTests(unittest.TestCase):
    """The real collector with an accelerated clock: 1 virtual second = 2 ms."""

    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.origin = time.monotonic()
        self.speed = 500
        self.enterContext(patch.object(collector, "utc_now", self.now))
        self.enterContext(patch.object(collector, "RECOVERY_DELAYS", (0,)))
        self.enterContext(patch.object(collector, "CLOCK_STEP_SECONDS", float("inf")))

    def now(self):
        return B - 30 + (time.monotonic() - self.origin) * self.speed

    def run_collector(self, client, *, seconds=700, before=None, store=None):
        store = store or collector.RunStore("run", self.directory)
        runner = collector.Collector(config(max_rate=9.9, quotes=("EURUSD",), quote_offsets=(2, 60)), store,
                                     FakeGuard(), lambda: client, end=B + seconds)
        runner.gate.interval = 0
        wait = runner.stop.wait
        runner.stop.wait = lambda seconds=None: wait(None if seconds is None else seconds / self.speed)
        runner.gate._wait = runner.session._wait = runner.stop.wait
        if before:
            before(runner)
        try:
            return runner, runner.run()
        finally:
            store.close()

    def records(self, kind):
        lines = (self.directory / "run" / "observations.jsonl").read_text().splitlines()
        return [r for r in map(json.loads, lines) if r["k"] == kind]

    def test_bounded_run_records_every_planned_point_once_and_ends(self):
        client = FakeClient()
        _, completed = self.run_collector(client)
        self.assertTrue(completed and client.mutations_forbidden)
        points = [(r["epic"], r["tf"], r["b"], r["off"]) for k in ("obs", "miss", "quote")
                  for r in self.records(k)]
        expected = [(p.epic, p.timeframe, p.boundary, p.offset) for p in plan.plan(
            config(quotes=("EURUSD",), quote_offsets=(2, 60)), B - 1, B + 700)]
        self.assertCountEqual(points, expected)
        self.assertEqual({r["label"] for r in self.records("context")}, {"start", "end"})
        state = collector.RunStore("run", self.directory).load()
        self.assertEqual(state["status"], "completed")
        first = self.records("obs")[0]
        self.assertLessEqual(first["sent"], first["done"])
        self.assertEqual(first["rows"][0][candles.START], B - 300)

    def test_graceful_stop_interrupts_the_wait_and_is_checkpointed(self):
        runner, completed = self.run_collector(
            FakeClient(), seconds=10**7,
            before=lambda r: threading.Timer(0.3, r.request_stop, ["SIGTERM"]).start())
        self.assertFalse(completed)
        self.assertEqual(self.records("event")[-1]["reason"], "SIGTERM")
        self.assertEqual(collector.RunStore("run", self.directory).load()["status"], "stopped_SIGTERM")

    def test_failed_read_is_recorded_once_then_the_session_recovers(self):
        client = FakeClient([TradingUnavailable("http_429"), TradingUnavailable("read_timeout")])
        _, completed = self.run_collector(client)
        self.assertTrue(completed)
        self.assertCountEqual([r["err"] for r in self.records("obs") if r.get("err")],
                              ["http_429", "read_timeout"])
        self.assertGreaterEqual(client.recoveries, 1)

    def test_blocked_request_stops_every_worker_and_propagates(self):
        with self.assertRaises(BlockedRequest):
            self.run_collector(FakeClient([BlockedRequest("unlisted_operation_blocked")]))
        self.assertEqual(self.records("event")[-1]["reason"], "BlockedRequest")

    def test_late_point_is_missed_not_replayed(self):
        store = collector.RunStore("run", self.directory)
        runner = collector.Collector(config(), store, FakeGuard(), FakeClient, end=B + 700)
        runner.session.start()
        runner._observe(plan.Point(int(self.now()) - 50, "EURUSD", "MINUTE_5", B, 2, 1.5))
        store.close()
        self.assertEqual(len(self.records("miss")), 1)
        self.assertEqual(self.records("obs"), [])

    def test_resume_keeps_the_original_end_and_configuration(self):
        calls = []

        class Stub:
            def __init__(self, config, store, guard, connect, *, end, segment):
                calls.append((end, segment))

            def run(self):
                return False
        loaded = config(digest="abc")
        with patch.object(collector, "Collector", Stub):
            collector.collect(loaded, "r1", hours=5, directory=self.directory, connect=None)
            collector.collect(loaded, "r1", directory=self.directory, connect=None)
            self.assertEqual(calls[0][0], calls[1][0])
            self.assertEqual([segment for _, segment in calls], [1, 2])
            with self.assertRaises(FileExistsError):
                collector.collect(loaded, "r1", hours=5, directory=self.directory, connect=None)
            with self.assertRaisesRegex(ValueError, "config_changed"):
                collector.collect(config(digest="other"), "r1", directory=self.directory, connect=None)
            with patch.object(collector, "utc_now", lambda: B + 10**6), \
                 self.assertRaisesRegex(ValueError, "past_its_end"):
                collector.collect(loaded, "r1", directory=self.directory, connect=None)

    def test_only_one_collector_at_a_time(self):
        with collector.single_instance(self.directory):
            with self.assertRaises(collector.AlreadyRunning):
                with collector.single_instance(self.directory):
                    pass
        with collector.single_instance(self.directory):
            pass


if __name__ == "__main__":
    unittest.main()
