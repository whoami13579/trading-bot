"""Shared online execution for every scheduled single-position strategy.

A strategy supplies only what is specific to it: a market-data read bound to the
cycle boundary and a pure decision. This module owns the execution lifecycle and
reuses the existing mechanisms instead of re-implementing them:

* ``utils.scheduler.wait_until_targets``: UTC candle-boundary scheduling; missed
  boundaries are skipped, never replayed; session keepalive while waiting.
* ``utils.network_recovery.CycleGuard``: each boundary runs at most once and never
  once stale (``--max-signal-delay``); rechecked before the signal, immediately
  before every order and, in LIVE, by the gate immediately before the send.
* ``utils.network_recovery.PendingOrders``: a DEMO order acknowledged with HTTP 200
  is pending until the broker confirms it and the position list reflects it; no
  decision is made meanwhile, and an overdue or inconsistent order stops trading.
* ``utils.network_recovery.NetworkSupervisor``: DEMO pause/resume with a verified
  new client and broker reconciliation; uncertain orders, authentication failures
  and LIVE never resume automatically.
* ``utils.network_recovery.GracefulShutdown``: SIGINT/SIGTERM are deferred while
  the single order request is in flight. Stopping never closes positions.
* ``management.control.ProcessControl`` (DEMO, opt-in with ``--remote-control``): user
  pause, resume and stop, taken only at the safe points of ``_control_tick``.
* ``risk.live_execution.LiveExecution``: the LIVE gate (account, fees, limits,
  broker stop, lock, durable journal, synchronous confirmation), bound to the
  cycle deadline. Every LIVE order goes through it via the client.

Candle settle delay
-------------------
Capital.com can serve a just-completed candle without its final ticks, or with ask
prices shifted by one candle, for seconds after its boundary (issue #17). Each
input of ``strategy.candle_timeframes`` completing at a boundary needs
``--candle-settle-delay``, or ``--hourly-candle-settle-delay`` for HOUR or longer
candles; each decision waits once, until the longest of those after its boundary,
before any session, position or candle read. The wait polls pending confirmations
against their own deadline and keeps the session alive, as the scheduler wait does.
The boundary never moves: ``CycleGuard`` still measures the age from it, so a cycle
that becomes stale while waiting reads and sends nothing. Settings that would make
every affected decision stale are refused at startup. The default 0 keeps the
original timing; ``--read-only`` never waits.

Decision interface
------------------
Each cycle, ``strategy.signal(api, boundary)`` reads market data and returns any
strategy-specific value, or None when the signal is unavailable (for example a
missing completed candle): the cycle is then skipped. ``strategy.target(signal,
side)`` is pure: given that value and the verified side of the strategy-owned
position (``"BUY"``, ``"SELL"`` or None when flat) it returns one of:

* ``BUY`` / ``SELL``: hold a position on that side;
* ``FLAT``: hold no position (close an owned one);
* ``HOLD``: keep whatever is verified (no order).

Ownership
---------
Only positions this process opened, as confirmed by the broker, are owned, and
only owned positions are ever closed. Ownership is never inferred from the
instrument or the direction. DEMO ownership comes from the confirmation of each
order (``PendingOrders``) and is held in memory: after a restart nothing is owned,
so earlier positions are never adopted or closed. LIVE ownership is the gate's
journal-backed record. While any position the process does not own is open on
the instrument, no entry is sent: the account would no longer hold exactly the
strategy's position, and on a netting account the order could change it.

Single position and reversals
-----------------------------
At most one owned position. A change from one side directly to the other (a
reversal) is never sent as an opposite market order, whose effect would depend on
the account (netting: flat; hedging: a second, offsetting position; LIVE: refused).
Each strategy declares its reversal policy explicitly:

* ``REFUSE_REVERSAL`` (the default): a requested reversal stops trading with the
  owned position left open (``reversal_requires_confirmed_close``).
* ``STOP_AND_REVERSE`` (issue #10): close the owned position by its deal ID,
  confirm the closure with the broker and the position list, revalidate, then open
  the other side. Identical requests on netting and hedging accounts:

  1. the owned position is the broker-listed deal this process opened;
  2. ``closePosition(dealId, require_full_close=True)``; the confirmation must be
     ``ACCEPTED`` for that order's reference and report exactly that deal
     ``FULLY_CLOSED`` (anything else, such as a partial closure, stops trading).
     DEMO checks it in ``PendingOrders``, LIVE in the gate, before the position list;
  3. the confirmation and the position list are awaited only while this boundary's
     signal is valid (``--max-signal-delay``). Otherwise this signal opens nothing:
     the pending close is reconciled at later boundaries as any close, and the
     next fresh decision starts from the verified (flat) position;
  4. the positions are read again: the closed deal must be gone, and while any
     position this process does not own is open on the instrument no entry is sent;
  5. session and account identity, shutdown, signal freshness and, in LIVE, the
     ``--max-orders`` opening budget are checked again; the LIVE gate then applies
     every other limit (account, charges, exposure, margin, loss, broker stop);
  6. one opening order; its confirmation records ownership as for any entry.

  A reversal therefore uses one close and one opening order. Closing stays
  allowed when the opening budget is spent: the strategy then stops flat
  (``reversal_entry_not_permitted``).
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import logging
import sys

from trading_bot.api.network_errors import TradingUnavailable
from trading_bot.backtesting.timeframes import MINUTES, floor_time
from trading_bot.config import strategy_defaults
from trading_bot.config.trading_config import ConfigurationError, color_allowed, network_policies
from trading_bot.management.control import PAUSE, STOP
from trading_bot.management.monitor import control_unavailable_text, monitor_for
from trading_bot.utils.colors import paint_signal
from trading_bot.utils.network_recovery import (
    CycleGuard,
    GracefulShutdown,
    NetworkSupervisor,
    PendingOrders,
    ShutdownRequested,
    configure_runtime_logging,
    warn_unconfirmed,
)
from trading_bot.utils.scheduler import schedule_interval_seconds, wait_seconds

_LOGGER = logging.getLogger(__name__)

BUY, SELL, FLAT, HOLD = "BUY", "SELL", "FLAT", "HOLD"
SIDES = (BUY, SELL)
TARGETS = (BUY, SELL, FLAT, HOLD)

CONTROL_POLL_INTERVAL = 1.0  # Seconds between checks for a control request while waiting.
CONTROL_START_TIMEOUT = 5.0  # Seconds --remote-control may take to become available.

# Reversal policies (see the module documentation).
REFUSE_REVERSAL, STOP_AND_REVERSE = "refuse", "stop_and_reverse"
REVERSAL_POLICIES = (REFUSE_REVERSAL, STOP_AND_REVERSE)


class ExecutionHalted(SystemExit):
    """Fail-closed stop. A SystemExit, so no broad ``except Exception`` continues."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(
            f"{reason}: trading stopped; no further order is sent and none is retried. "
            "Open positions are not closed: reconcile them on Capital.com before restarting."
        )


@dataclass(frozen=True)
class SinglePositionStrategy:
    """What one strategy contributes to the shared execution lifecycle."""

    key: str
    symbol: str
    size: float
    schedule: list  # Minute boundaries for wait_until_targets.
    signal: Callable  # (api, boundary) -> strategy value, or None when unavailable.
    target: Callable  # (value, verified side or None) -> BUY, SELL, FLAT or HOLD.
    probes: tuple = ()  # (timeframe, count) history reads of --read-only cycles.
    days: int = 7  # 5: wait while the FX market is closed.
    reversal: str = REFUSE_REVERSAL  # What a BUY<->SELL target does; see REVERSAL_POLICIES.
    label: str = ""  # Concise strategy parameters and candle timeframe(s).
    format_signal: Callable = str
    # Candle timeframes the signal decides on (logical, such as HOUR_2), for the settle delay.
    candle_timeframes: tuple = ()

    def __post_init__(self):
        if not self.schedule:
            raise ValueError("schedule_required")
        if self.reversal not in REVERSAL_POLICIES:
            raise ValueError("invalid_reversal_policy")
        if any(not (isinstance(timeframe, str) and type(count) is int and count > 0)
               for timeframe, count in self.probes):
            raise ValueError("invalid_read_only_probe")
        if any(timeframe not in MINUTES for timeframe in self.candle_timeframes):
            raise ValueError("invalid_candle_timeframe")


@dataclass(frozen=True)
class Verified:
    """Broker positions as seen by this cycle."""

    side: str | None  # Direction of the owned position; None when none is owned.
    deal_id: str | None
    unowned: int  # Positions on the instrument this process does not own.
    listed: frozenset = frozenset()  # Deal IDs in the broker's list (LIVE: gate-owned only).


class Ownership:
    """Deal IDs this process verifiably opened: the only positions it may close."""

    def __init__(self):
        self.gate = None  # LIVE: the armed execution gate, whose record is used.
        self._deals = {}  # DEMO: deal ID -> direction, from broker confirmations.

    def deals(self) -> dict:
        if self.gate is None:
            return dict(self._deals)
        owned = getattr(self.gate, "owned", None)
        if not isinstance(owned, dict):
            raise ExecutionHalted("live_ownership_record_unavailable")
        return {deal: entry["direction"] for deal, entry in owned.items()}

    def reconciled(self, entry):
        """``PendingOrders`` callback: a DEMO order confirmed and reflected in positions."""
        if entry["operation"] == "open":
            self._deals[entry["opened_deal_id"]] = entry["direction"]
            _LOGGER.debug("Position ownership recorded: opened by this process and confirmed "
                          "by the broker")
        else:
            self._deals.pop(entry["deal_id"], None)

    def release(self, deal_id):
        self._deals.pop(deal_id, None)


class SinglePositionExecution:
    def __init__(self, strategy: SinglePositionStrategy, args, *, connect: Callable, wait: Callable):
        self.strategy = strategy
        self.args = args
        self.connect = connect  # (**create_trading_api keywords) -> authenticated client.
        self.wait = wait  # wait_until_targets-compatible scheduler.
        self.live = args.real is True
        self.read_only = getattr(args, "read_only", False) is True
        self.verbose = getattr(args, "verbose", False) is True
        self.color = color_allowed(args)
        self.retry_policy, recovery_policy = network_policies(args)
        self.shutdown = GracefulShutdown()
        self.ownership = Ownership()
        interval = schedule_interval_seconds(strategy.schedule)
        # Status and event publishing (docs/management.md), on by default. Isolated: it never
        # changes a decision, an order, a confirmation, recovery or shutdown.
        self.monitor = monitor_for(strategy, args, live=self.live, schedule_interval=interval)
        # User pause/resume/stop (docs/management.md#process-control); None unless a DEMO
        # run opted in, and every path below is then unchanged.
        self.control = None if self.live or self.read_only else self.monitor.control
        # Held here, not by a client, so unconfirmed DEMO orders survive client replacement.
        self.pending = PendingOrders(
            strategy.symbol, enabled=not self.live,
            timeout=strategy_defaults.ORDER_CONFIRMATION_TIMEOUT,
            poll_interval=strategy_defaults.ORDER_CONFIRMATION_POLL_INTERVAL,
            on_reconciled=self.ownership.reconciled,
            on_confirmed=self._confirmed,
        )
        self.supervisor = NetworkSupervisor(
            recovery_policy, environment="live" if self.live else "demo",
            symbol=strategy.symbol, shutdown=self.shutdown, pending=self.pending,
            observer=self.monitor.recovery,
            tick=None if self.control is None else lambda: self._control_tick(recovering=True),
        )
        self.guard = CycleGuard(interval, args.max_signal_delay)
        self.settle_delay = getattr(args, "candle_settle_delay", 0.0) or 0.0
        hourly = getattr(args, "hourly_candle_settle_delay", None)
        self.hourly_settle_delay = self.settle_delay if hourly is None else hourly
        self._check_settle_delays()
        self._sleep = None  # Settle-wait sleep; tests inject a clock. None uses time.sleep.
        self.api = None  # The client in use, including after a recovery.
        self.desired = None  # Side requested by the latest decision; None for flat.
        self.verified = None  # Latest Verified broker state.
        self.reversal = None  # In-progress reversal: {"from", "to", "stage"}; None otherwise.
        self.halted = None
        self._unowned_reported = 0
        self._stop_reason = None  # Fixed code of how the run ended, for the monitor.
        self.monitor.bind(self.status)

    # --- lifecycle ---------------------------------------------------------

    def run(self):
        with configure_runtime_logging(verbose=self.verbose, color=self.color):
            self._run()

    def _run(self):
        """``_execute`` with management lifecycle reporting around it."""
        self.monitor.starting(read_only=self.read_only)
        reason, uncertain = "cycles_complete", False
        try:
            self._execute()
        except BaseException as error:
            reason = self.halted or getattr(error, "reason", None) or self._stop_reason \
                or "stopped"
            uncertain = (getattr(error, "outcome_uncertain", False) is True
                         or self.halted == "order_outcome_uncertain")
            raise
        finally:
            self.monitor.stopped(reason, outcome_uncertain=uncertain)

    def _execute(self):
        try:
            with self.shutdown:
                self._start_control()
                # A transient DEMO startup outage waits before any trade.
                if self.read_only:
                    self.api = self.supervisor.start(lambda: self.connect(order_execution=False))
                    self.api.forbid_mutations()  # Refused by the client before any transport.
                else:
                    self.api = self.supervisor.start(self.connect)
                self.api.configure_read_retries(self.retry_policy)
                if self.live:
                    gate = getattr(self.api, "_live_execution", None)
                    if gate is not None:
                        # The gate reads account and market state before sending; it rechecks
                        # this cycle's deadline immediately before the order itself.
                        gate.bind_cycle(lambda: self.guard.fresh("live_send"))
                        self.ownership.gate = gate
                self.monitor.running()
                self._loop()
            self._report("Scheduled cycles complete")
        except ShutdownRequested as stop:
            self._stop_reason = "shutdown_requested"
            self._report_shutdown()
            raise SystemExit(stop.exit_code) from None
        except KeyboardInterrupt:
            self._stop_reason = "interrupted"
            self._report_shutdown()
            raise SystemExit(130) from None
        except ConfigurationError:
            self._stop_reason = "configuration_error"
            raise  # Fixed configuration code with no credential values.
        except Exception as error:
            self._stop_reason = "unexpected_failure"
            if self.live:
                from trading_bot.risk.live_risk import IntegrationError

                if isinstance(error, IntegrationError):
                    self._stop_reason = "live_safety_stop"
                    raise  # Fixed LIVE preflight or risk code.
            raise SystemExit("Trading stopped after an unexpected startup or recovery failure.") from None
        finally:
            # Every exit, including normal --cycles completion and any stop: acknowledged
            # orders still awaiting confirmation must be reconciled before a restart.
            warn_unconfirmed(self.pending)

    def _confirmed(self, entry):
        """``PendingOrders`` callback once ownership is recorded and the entry is no
        longer pending: report the confirmation (monitoring only)."""
        self.monitor.confirmed(entry["operation"], entry.get("direction"),
                               confirmed_by="broker_confirmation")

    def _pending_poll(self):
        if self.control is not None:
            return {"poll": self._controlled_poll()}
        return {"poll": lambda: self.pending.poll(self.api)} if self.pending.pollable() else {}

    # --- user pause, resume and stop -----------------------------------------

    def _start_control(self):
        """With --remote-control: start only once requests can be received."""
        if self.control is None:
            return
        failure = self.control.wait_ready(CONTROL_START_TIMEOUT)
        if failure is not None:
            self._stop_reason = "remote_control_unavailable"
            raise SystemExit(control_unavailable_text(failure))
        self.monitor.control_changed()  # The restored state, known only now.
        if self._paused():
            _LOGGER.warning("Trading starts PAUSED: the user paused this instance in an earlier "
                            "run, and a restart never resumes trading. No signal or order until "
                            "a resume request")

    def _paused(self) -> bool:
        return self.control is not None and self.control.paused

    def _controlled_poll(self):
        """A wait's ``poll``: control requests every second, and the pending order
        confirmations at their own interval as without remote control."""
        due = None  # Monotonic time of the next confirmation check.

        def poll():
            nonlocal due
            self._control_tick()
            if not self.pending.pollable():
                due = None
                return CONTROL_POLL_INTERVAL
            if due is None or self.pending.monotonic() >= due:
                pause = self.pending.poll(self.api)
                if pause is None:
                    due = None
                    return CONTROL_POLL_INTERVAL
                due = self.pending.monotonic() + pause
            return min(CONTROL_POLL_INTERVAL, max(0.0, due - self.pending.monotonic()))

        return poll

    def _control_tick(self, *, recovering=False):
        """Perform a requested stop, pause or resume, on the trading thread.

        Called only where nothing is in flight: in the waits, and before each freshness
        check that precedes a signal or an order. An order request, its acknowledgement
        and a running confirmation check are therefore never interrupted.
        """
        request = self.control.take() if self.control is not None else None
        if request is None:
            return
        if request.action == STOP:
            _LOGGER.warning("Stop requested by the user: graceful shutdown")
            self.shutdown.stop()  # Raises ShutdownRequested, as SIGTERM does.
        elif request.action == PAUSE:
            # No order for the current boundary from here on; owned positions, pending
            # confirmations, the session and recovery stay under the usual checks.
            self.guard.expire()
            self.control.complete(request)
            _LOGGER.warning("Trading PAUSED by the user: no new signals or orders, including "
                            "strategy exits, until resumed. Open positions are not closed (%s)",
                            self._exposure_note(self.status()))
            self.monitor.control_changed()
        else:
            self._resume(request, recovering)

    def _resume(self, request, recovering):
        """Resume only a healthy run, from broker-verified state and a future boundary."""
        refusal = ("network_recovery_in_progress" if recovering else
                   "safety_halt" if self.halted or self.status()["outcome_uncertain"] else None)
        try:
            if refusal is None and not self.pending.settle(self.api):
                refusal = "orders_pending_confirmation"
            if refusal is None:
                self.api.prepare_trading_cycle()  # Session and account identity.
                verified = self.verified = self._verify(self.api)
                self.monitor.verified(verified.side, verified.unowned)
        except BaseException:
            # Still paused. The failure takes its usual path: recovery, halt or shutdown.
            self.control.reject(request, "revalidation_failed")
            raise
        if refusal is not None:
            self.control.reject(request, refusal)
            return
        self.guard.expire()  # Missed boundaries, and one just reached, are never replayed.
        if self.control.complete(request):
            _LOGGER.warning("Trading RESUMED by the user: broker positions were verified again; "
                            "the next future boundary is used")
        self.monitor.control_changed()

    def _paused_cycle(self):
        """A boundary while paused: the session and confirmation checks of a normal cycle
        (reads only), without a signal, a decision or an order."""
        _LOGGER.debug("Scheduled boundary passed while paused by the user; no signal or order")
        self.api.prepare_trading_cycle()
        self.pending.settle(self.api)

    def _order_allowed(self) -> bool:
        """The last check before an order: no user pause or stop, and a current boundary."""
        self._control_tick()
        return self.guard.fresh("order")

    def _loop(self):
        completed = 0
        while self.args.cycles is None or completed < self.args.cycles:
            try:
                self.monitor.waiting(self.strategy.schedule)
                # Pending confirmations are polled (reads only) while waiting, so their
                # deadline does not depend on the candle schedule.
                boundary = self.wait(self.strategy.schedule, verbose=self.verbose,
                                     keepalive=self.api.prepare_trading_cycle,
                                     **self._pending_poll())
                completed += 1
                self.monitor.boundary(boundary)
                if self.strategy.days == 5 and not self.api.is_market_open():
                    # Confirmation checks and their deadline stay active over the weekend.
                    # The boundary that found the market closed is stale by reopening.
                    self.monitor.market("closed")
                    self.api.wait_until_open(**self._pending_poll())
                    self.monitor.market("open")
                # Each boundary runs at most once, and never after it has become stale.
                if not self.guard.start(boundary):
                    self.monitor.skipped("stale_boundary", boundary)
                    continue
                self._control_tick()
                if self._paused() or self.guard.current is None:
                    self._paused_cycle()
                    continue
                if self.verbose:
                    _LOGGER.debug("Current execution time: %s", datetime.now().strftime("%H:%M:%S"))
                    _LOGGER.debug("Strategy: %s | Symbol: %s | Size: %s | Trading days: %d",
                                  self.strategy.label or self.strategy.key, self.strategy.symbol,
                                  self.strategy.size, self.strategy.days)
                if not self.read_only and not self._settle():
                    self.monitor.skipped("paused_by_user" if self._paused() else
                                         "stale_after_settle_delay", boundary)
                    continue
                renewed = self.api.prepare_trading_cycle()
                if self.read_only:
                    self._probe(completed, renewed)
                    continue
                self._cycle()
            except TradingUnavailable as unavailable:
                # A verified replacement client, or a re-raise to stop: uncertain orders,
                # authentication/identity failures and LIVE never resume.
                self.api = self.supervisor.recover(unavailable, self.api)
                if self._paused():
                    _LOGGER.warning("Connectivity recovered; trading stays PAUSED by the user")
            except Exception:
                if self.read_only:
                    self._stop_reason = "read_only_cycle_failed"
                    raise SystemExit("DEMO read-only cycle failed; no order was submitted.") from None
                _LOGGER.error("Scheduled cycle failed during wait or evaluation; cycle skipped")
                self.monitor.cycle_failed()

    # --- candle settle delay -------------------------------------------------

    def _input_delay(self, timeframe) -> float:
        """The delay one completing input needs: hourly for HOUR or longer candles."""
        return self.hourly_settle_delay if MINUTES[timeframe] >= MINUTES["HOUR"] \
            else self.settle_delay

    def _check_settle_delays(self):
        """Refuse, before authentication, a delay that leaves every affected decision stale."""
        deadline = min(self.guard.max_delay, self.guard.interval)
        timeframes = self.strategy.candle_timeframes
        # Only the delays this strategy's inputs can need: an hourly-only strategy never
        # uses the ordinary delay, a sub-hour one never the hourly delay.
        applied = [self._input_delay(timeframe) for timeframe in timeframes] \
            if timeframes else [self.settle_delay]
        if max(applied) >= deadline:
            raise SystemExit(
                f"candle_settle_delay_exceeds_signal_deadline: a settle delay of {max(applied):g} s "
                f"leaves every affected decision stale; it must be less than {deadline:g} s, the "
                "smaller of --max-signal-delay and the schedule interval. Nothing was started."
            )

    def settle_delay_for(self, boundary) -> float:
        """Seconds after ``boundary`` at which its decision reads candles.

        Each input completing at ``boundary`` needs the hourly delay when its candle is
        HOUR or longer and the ordinary delay otherwise; the decision reads every input
        once, after the longest of those. An hourly delay smaller than the ordinary one,
        or 0, therefore applies in full where only HOUR or longer candles complete. No
        delay where no candle of the strategy completes. Without declared timeframes
        the ordinary delay applies to every boundary.
        """
        timeframes = self.strategy.candle_timeframes
        if not timeframes:
            return self.settle_delay
        return max((self._input_delay(timeframe) for timeframe in timeframes
                    if floor_time(boundary, timeframe) == boundary), default=0.0)

    def _settle(self) -> bool:
        """Wait once, until the settle delay after the boundary; False once it is stale.

        The wait keeps the scheduler wait's read-only duties: pending order
        confirmations are polled against their own monotonic deadline (one that
        expires stops trading here, not after the wait), and the session keepalive
        runs every five minutes. Failures propagate to the loop's recovery handling.
        """
        delay = self.settle_delay_for(self.guard.current)
        remaining = delay - self.guard.age() if delay > 0 else 0.0
        if remaining <= 0:
            return True  # Already that late (or no delay): the cycle runs as before.
        _LOGGER.debug("Candle settle delay: reading candles at boundary +%.0f s "
                      "(waiting %.1f s)", delay, remaining)
        self.shutdown.check()
        # SIGINT/SIGTERM interrupt it (GracefulShutdown).
        wait_seconds(remaining, keepalive=self.api.prepare_trading_cycle, sleep=self._sleep,
                     **self._pending_poll())
        self.shutdown.check()
        return self.guard.fresh("candle_settle")

    def _probe(self, cycle, renewed):
        """--read-only: session and history reads only; no signal, position read or order."""
        for timeframe, count in self.strategy.probes:
            history, code = self.api.getHistoricalPrices(self.strategy.symbol, timeframe, count)
            print(f"DEMO read-only cycle {cycle}: {timeframe} history HTTP {code}; "
                  f"{len(history['prices'])} prices; session {'renewed' if renewed else 'validated'}")

    def _cycle(self):
        api = self.api
        self.reversal = None
        # Positions are only trustworthy once every acknowledged order is reflected.
        if not self.pending.resolve(api):
            self.monitor.skipped("order_confirmation_pending", self.guard.current)
            return
        self._control_tick()
        if not self.guard.fresh("signal"):
            self.monitor.skipped("paused_by_user" if self._paused() else "stale_signal",
                                 self.guard.current)
            return
        value = self.strategy.signal(api, self.guard.current)
        if value is None:
            # Signal unavailable for this boundary: no decision, no order.
            self.monitor.skipped("signal_unavailable", self.guard.current)
            return
        display = self.strategy.format_signal(value)
        shown = paint_signal(display, sys.stdout, allowed=self.color)
        print(f"\n{self.strategy.label or self.strategy.key}\nSignal: {shown}", flush=True)
        self.monitor.signal(display, self.guard.current)
        verified = self.verified = self._verify(api)
        self.monitor.verified(verified.side, verified.unowned)
        self._transition(api, verified, self.strategy.target(value, verified.side))

    # --- broker state ------------------------------------------------------

    def _verify(self, api) -> Verified:
        """The owned position from the broker's list; never from requested orders."""
        symbol = self.strategy.symbol
        listed = api.getAllPositionsList()  # LIVE: the client lists gate-owned positions only.
        owned = self.ownership.deals()
        listed_ids = {position.dealId for position in listed}
        for deal_id in [deal for deal in owned if deal not in listed_ids]:
            if self.live:
                # The journal still records it, so the gate refuses every later entry.
                self._halt("live_owned_position_closed_outside_strategy",
                           "an owned LIVE position is no longer listed (broker stop, manual close "
                           "or margin closure); the LIVE journal must be reconciled")
            self.ownership.release(deal_id)
            _LOGGER.warning(
                "Owned position no longer listed reason=closed_outside_strategy: closed by a broker "
                "stop, manually or by the broker; ownership released, strategy is flat"
            )
        mine = [position for position in listed if position.dealId in owned]
        if len(mine) > 1 or any(position.epic != symbol for position in mine):
            self._halt("owned_positions_inconsistent",
                       "more than one owned position, or one on another instrument")
        unowned = sum(position.epic == symbol and position.dealId not in owned for position in listed)
        if unowned != self._unowned_reported:
            self._unowned_reported = unowned
            if unowned:
                _LOGGER.warning(
                    "Positions not owned by this process positions=%d on the strategy instrument: "
                    "never adopted or closed (manual, another strategy or an earlier run); no entry "
                    "while they are open", unowned,
                )
        listed_ids = frozenset(listed_ids)
        if not mine:
            return Verified(None, None, unowned, listed_ids)
        deal_id = mine[0].dealId
        return Verified(owned[deal_id], deal_id, unowned, listed_ids)

    # --- transitions -------------------------------------------------------

    def _transition(self, api, verified, target):
        if target not in TARGETS:
            self._halt("invalid_strategy_target", "the strategy returned an unknown target")
        desired = verified.side if target == HOLD else None if target == FLAT else target
        self.desired = desired
        _LOGGER.debug("Current strategy-owned position: %s | Target: %s",
                      verified.side or FLAT, desired or FLAT)
        if desired == verified.side:
            _LOGGER.debug("Action: NO TRADE (%s)", "signal calls for HOLD" if target == HOLD else
                          "verified position matches the target")
            return  # Already there: no order.
        if desired is None:
            _LOGGER.debug("Action: CLOSE (target is flat)")
            self._close(api, verified.deal_id)
        elif verified.side is None:
            if verified.unowned:
                _LOGGER.warning(
                    "Entry blocked reason=unowned_position_on_instrument positions=%d side=%s: "
                    "no order; reconcile positions on Capital.com", verified.unowned, desired,
                )
                return
            _LOGGER.debug("Action: OPEN %s (verified strategy-owned position is flat)", desired)
            self._open(api, desired)
        elif self.strategy.reversal == STOP_AND_REVERSE:
            self._reverse(api, verified, desired)
        else:
            # Never an opposite order over an open position: depending on the account it
            # closes, hedges or is refused.
            self._halt("reversal_requires_confirmed_close",
                       f"the strategy requested {verified.side} to {desired}; this strategy's "
                       "reversal policy is to refuse; the owned position stays open")

    # --- stop and reverse ----------------------------------------------------

    def _reverse(self, api, verified, side):
        """Close the owned position, confirm the closure, revalidate, then open ``side``.

        Never an opposite order over the open position, never a retry. Any uncertain
        outcome stops trading through the existing policies (``_mutate``,
        ``PendingOrders``, the LIVE gate). Every early return leaves no order beyond
        the close, and the next fresh decision starts from broker-verified positions.
        """
        held, deal_id = verified.side, verified.deal_id
        self.reversal = {"from": held, "to": side, "stage": "closing"}
        _LOGGER.debug("Action: REVERSE %s to %s (close and confirm the owned position before entry)",
                      held, side)
        if not self._close(api, deal_id, require_full_close=True):
            self.reversal = None
            return  # Nothing was sent: the boundary expired before the close.
        if not self._await_closure(api):
            _LOGGER.warning(
                "Reversal entry abandoned reason=close_confirmation_pending from=%s to=%s: the "
                "closure was not confirmed while this boundary's signal was valid; no opposite "
                "order on this signal. The close is reconciled at later boundaries; the next "
                "fresh decision starts from the verified position", held, side)
            self.reversal = None
            return
        self.reversal["stage"] = "revalidating"
        if self._entry_after_close(api, deal_id, held, side):
            self.reversal["stage"] = "entering"
            if self._open(api, side):
                _LOGGER.debug(
                    "Reversal entry submitted from=%s to=%s: the owned position was closed and "
                    "confirmed first; %s", held, side,
                    "the LIVE gate confirmed the new position" if self.live else
                    "ownership is recorded once the broker confirms the new position")
        self.reversal = None

    def _await_closure(self, api) -> bool:
        """Wait for the close to be confirmed and reflected while the boundary is current.

        Read-only checks only. True once nothing is pending (LIVE: the gate confirmed the
        close synchronously); False once the boundary's signal is no longer valid.
        Rejected, partial, inconsistent or overdue confirmations raise and stop trading.
        """
        while not self.pending.settle(api):
            self._control_tick()
            if not self.guard.fresh("reversal_confirmation"):
                return False
            self.shutdown.check()
            self.pending.sleep(strategy_defaults.REVERSAL_CONFIRMATION_POLL_INTERVAL)
        return True

    def _entry_after_close(self, api, deal_id, held, side) -> bool:
        """Every condition for the opposite entry, rechecked after the confirmed close."""
        verified = self.verified = self._verify(api)
        self.monitor.verified(verified.side, verified.unowned)
        if verified.side is not None or deal_id in verified.listed:
            self._halt("reversal_close_not_reflected",
                       "the close was confirmed but the position list still shows the deal or "
                       "an owned position; no opposite order")
        if verified.unowned:
            _LOGGER.warning(
                "Reversal entry blocked reason=unowned_position_on_instrument positions=%d "
                "from=%s to=%s: the owned position was closed and confirmed; no opposite order "
                "while a position this process does not own is open on the instrument; "
                "reconcile positions on Capital.com", verified.unowned, held, side)
            return False
        self.shutdown.check()
        api.prepare_trading_cycle()  # Session and account identity, before the entry.
        self.shutdown.check()
        if not self._live_opening_allowed():
            self._halt("reversal_entry_not_permitted",
                       f"the owned {held} position was closed and confirmed; --max-orders allows "
                       f"no further LIVE opening order, so no {side} order is sent; the strategy "
                       "is flat")
        return True

    def _live_opening_allowed(self) -> bool:
        """LIVE: whether ``--max-orders`` leaves an opening order. The gate still decides."""
        gate = self.ownership.gate
        count = getattr(gate, "open_count", None)
        limit = getattr(getattr(gate, "args", None), "max_orders", None)
        if not self.live or type(count) is not int or type(limit) is not int:
            return True  # DEMO has no opening budget; otherwise the gate enforces it.
        return count < limit

    def _mutate(self, request):
        """Send one order request; any outcome other than a clean return is uncertain."""
        try:
            with self.shutdown.order_request():
                return request()
        except (TradingUnavailable, KeyboardInterrupt):
            raise  # Already classified: the client flags uncertain mutations itself.
        except Exception:
            self._halt("order_outcome_uncertain", "the order request failed unexpectedly")

    def _open(self, api, side) -> bool:
        """Send one entry; True once acknowledged, False when nothing was sent."""
        if not self.pending.resolve(api) or not self._order_allowed():
            return False
        symbol, size = self.strategy.symbol, self.strategy.size

        def request():
            # Inside the order's critical section: a pending shutdown was checked, and
            # the request is sent next. Its outcome is not known yet.
            self.monitor.requested("open", side, reversal=self.reversal is not None)
            result, code = api.createPosition(symbol, side, size)
            if code == 200:  # Recorded before a deferred shutdown can take effect.
                self.pending.record_open(result, direction=side, size=size)
                self._submitted("open", side)
            return result, code

        _, code = self._mutate(request)
        if code is None:
            # LIVE gate: the cycle expired during its checks; nothing was sent.
            self.monitor.not_sent("open", side, reason="cycle_expired")
            return False
        if code != 200:
            self._halt("order_response_unexpected", f"entry answered HTTP {code}")
        return True

    def _close(self, api, deal_id, *, require_full_close=False) -> bool:
        """Close one owned deal; True once acknowledged, False when nothing was sent."""
        # The close needs every earlier order confirmed and a still-current boundary.
        if not self.pending.resolve(api, attempts=3) or not self._order_allowed():
            return False

        # A reversal close asks the LIVE gate for the same full-closure confirmation that
        # PendingOrders requires in DEMO; an ordinary close is sent exactly as before.
        strict = {"require_full_close": True} if require_full_close else {}

        def request():
            self.monitor.requested("close", reversal=self.reversal is not None)
            result, code = api.closePosition(deal_id, **strict)
            if code == 200:  # Recorded before a deferred shutdown can take effect.
                self.pending.record_close(result, deal_id=deal_id,
                                          require_full_close=require_full_close)
                if self.reversal is not None:
                    self.reversal["stage"] = "confirming_close"
                self._submitted("close")
            return result, code

        _, code = self._mutate(request)
        if code is None:
            # LIVE gate: the cycle expired during its checks; nothing was sent.
            self.monitor.not_sent("close", reason="cycle_expired")
            return False
        if code != 200:
            self._halt("order_response_unexpected", f"close answered HTTP {code}")
        return True

    def _submitted(self, operation, direction=None):
        """Report an acknowledged order. DEMO awaits ``PendingOrders`` confirmation; the
        LIVE gate returns HTTP 200 only after it confirmed and verified the order."""
        reversal = self.reversal is not None
        if self.live:
            self.monitor.submitted(operation, direction, reversal=reversal, awaiting="none")
            self.monitor.confirmed(operation, direction, confirmed_by="live_gate")
        else:
            self.monitor.submitted(operation, direction, reversal=reversal,
                                   awaiting="broker_confirmation")

    # --- stops and reports -------------------------------------------------

    def status(self) -> dict:
        """In-memory execution state; no broker request."""
        entries = list(self.pending.entries)
        try:
            owned = tuple(self.ownership.deals())
        except ExecutionHalted:
            owned = ()
        uncertain = getattr(self.api, "_mutation_outcome_uncertain", False) is True
        pending_entries = sum(entry["operation"] == "open" for entry in entries)
        pending_exits = sum(entry["operation"] == "close" for entry in entries)
        phase = ("halted" if self.halted or uncertain else "entry_pending" if pending_entries
                 else "exit_pending" if pending_exits else "open" if owned else "flat")
        reversal = self.reversal
        return {"phase": phase, "desired": self.desired,
                "verified": self.verified.side if self.verified else None,
                "owned_positions": len(owned), "pending_entries": pending_entries,
                "pending_exits": pending_exits, "outcome_uncertain": uncertain,
                "reversal": (f"{reversal['from']}->{reversal['to']}:{reversal['stage']}"
                             if reversal else None)}

    def _exposure_note(self, state):
        note = (f"strategy_owned_positions={state['owned_positions']} "
                f"pending_orders={state['pending_entries'] + state['pending_exits']}")
        if state["owned_positions"] and not self.live:
            note += ("; DEMO ownership is not kept across a restart: a restarted strategy never "
                     "adopts or closes these positions")
        if state["reversal"] and self.reversal["stage"] != "closing":
            note += (f"; reversal {self.reversal['from']}->{self.reversal['to']} stopped after its "
                     f"close was sent (stage {self.reversal['stage']}): no opposite order "
                     "was confirmed by this reversal")
        return note

    def _halt(self, reason, detail):
        self.halted = reason
        _LOGGER.critical(
            "Trading stopped reason=%s strategy=%s environment=%s: %s. No order is retried and "
            "open positions are not closed (%s). Reconcile positions on Capital.com before "
            "restarting.", reason, self.strategy.key, "LIVE" if self.live else "DEMO", detail,
            self._exposure_note(self.status()),
        )
        self.monitor.halted(reason, outcome_uncertain=reason == "order_outcome_uncertain")
        raise ExecutionHalted(reason)

    def _report_shutdown(self):
        self._report("Shutdown complete")

    def _report(self, event):
        state = self.status()
        _LOGGER.warning(
            "%s: no further signals or orders. Open positions are not closed (%s)%s",
            event, self._exposure_note(state),
            "; an order request was interrupted and its outcome is uncertain: reconcile on "
            "Capital.com before restarting" if state["outcome_uncertain"] else "",
        )


def run(strategy: SinglePositionStrategy, args, *, connect: Callable, wait: Callable):
    """Run ``strategy`` until ``--cycles`` or a stop; see the module documentation."""
    return SinglePositionExecution(strategy, args, connect=connect, wait=wait).run()
