"""Confirmed stop-and-reverse on the shared single-position engine (issue #10).

A reversal is an explicit close of the owned deal, its broker confirmation and
position-list reconciliation, a revalidation, and only then one opening order.
Offline only: the method-level fake DEMO broker and deterministic clock of
test_single_position_execution, with the real CycleGuard, PendingOrders,
NetworkSupervisor and GracefulShutdown; LIVE engine cases use a gate double that
keeps the real gate's opening-order counter. ``LiveGateClosureTests`` instead run
the real sma strategy through the real LIVE client and ``LiveExecution`` gate with
a mocked broker (HTTP transport and read endpoints).
"""

from datetime import timedelta
import json
import signal
import unittest
from unittest.mock import Mock, patch

import isolated_state  # noqa: F401 (temporary default management store)

from test_execution_assumptions import LiveGateCase, run_live_sma
from test_single_position_execution import BOUNDARY, Broker, Gate, Harness, arguments, minutes
from trading_bot.api.client import TradingApi
from trading_bot.api.network_errors import TradingUnavailable
from trading_bot.execution import single_position as engine
from trading_bot.execution.single_position import (
    BUY, FLAT, HOLD, REFUSE_REVERSAL, SELL, STOP_AND_REVERSE, ExecutionHalted,
    SinglePositionExecution, SinglePositionStrategy,
)
from trading_bot.risk.live_execution import LiveExecution, LiveSafetyStop
from trading_bot.risk.live_risk import IntegrationError


class ReversingHarness(Harness):
    """The engine harness with the strategy declaring ``STOP_AND_REVERSE``."""

    reversal = STOP_AND_REVERSE

    def build(self, *extra):
        self.waits = []
        self.args = arguments(*self.flags, *extra)
        strategy = SinglePositionStrategy(
            key="test", symbol="EURUSD", size=100, schedule=[0, 30], signal=self.signal,
            target=self.target_of, probes=(("MINUTE_30", 48),), days=self.days,
            reversal=self.reversal)
        return SinglePositionExecution(strategy, self.args, connect=self.connect, wait=self.wait)


def spaced(*seconds):
    """Boundaries at these offsets from BOUNDARY, for cycles that outlast one minute."""
    return [BOUNDARY + timedelta(seconds=value) for value in seconds]


# A reversal whose close stays unconfirmed polls until its boundary is stale
# (--max-signal-delay 120 s), so later boundaries must lie beyond that.
SLOW = spaced(0, 60, 240, 420, 600, 780)


def net(broker, epic="EURUSD"):
    return sum(size if side == BUY else -size for e, _, side, size in broker.positions if e == epic)


def after_close(broker, action):
    """Run ``action(broker)`` once, at the first broker call after the first close."""
    state = {"closed": False, "done": False}

    def hook(name):
        if name == "close":
            state["closed"] = True
        elif state["closed"] and not state["done"]:
            state["done"] = True
            action(broker, name)

    broker.hook = hook
    return state


class TransitionTests(unittest.TestCase):
    def test_repeated_reversals_hold_the_simulated_net_position_on_both_account_modes(self):
        for mode in ("netting", "hedging"):
            with self.subTest(mode=mode):
                snapshots = []

                def record(run, index):
                    if index:  # After the previous boundary's transition and its confirmation.
                        snapshots.append((net(run.broker), len(run.broker.positions),
                                          run.execution.ownership.deals()))

                run = ReversingHarness(self, [BUY, SELL, BUY, SELL, HOLD],
                                       broker=Broker(None, mode), on_boundary=record)
                run.run()
                self.assertEqual([s[0] for s in snapshots], [100, -100, 100, -100])
                self.assertEqual([s[1] for s in snapshots], [1, 1, 1, 1])  # Never two positions.
                self.assertEqual([s[2] for s in snapshots], [
                    {"deal-1": BUY}, {"deal-3": SELL}, {"deal-5": BUY}, {"deal-7": SELL}])
                # The actual requests: an explicit close by deal ID before every opposite entry.
                self.assertEqual(run.orders, [
                    ("open", BUY), ("close", "deal-1"), ("open", SELL), ("close", "deal-3"),
                    ("open", BUY), ("close", "deal-5"), ("open", SELL)])
                self.assertEqual(run.output.count("Reversal entry submitted"), 3)
                self.assertEqual(run.execution.status()["phase"], "open")

    def test_each_target_maps_to_the_documented_action(self):
        cases = (
            ([BUY], [("open", BUY)]),
            ([SELL], [("open", SELL)]),
            ([BUY, BUY], [("open", BUY)]),
            ([SELL, SELL], [("open", SELL)]),
            ([BUY, SELL], [("open", BUY), ("close", "deal-1"), ("open", SELL)]),
            ([SELL, BUY], [("open", SELL), ("close", "deal-1"), ("open", BUY)]),
            ([BUY, FLAT], [("open", BUY), ("close", "deal-1")]),
            ([SELL, FLAT], [("open", SELL), ("close", "deal-1")]),
            ([BUY, HOLD, HOLD], [("open", BUY)]),
            ([HOLD, FLAT], []),
        )
        for signals, orders in cases:
            with self.subTest(signals=signals):
                run = ReversingHarness(self, signals + [HOLD])
                run.run()
                self.assertEqual(run.orders, orders)

    def test_the_closure_is_confirmed_and_reconciled_before_the_opposite_entry(self):
        run = ReversingHarness(self, [BUY, SELL])
        run.run()
        calls = run.broker.calls
        close, entry = calls.index("close"), len(calls) - 1 - calls[::-1].index("open")
        between = calls[close + 1:entry]
        # Confirmation, then the account position list (reconciliation), then the
        # engine's own position read, then session/account revalidation.
        order = [between.index(name) for name in (
            "getPositionOrderConfirmation", "getAllPositions", "getAllPositionsList",
            "prepare_trading_cycle")]
        self.assertEqual(order, sorted(order))
        self.assertIn("Order confirmed operation=close", run.output)
        self.assertLess(run.output.index("Order confirmed operation=close"),
                        run.output.index("Reversal entry submitted"))

    def test_the_new_position_is_confirmed_before_ownership_is_recorded(self):
        owned_at_boundary = []
        broker = Broker(None)
        broker.unlisted_opens = True  # Every new position is listed one boundary late.

        def list_late(run, index):
            owned_at_boundary.append(run.execution.ownership.deals())
            run.broker.hidden.clear()

        run = ReversingHarness(self, [BUY, SELL, HOLD], broker=broker, on_boundary=list_late)
        run.run()
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1"), ("open", SELL)])
        # Boundary 1 waits for deal-1 to be listed; deal-3 is owned only once listed.
        self.assertEqual(owned_at_boundary[1], {})
        self.assertEqual(run.execution.ownership.deals(), {"deal-3": SELL})


class ConfirmationTimingTests(unittest.TestCase):
    def test_a_close_confirmed_within_the_boundary_completes_the_reversal(self):
        broker = Broker(None)
        checks = {"n": 0}

        def lag_then_release(name):
            if name == "close":
                broker.lag = True
            if name == "getPositionOrderConfirmation" and broker.lag:
                checks["n"] += 1
                if checks["n"] == 4:
                    broker.release()

        broker.hook = lag_then_release
        run = ReversingHarness(self, [BUY, SELL, HOLD], broker=broker)
        run.run()
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1"), ("open", SELL)])
        self.assertIn("Reversal entry submitted", run.output)

    def test_a_close_confirmed_after_the_signal_expired_never_uses_that_signal(self):
        broker = Broker(None)
        broker.hook = lambda name: name == "close" and setattr(broker, "lag", True)

        def release(run, index):
            if index == 3:
                run.broker.release()

        # Boundary 1: SELL reversal, close unconfirmed while the signal is valid.
        # Boundary 2: the close is still pending: no decision. Boundary 3 (inside the
        # 300 s confirmation deadline): confirmed, flat; the fresh decision is HOLD, so
        # nothing opens. Boundary 4 decides SELL from flat.
        run = ReversingHarness(self, [BUY, SELL, HOLD, SELL, HOLD], broker=broker,
                               on_boundary=release, boundaries=spaced(0, 60, 210, 300, 360, 420))
        run.run()
        self.assertIn("Reversal entry abandoned reason=close_confirmation_pending", run.output)
        self.assertIn("reason=stale_boundary stage=reversal_confirmation", run.output)
        self.assertIn("reason=order_confirmation_pending", run.output)
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1"), ("open", SELL)])
        # The SELL order belongs to boundary 4's decision, made from the verified flat state.
        self.assertEqual(run.seen, [(BUY, None), (SELL, BUY), (HOLD, None), (SELL, None),
                                    (HOLD, SELL)])
        self.assertEqual((len(run.boundaries), run.decisions), (6, 5))  # Boundary 2 decided nothing.

    def test_a_close_never_confirmed_stops_at_the_deadline_without_an_entry(self):
        broker = Broker(None)
        broker.hook = lambda name: name == "close" and setattr(broker, "lag", True)
        run = ReversingHarness(self, [BUY, SELL, SELL], broker=broker, boundaries=SLOW)
        stopped = run.run(expect=TradingUnavailable)
        self.assertEqual(stopped.reason, "order_confirmation_unresolved")
        self.assertTrue(stopped.outcome_uncertain)
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])  # Never resent.

    def test_an_accepted_close_still_listed_is_never_treated_as_closed(self):
        broker = Broker(None)

        def keep_listed(name):
            if name == "close":
                broker.lag = True
            if name == "getPositionOrderConfirmation" and broker.lag:
                broker.lag = False  # Confirmation published; the closed deal stays listed.

        broker.hook = keep_listed
        run = ReversingHarness(self, [BUY, SELL, SELL], broker=broker, boundaries=SLOW)
        stopped = run.run(expect=TradingUnavailable)
        self.assertEqual(stopped.reason, "order_confirmation_unresolved")
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
        self.assertEqual([p[1] for p in broker.positions], ["deal-1"])


class RejectedAndPartialClosureTests(unittest.TestCase):
    def assert_stopped_without_entry(self, run, error, reason):
        stopped = run.run(expect=error)
        self.assertEqual(stopped.reason, reason)
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
        return stopped

    def test_rejected_close_confirmation_stops(self):
        run = ReversingHarness(self, [BUY, SELL, SELL])
        after_close(run.broker, lambda b, name: setattr(b, "confirm_status", "REJECTED"))
        stopped = self.assert_stopped_without_entry(run, TradingUnavailable,
                                                    "order_confirmation_mismatch")
        self.assertTrue(stopped.outcome_uncertain)

    def test_rejected_close_request_stops(self):
        run = ReversingHarness(self, [BUY, SELL, SELL])
        run.broker.hook = lambda name: name == "close" and setattr(run.broker, "status", 400)
        self.assert_stopped_without_entry(run, ExecutionHalted, "order_response_unexpected")
        self.assertIn("close answered HTTP 400", run.output)

    def test_partial_closure_stops_whatever_the_position_list_shows(self):
        def partially(value):
            return {**value, "affectedDeals": [{"dealId": "deal-1", "status": "PARTIALLY_CLOSED"}]}

        for remainder in ("same_deal", "new_deal"):
            with self.subTest(remainder=remainder):
                run = ReversingHarness(self, [BUY, SELL, SELL])

                def partial(broker, name, _remainder=remainder):
                    broker.tamper = lambda v: partially(v) if "epic" in v and "direction" not in v else v
                    broker.add("deal-1" if _remainder == "same_deal" else "remainder-1", BUY, size=50)

                after_close(run.broker, partial)
                self.assert_stopped_without_entry(run, TradingUnavailable,
                                                  "order_confirmation_mismatch")
                self.assertIn("detail=close_not_fully_closed", run.output)
                self.assertEqual(net(run.broker), 50)  # Nothing else was sent; left for review.

    def test_a_close_confirmation_naming_another_deal_stops(self):
        run = ReversingHarness(self, [BUY, SELL, SELL])
        other = lambda v: ({**v, "affectedDeals": [{"dealId": "other", "status": "FULLY_CLOSED"}]}
                           if "direction" not in v else v)
        after_close(run.broker, lambda b, name: setattr(b, "tamper", other))
        self.assert_stopped_without_entry(run, TradingUnavailable, "order_confirmation_mismatch")

    def test_a_close_confirmation_without_its_deal_stops(self):
        run = ReversingHarness(self, [BUY, SELL, SELL])
        bare = lambda v: {k: x for k, x in v.items() if k != "affectedDeals"} if "direction" not in v else v
        after_close(run.broker, lambda b, name: setattr(b, "tamper", bare))
        self.assert_stopped_without_entry(run, TradingUnavailable, "order_confirmation_mismatch")

    def test_a_plain_close_keeps_the_existing_confirmation_rules(self):
        # Only reversal closes require FULLY_CLOSED; a FLAT close is unchanged (issue #9).
        run = ReversingHarness(self, [BUY, FLAT, HOLD])
        bare = lambda v: {k: x for k, x in v.items() if k != "affectedDeals"} if "direction" not in v else v
        after_close(run.broker, lambda b, name: setattr(b, "tamper", bare))
        run.run()
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
        self.assertEqual(run.execution.ownership.deals(), {})


class OppositeEntryFailureTests(unittest.TestCase):
    def test_rejected_opposite_entry_stops_flat(self):
        run = ReversingHarness(self, [BUY, SELL, SELL])
        opens = {"n": 0}

        def reject_second_open(name):
            if name == "open":
                opens["n"] += 1
                if opens["n"] == 2:
                    run.broker.confirm_status = "REJECTED"

        run.broker.hook = reject_second_open
        stopped = run.run(expect=TradingUnavailable)
        self.assertEqual(stopped.reason, "order_confirmation_mismatch")
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1"), ("open", SELL)])

    def test_opposite_entry_with_an_unexpected_response_stops(self):
        run = ReversingHarness(self, [BUY, SELL, SELL])
        opens = {"n": 0}

        def fail_second_open(name):
            if name == "open":
                opens["n"] += 1
                run.broker.status = 500 if opens["n"] == 2 else 200

        run.broker.hook = fail_second_open
        stopped = run.run(expect=ExecutionHalted)
        self.assertEqual(stopped.reason, "order_response_unexpected")
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1"), ("open", SELL)])
        self.assertEqual(run.execution.ownership.deals(), {})  # The closed deal was released.


class NetworkTests(unittest.TestCase):
    def test_transport_failure_on_the_close_is_uncertain_and_never_recovered(self):
        for error in (TradingUnavailable("read_timeout", mutation=True), ValueError("malformed")):
            with self.subTest(error=type(error).__name__):
                run = ReversingHarness(self, [BUY, SELL, SELL])

                def fail_close(name, _error=error):
                    if name == "close":
                        run.broker.mutation_error = _error

                run.broker.hook = fail_close
                stopped = run.run(expect=(TradingUnavailable, ExecutionHalted))
                self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
                self.assertEqual(run.broker.recoveries, 0)
                if isinstance(error, ValueError):
                    self.assertEqual(stopped.reason, "order_outcome_uncertain")

    def test_transport_failure_on_the_opposite_entry_is_uncertain_and_never_recovered(self):
        run = ReversingHarness(self, [BUY, SELL, SELL])
        opens = {"n": 0}

        def fail_second_open(name):
            if name == "open":
                opens["n"] += 1
                if opens["n"] == 2:
                    run.broker.mutation_error = TradingUnavailable("read_timeout", mutation=True)

        run.broker.hook = fail_second_open
        stopped = run.run(expect=TradingUnavailable)
        self.assertTrue(stopped.outcome_uncertain)
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1"), ("open", SELL)])
        self.assertEqual(run.broker.recoveries, 0)

    def test_an_outage_while_confirming_the_close_resumes_without_a_duplicate(self):
        def outage(broker, name):
            raise TradingUnavailable("connection_failed")

        run = ReversingHarness(self, [BUY, SELL, SELL, HOLD], boundaries=minutes(4))
        after_close(run.broker, outage)
        run.run()
        self.assertEqual(run.broker.recoveries, 1)
        self.assertIn("Scheduled trading resumed", run.output)
        # The close is reconciled after recovery; the next fresh SELL decision opens once.
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1"), ("open", SELL)])
        self.assertEqual(run.seen[-2:], [(SELL, None), (HOLD, SELL)])

    def test_live_outage_during_the_reversal_never_resumes(self):
        broker = Broker(None)
        broker._live_execution = gate = live_gate(broker, max_orders=2)

        def outage(b, name):
            raise TradingUnavailable("dns_resolution_failed")

        after_close(broker, outage)
        run = ReversingHarness(self, [BUY, SELL, SELL], broker=broker)
        stopped = run.run("--REAL", expect=TradingUnavailable)
        self.assertEqual(stopped.reason, "dns_resolution_failed")
        self.assertEqual(broker.recoveries, 0)
        self.assertEqual(broker.orders, [("open", BUY), ("close", "live-1")])
        self.assertEqual(gate.open_count, 1)


class ShutdownTests(unittest.TestCase):
    def assert_stopped_flat(self, run, code):
        stopped = run.run(expect=SystemExit)
        self.assertEqual(stopped.code, code)
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
        self.assertIn("Shutdown complete", run.output)
        return stopped

    def test_shutdown_during_the_close_request_is_deferred_and_sends_no_entry(self):
        run = ReversingHarness(self, [BUY, SELL, SELL])
        run.broker.hook = lambda name: name == "close" and signal.raise_signal(signal.SIGTERM)
        self.assert_stopped_flat(run, 143)
        self.assertIn("deferred until the in-flight order request returns", run.output)
        self.assertIn("pending_orders=1", run.output)  # The acknowledged close was recorded.

    def test_shutdown_while_confirming_the_close_sends_no_entry(self):
        run = ReversingHarness(self, [BUY, SELL, SELL])
        after_close(run.broker, lambda b, name: signal.raise_signal(signal.SIGINT))
        self.assert_stopped_flat(run, 130)
        self.assertIn("reversal BUY->SELL stopped after its close was sent", run.output)

    def test_shutdown_between_the_confirmed_close_and_the_entry_sends_no_entry(self):
        for stage in ("getAllPositionsList", "prepare_trading_cycle"):
            with self.subTest(stage=stage):
                run = ReversingHarness(self, [BUY, SELL, SELL])
                state = {"closed": False, "fired": False}

                def hook(name, _stage=stage):
                    if name == "close":
                        state["closed"] = True
                    elif state["closed"] and name == _stage and not state["fired"]:
                        state["fired"] = True
                        signal.raise_signal(signal.SIGTERM)

                run.broker.hook = hook
                self.assert_stopped_flat(run, 143)
                self.assertIn("stage revalidating", run.output)
                self.assertIn("strategy_owned_positions=0 pending_orders=0", run.output)


class OwnershipAndStalenessTests(unittest.TestCase):
    def test_an_unrelated_position_appearing_during_the_reversal_blocks_the_entry(self):
        for direction in (BUY, SELL):
            with self.subTest(manual=direction):
                run = ReversingHarness(self, [BUY, SELL, SELL, BUY])
                after_close(run.broker, lambda b, name, d=direction: b.add("manual-1", d))
                run.run()
                self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
                self.assertEqual([p[1] for p in run.broker.positions], ["manual-1"])  # Untouched.
                self.assertIn("Reversal entry blocked reason=unowned_position_on_instrument", run.output)
                self.assertEqual(run.output.count("Entry blocked reason=unowned_position_on_instrument"), 2)

    def test_an_unowned_position_already_open_never_takes_part_in_a_reversal(self):
        def manual(run, index):
            if index == 1:
                run.broker.add("manual-1", SELL)

        run = ReversingHarness(self, [BUY, SELL, BUY], on_boundary=manual)
        run.run()
        # The owned BUY is closed by its own deal ID; the manual SELL is never closed or adopted.
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])
        self.assertEqual([p[1] for p in run.broker.positions], ["manual-1"])
        self.assertEqual(run.execution.ownership.deals(), {})

    def test_positions_on_other_instruments_are_ignored(self):
        run = ReversingHarness(self, [BUY, SELL, HOLD])
        run.broker.add("other-1", SELL, epic="GBPUSD")
        run.run()
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1"), ("open", SELL)])
        self.assertIn(("GBPUSD", "other-1", SELL, 100), run.broker.positions)

    def test_a_closed_deal_listed_again_stops_trading(self):
        run = ReversingHarness(self, [BUY, SELL, SELL])
        reads = {"n": 0}

        def relist(name):
            if name == "getAllPositionsList" and any(o[0] == "close" for o in run.broker.orders):
                reads["n"] += 1
                if reads["n"] == 1:
                    run.broker.add("deal-1", BUY)  # The broker lists the closed deal again.

        run.broker.hook = relist
        stopped = run.run(expect=ExecutionHalted)
        self.assertEqual(stopped.reason, "reversal_close_not_reflected")
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1")])

    def test_a_signal_that_expires_after_the_close_opens_nothing(self):
        run = ReversingHarness(self, [BUY, SELL, SELL, HOLD], boundaries=spaced(0, 60, 300, 360))
        after_close(run.broker, lambda b, name: run.clock.advance(150))
        run.run()
        self.assertIn("reason=stale_boundary", run.output)
        # Boundary 1 only closed; boundary 2's fresh SELL decision, from flat, opened.
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1"), ("open", SELL)])
        self.assertEqual(run.seen[2], (SELL, None))

    def test_a_signal_already_stale_before_the_close_sends_nothing(self):
        run = ReversingHarness(self, [BUY, SELL], signal_hook=lambda r: r.decisions == 2 and r.clock.advance(150))
        run.run()
        self.assertEqual(run.orders, [("open", BUY)])
        self.assertIn("reason=stale_boundary stage=order", run.output)


class PolicyTests(unittest.TestCase):
    def test_the_refuse_policy_is_the_default_and_unchanged(self):
        for mode in ("netting", "hedging"):
            with self.subTest(mode=mode):
                run = Harness(self, [BUY, SELL], broker=Broker(None, mode))
                stopped = run.run(expect=ExecutionHalted)
                self.assertEqual(stopped.reason, "reversal_requires_confirmed_close")
                self.assertEqual(run.orders, [("open", BUY)])

    def test_unknown_policies_are_rejected(self):
        self.assertEqual(engine.REVERSAL_POLICIES, (REFUSE_REVERSAL, STOP_AND_REVERSE))
        self.assertEqual(SinglePositionStrategy("x", "EURUSD", 100, [0], None, None).reversal,
                         REFUSE_REVERSAL)
        with self.assertRaises(ValueError):
            SinglePositionStrategy("x", "EURUSD", 100, [0], None, None, reversal="net")

    def test_each_strategy_declares_its_policy(self):
        import importlib

        expected = {"moving_average": STOP_AND_REVERSE, "sma": STOP_AND_REVERSE,
                    "hma": REFUSE_REVERSAL, "ema_hma": REFUSE_REVERSAL,
                    "multiple_hma": REFUSE_REVERSAL}
        for name, policy in expected.items():
            with self.subTest(strategy=name):
                module = importlib.import_module(f"trading_bot.strategies.{name}")
                captured = []
                with patch("sys.argv", [name, "--read-only"]), \
                        patch.object(engine, "run", side_effect=lambda s, *a, **k: captured.append(s)):
                    module.main()
                self.assertEqual(captured[0].reversal, policy)

    def test_read_only_never_reverses_or_orders(self):
        run = ReversingHarness(self, [BUY, SELL, BUY])
        run.run("--read-only")
        self.assertTrue(run.broker.forbidden)
        self.assertEqual((run.decisions, run.orders), (0, []))


class LiveGateDouble(Gate):
    """The gate state the engine reads, plus the real gate's opening-order rule."""

    def __init__(self, max_orders):
        super().__init__()
        self.open_count = 0
        self.args = type("Args", (), {"max_orders": max_orders})()


def live_gate(broker, *, max_orders, refuse_open=None):
    gate = LiveGateDouble(max_orders)
    deals = iter(f"live-{i}" for i in range(1, 100))

    def gate_open(epic, direction, size):
        if gate.window is not None and gate.window() is not True:
            return None, None
        if gate.owned or gate.open_count >= gate.args.max_orders:
            raise LiveSafetyStop("live_open_order_limit_reached")
        if refuse_open is not None and refuse_open(gate):
            raise LiveSafetyStop("live_cumulative_charge_limit_exceeded")
        gate.open_count += 1
        deal = next(deals)
        broker.orders.append(("open", direction))
        broker.add(deal, direction)
        gate.owned[deal] = {"direction": direction}  # Confirmed synchronously by the gate.
        return {"dealReference": "r"}, 200

    def gate_close(deal_id, **options):
        broker.close_options.append(options)
        broker._call("close")
        if deal_id not in gate.owned:
            raise LiveSafetyStop("live_cannot_close_unrelated_position")
        broker.orders.append(("close", deal_id))
        broker.positions = [p for p in broker.positions if p[1] != deal_id]
        del gate.owned[deal_id]  # Closure confirmed and verified by the gate.
        return {"dealReference": "r"}, 200

    broker.createPosition, broker.closePosition = gate_open, gate_close
    return gate


class LiveReversalTests(unittest.TestCase):
    def run_live(self, signals, boundaries=None, **gate):
        broker = Broker(None)
        broker._live_execution = live = live_gate(broker, **gate)
        run = ReversingHarness(self, signals, broker=broker, boundaries=boundaries)
        return run, live

    def test_a_reversal_uses_one_close_and_one_opening_order(self):
        run, gate = self.run_live([BUY, SELL, HOLD], max_orders=2)
        run.run("--REAL")
        self.assertEqual(run.orders, [("open", BUY), ("close", "live-1"), ("open", SELL)])
        self.assertEqual((gate.open_count, gate.owned), (2, {"live-2": {"direction": SELL}}))
        self.assertEqual(len(run.execution.pending), 0)  # The gate confirms synchronously.
        self.assertIn("the LIVE gate confirmed the new position", run.output)

    def test_the_default_opening_limit_closes_and_stops_flat(self):
        run, gate = self.run_live([BUY, SELL, SELL], max_orders=1)
        stopped = run.run("--REAL", expect=ExecutionHalted)
        self.assertEqual(stopped.reason, "reversal_entry_not_permitted")
        self.assertEqual(run.orders, [("open", BUY), ("close", "live-1")])
        self.assertEqual((gate.open_count, gate.owned, run.broker.positions), (1, {}, []))
        self.assertIn("--max-orders allows no further LIVE opening order", run.output)
        self.assertIn("strategy_owned_positions=0", run.output)

    def test_the_opening_limit_is_counted_across_reversals(self):
        run, gate = self.run_live([BUY, SELL, BUY, SELL], max_orders=3)
        stopped = run.run("--REAL", expect=ExecutionHalted)
        self.assertEqual(stopped.reason, "reversal_entry_not_permitted")
        self.assertEqual(run.orders, [("open", BUY), ("close", "live-1"), ("open", SELL),
                                      ("close", "live-2"), ("open", BUY), ("close", "live-3")])
        self.assertEqual(gate.open_count, 3)

    def test_a_gate_refusal_after_the_close_stops_flat_and_sends_nothing(self):
        run, gate = self.run_live([BUY, SELL, SELL], max_orders=5,
                                  refuse_open=lambda g: g.open_count >= 1)
        run.run("--REAL", expect=LiveSafetyStop)
        self.assertEqual(run.orders, [("open", BUY), ("close", "live-1")])
        self.assertEqual((gate.open_count, gate.owned), (1, {}))

    def test_a_live_cycle_that_expires_after_the_close_sends_no_entry(self):
        run, gate = self.run_live([BUY, SELL, HOLD], boundaries=spaced(0, 60, 300), max_orders=2)
        after_close(run.broker, lambda b, name: run.clock.advance(150))
        run.run("--REAL")
        self.assertEqual(run.orders, [("open", BUY), ("close", "live-1")])
        self.assertEqual(gate.open_count, 1)



# --- The real LIVE gate (PR #15 review) -------------------------------------------

def owned_closed(status="FULLY_CLOSED", deal="owned"):
    return [{"dealId": deal, "status": status}]


class LiveGateClosureTests(unittest.TestCase):
    """A LIVE reversal close must meet the DEMO closure rules before the opposite entry.

    The real sma strategy, engine, LIVE ``TradingApi`` and armed ``LiveExecution`` gate,
    with only the broker mocked: the HTTP transport (``_request``: every mutation) and
    the read endpoints. The close reference is ``close-ref``; the owned deal ``owned``.
    Each failure must stop after exactly one entry and one close, with no opposite
    entry, no second close, no retry, the journal still pending and owning the deal,
    and a restart refused until manual reconciliation.
    """

    def fixture(self):
        case = LiveGateCase("setUp")
        case.setUp()
        self.addCleanup(case.doCleanups)
        # How the client hands each order to the gate: whether a close is a reversal close.
        case.gate_calls = []
        execute = case.gate.execute

        def spy(operation, send, **options):
            case.gate_calls.append((operation, options.get("require_full_close", False)))
            return execute(operation, send, **options)

        case.gate.execute = spy
        return case

    @staticmethod
    def mutations(case):
        """Every request that reached the broker transport: (method, endpoint)."""
        return [(call.args[0], call.args[1].split("/api/v1", 1)[1]) for call in case.send.call_args_list]

    @staticmethod
    def entries(case):
        return [call.kwargs["json"]["direction"] for call in case.send.call_args_list
                if call.args[0] == "post"]

    @staticmethod
    def close_reads(case):
        return [call.args[0] for call in case.api.getPositionOrderConfirmation.call_args_list
                if call.args[0] != "open-ref"]

    @staticmethod
    def confirm_close(case, change):
        """Serve the close confirmation rewritten by ``change``; the entry's is unchanged."""
        original = case.fake_confirmation

        def confirm(reference):
            value = original(reference)
            return change(value) if reference == "close-ref" else value

        case.api.getPositionOrderConfirmation.side_effect = confirm

    def assert_stopped_after_the_close(self, case, code, *, still_listed=False, max_orders=5):
        with self.assertRaises(LiveSafetyStop) as stopped:
            run_live_sma(case, max_orders)
        self.assertIn(code, str(stopped.exception))
        # The broker saw one BUY entry and one close of the owned deal: no opposite entry.
        self.assertEqual(self.mutations(case), [("post", "/positions"), ("delete", "/positions/owned")])
        self.assertEqual(self.entries(case), ["BUY"])
        self.assertEqual(case.gate_calls, [("open", False), ("close", True)])
        self.assertEqual(self.close_reads(case), ["close-ref"])  # One read, never a re-send.
        self.assertEqual(bool(case.positions), still_listed)  # Whatever the broker list shows.
        # Gate and journal: stopped, intent pending, the deal still owned; no extra opening.
        gate = case.gate
        self.assertEqual((gate.failed, gate.armed, gate.pending), (True, False, True))
        self.assertEqual((gate.owned, gate.open_count), ({"owned": {"direction": "BUY"}}, 1))
        state = json.loads(gate.path.read_text())
        self.assertEqual((state["pending"], state["owned"], state["open_count"]),
                         (True, {"owned": {"direction": "BUY"}}, 1))
        # Later requests in this process are refused before the transport.
        for later in (lambda: case.api.createPosition("EURUSD", SELL, 100),
                      lambda: case.api.closePosition("owned", require_full_close=True),
                      lambda: case.api.closePosition("owned")):
            with self.assertRaises(LiveSafetyStop):
                later()
        self.assertEqual(case.send.call_count, 2)
        # A restart is refused until the journal is reconciled manually.
        gate.release()
        restarted = LiveExecution(case.api, case.args, "EURUSD", 100)
        self.addCleanup(restarted.release)
        with self.assertRaisesRegex(IntegrationError, "prior_live_run_requires_manual_reconciliation"):
            restarted.arm()
        self.assertEqual(case.send.call_count, 2)

    # Success and --max-orders.

    def test_a_fully_closed_confirmation_lets_the_reversal_open_the_other_side(self):
        case = self.fixture()
        stopped = run_live_sma(case, max_orders=2)
        # BUY, its reversal (close, SELL), then the next reversal closes and stops flat.
        self.assertEqual(stopped.reason, "reversal_entry_not_permitted")
        self.assertEqual(self.mutations(case), [("post", "/positions"), ("delete", "/positions/owned"),
                                                ("post", "/positions"), ("delete", "/positions/owned")])
        self.assertEqual(self.entries(case), ["BUY", "SELL"])
        # Every reversal close reached the gate with the full-closure requirement.
        self.assertEqual(case.gate_calls, [("open", False), ("close", True),
                                           ("open", False), ("close", True)])
        self.assertEqual(self.close_reads(case), ["close-ref", "close-ref"])
        self.assertEqual((case.positions, case.gate.owned, case.gate.open_count), ([], {}, 2))
        self.assertFalse(case.gate.failed)
        state = json.loads(case.gate.path.read_text())
        self.assertEqual((state["pending"], state["owned"], state["open_count"]), (False, {}, 2))

    def test_the_opening_limit_still_closes_fully_and_stops_flat(self):
        case = self.fixture()
        stopped = run_live_sma(case, max_orders=1)
        self.assertEqual(stopped.reason, "reversal_entry_not_permitted")
        self.assertEqual(self.mutations(case), [("post", "/positions"), ("delete", "/positions/owned")])
        self.assertEqual(case.gate_calls, [("open", False), ("close", True)])
        self.assertEqual((case.gate.owned, case.gate.open_count, case.gate.failed), ({}, 1, False))

    def test_a_failed_closure_consumes_no_opening_order_even_with_budget_left(self):
        case = self.fixture()
        self.confirm_close(case, lambda v: {**v, "affectedDeals": owned_closed("PARTIALLY_CLOSED")})
        self.assert_stopped_after_the_close(case, "live_close_not_fully_closed", max_orders=50)

    # affectedDeals that is not exactly the owned deal, FULLY_CLOSED.

    def test_a_partially_closed_confirmation_stops_before_the_opposite_entry(self):
        case = self.fixture()
        self.confirm_close(case, lambda v: {**v, "affectedDeals": owned_closed("PARTIALLY_CLOSED")})
        self.assert_stopped_after_the_close(case, "live_close_not_fully_closed")

    def test_a_confirmation_without_affected_deals_stops(self):
        case = self.fixture()
        self.confirm_close(case, lambda v: {k: x for k, x in v.items() if k != "affectedDeals"})
        # The owned position is already gone from the list: still no opposite entry.
        self.assert_stopped_after_the_close(case, "live_close_not_fully_closed", still_listed=False)

    def test_empty_or_malformed_affected_deals_stop(self):
        malformed = ([], None, {}, "owned", {"dealId": "owned", "status": "FULLY_CLOSED"},
                     [None], ["owned"], [[]], [{}], [{"dealId": "owned"}], [{"status": "FULLY_CLOSED"}],
                     [{"dealId": "owned", "status": None}], [{"dealId": "owned", "status": "fully_closed"}],
                     [{"dealId": None, "status": "FULLY_CLOSED"}], owned_closed("OPENED"),
                     owned_closed("DELETED"), owned_closed("AMENDED"))
        for value in malformed:
            with self.subTest(affectedDeals=value):
                case = self.fixture()
                self.confirm_close(case, lambda v, value=value: {**v, "affectedDeals": value})
                self.assert_stopped_after_the_close(case, "live_close_not_fully_closed")

    def test_a_confirmation_naming_another_deal_stops(self):
        case = self.fixture()
        self.confirm_close(case, lambda v: {**v, "affectedDeals": owned_closed(deal="unrelated")})
        self.assert_stopped_after_the_close(case, "live_close_not_fully_closed")

    def test_unexpected_multiple_affected_deals_stop(self):
        for extra in (owned_closed(deal="unrelated"), owned_closed(), owned_closed("OPENED", "new")):
            with self.subTest(extra=extra):
                case = self.fixture()
                self.confirm_close(case, lambda v, extra=extra: {**v, "affectedDeals": owned_closed() + extra})
                self.assert_stopped_after_the_close(case, "live_close_not_fully_closed")

    # Status and reference (checked before affectedDeals, as in DEMO).

    def test_a_rejected_close_confirmation_stops(self):
        case = self.fixture()
        self.confirm_close(case, lambda v: {**v, "dealStatus": "REJECTED"})
        self.assert_stopped_after_the_close(case, "live_order_not_confirmed_accepted")

    def test_a_confirmation_for_another_order_reference_stops(self):
        case = self.fixture()
        self.confirm_close(case, lambda v: {**v, "dealReference": "other-ref"})
        self.assert_stopped_after_the_close(case, "live_order_not_confirmed_accepted")

    # Confirmation and position list must agree.

    def test_a_fully_closed_confirmation_with_the_position_still_listed_stops(self):
        case = self.fixture()
        original = case.fake_mutation

        def close_without_effect(method, url, **kwargs):
            if method == "delete":  # Acknowledged, confirmed FULLY_CLOSED, still listed.
                listed = list(case.positions)
                reply = original(method, url, **kwargs)
                case.positions[:] = listed
                return reply
            return original(method, url, **kwargs)

        case.send.side_effect = close_without_effect
        self.assert_stopped_after_the_close(case, "live_closure_not_verified", still_listed=True)

    def test_an_inconsistent_confirmation_stops_even_when_the_position_is_gone(self):
        # The list alone (what LIVE checked before this review) would have opened SELL.
        for affected in (owned_closed("PARTIALLY_CLOSED"), owned_closed(deal="unrelated"), []):
            with self.subTest(affectedDeals=affected):
                case = self.fixture()
                self.confirm_close(case, lambda v, affected=affected: {**v, "affectedDeals": affected})
                self.assert_stopped_after_the_close(case, "live_close_not_fully_closed", still_listed=False)

    # Ordinary (non-reversal) closes are unchanged.

    def test_an_ordinary_live_close_keeps_its_existing_confirmation_rules(self):
        case = self.fixture()
        # The confirmation shape of the existing LIVE close tests: no affectedDeals.
        self.confirm_close(case, lambda v: {k: x for k, x in v.items() if k != "affectedDeals"})
        case.gate.arm()
        case.api.createPosition("EURUSD", BUY, 100)
        case.api.closePosition("owned")
        self.assertEqual(case.gate_calls, [("open", False), ("close", False)])
        self.assertEqual(self.mutations(case), [("post", "/positions"), ("delete", "/positions/owned")])
        self.assertEqual((case.positions, case.gate.owned, case.gate.failed), ([], {}, False))
        self.assertFalse(json.loads(case.gate.path.read_text())["pending"])

    def test_an_ordinary_close_still_requires_the_position_to_leave_the_list(self):
        case = self.fixture()
        original = case.fake_mutation

        def close_without_effect(method, url, **kwargs):
            if method == "post":
                return original(method, url, **kwargs)
            return Mock(status_code=200, json=Mock(return_value={"dealReference": "close-ref"}))

        case.send.side_effect = close_without_effect
        case.gate.arm()
        case.api.createPosition("EURUSD", BUY, 100)
        with self.assertRaisesRegex(LiveSafetyStop, "live_closure_not_verified"):
            case.api.closePosition("owned")
        self.assertEqual(case.gate_calls, [("open", False), ("close", False)])
        self.assertEqual(case.send.call_count, 2)


class ReversalCloseRequestTests(unittest.TestCase):
    """Which closes ask for a confirmed full closure: reversal closes only."""

    def test_only_reversal_closes_ask_for_a_full_closure_in_demo(self):
        run = ReversingHarness(self, [BUY, SELL, FLAT, HOLD])
        run.run()
        self.assertEqual(run.orders, [("open", BUY), ("close", "deal-1"), ("open", SELL),
                                      ("close", "deal-3")])
        self.assertEqual(run.broker.close_options, [{"require_full_close": True}, {}])

    def test_only_reversal_closes_ask_the_live_gate_for_a_full_closure(self):
        broker = Broker(None)
        broker._live_execution = live_gate(broker, max_orders=2)
        run = ReversingHarness(self, [BUY, SELL, FLAT, HOLD], broker=broker)
        run.run("--REAL")
        self.assertEqual(run.orders, [("open", BUY), ("close", "live-1"), ("open", SELL),
                                      ("close", "live-2")])
        self.assertEqual(broker.close_options, [{"require_full_close": True}, {}])

    def test_the_demo_client_sends_the_same_close_request_with_or_without_the_flag(self):
        sent = []
        for options in ({}, {"require_full_close": True}):
            api = TradingApi("key", "login", "password", environment="demo", auto_authenticate=False)
            api.cst, api.x_security_token = "demo-cst", "demo-token"
            api._request = Mock(side_effect=lambda method, url, **kwargs: (
                sent.append((method, url, kwargs.get("json"))),
                Mock(status_code=200, json=Mock(return_value={"dealReference": "r"})))[1])
            api.closePosition("deal-1", **options)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])
        self.assertEqual(sent[0][0], "delete")
        self.assertTrue(sent[0][1].endswith("/api/v1/positions/deal-1"))


if __name__ == "__main__":
    unittest.main()
