# Shared single-position online execution

Issues #9 and #10. Every order-capable strategy (moving-average, sma, hma, ema-hma,
multiple-hma) runs one online lifecycle,
`src/trading_bot/execution/single_position.py`. A strategy module supplies only
its market-data reads and a pure decision. Scheduling, signal freshness,
broker-confirmed position state, ownership, order confirmation, network recovery,
session renewal, graceful shutdown and LIVE gating are shared.

Offline tests do not establish LIVE readiness. No strategy is certified for real
money by this change. See the [DEMO validation plan](demo-validation-plan.md).

## Architecture

```text
tb-trade [--strategy KEY]          (tools/trade.py: selection only, no broker code)
    |
strategies/registry.py             (capabilities; resolves the strategy main())
    |
strategies/<key>.py                (options, defaults, signal inputs, pure decision)
    |  SinglePositionStrategy(key, symbol, size, schedule, signal, target, probes, days, reversal)
    v
execution/single_position.py       (SinglePositionExecution)
    +-- utils/scheduler.wait_until_targets     UTC candle boundaries, keepalive, polling
    +-- utils/network_recovery.CycleGuard      one run per boundary, never stale
    +-- utils/network_recovery.PendingOrders   DEMO confirmation + position visibility
    +-- utils/network_recovery.NetworkSupervisor  DEMO pause/resume; LIVE never resumes
    +-- utils/network_recovery.GracefulShutdown   SIGINT/SIGTERM deferred during an order
    +-- Ownership                               DEMO: from confirmations; LIVE: gate record
    +-- risk/live_execution.LiveExecution       LIVE gate, bound to the cycle deadline
    |
api/client.TradingApi              (Capital.com REST; read retries; mutation guards)
```

Nothing above was copied: the engine calls the existing classes. The only
changes to them are a confirmation callback on `PendingOrders` (to record
ownership), `TradingApi.forbid_mutations()` (to back `--read-only` at the
client) and, for issue #10, `PendingOrders.record_close(require_full_close=True)`
and `PendingOrders.settle()` (below). The engine is imported only by online entry points, never by
backtesting.

Issue #37 adds an optional observer (`self.monitor`), on by default since issue #43. The engine
reports the transitions it already makes: lifecycle, signals, skipped cycles,
acknowledged and confirmed orders, halts, recovery and schedule-based market
status. For each confirmed and reflected order, `PendingOrders` first calls
`on_reconciled` (`Ownership.reconciled`, as before), then drops the entry, then calls
the new `on_confirmed` (`SinglePositionExecution._confirmed`, which reports to the
monitor). An entry whose ownership callback fails or is interrupted stays pending.
It is never lost from tracking: at worst it is counted as both pending and owned.
`NetworkSupervisor` accepts an `observer` for pause and resume. Monitoring only
updates memory and never raises into the engine; see [management](management.md).

Issue #39 adds `self.control`, only for DEMO runs with `--remote-control`. `_control_tick`
performs a requested pause, resume or stop on the trading thread, in the waits and before
each freshness check that precedes a signal or an order. A pause or resume calls
`CycleGuard.expire()`, so the existing freshness checks refuse every boundary up to that
moment. A stop calls `GracefulShutdown.stop()`, which acts as SIGTERM. `NetworkSupervisor`
accepts a `tick` that runs once a second during an outage. Without the option all these
paths are unchanged. See [process control](management.md#process-control).

## Strategy decision interface

```python
SinglePositionStrategy(
    key="hma", symbol="EURUSD", size=100,
    schedule=[0, 30],                     # minute boundaries
    signal=lambda api, boundary: ...,     # market-data reads; None = unavailable
    target=lambda value, side: ...,       # pure: BUY, SELL, FLAT or HOLD
    probes=(("MINUTE_30", 48),),          # history reads of --read-only cycles
    days=7,                               # 5: wait while the FX market is closed
    reversal=REFUSE_REVERSAL,             # or STOP_AND_REVERSE (issue #10)
)
```

- `signal(api, boundary)` reads market data for the cycle boundary and returns
  any strategy-specific value. **None means the signal is unavailable** (a
  missing completed candle, short history, the moving-average startup wait): the
  cycle ends with no position read and no order.
- `target(value, side)` is pure. `side` is the verified side of the
  strategy-owned position (`"BUY"`, `"SELL"`, or None when it owns none). It
  returns:
  - `BUY` / `SELL`: hold a position on that side (open one if flat);
  - `FLAT`: hold no position (close the owned one);
  - `HOLD`: keep whatever is verified (no order).

  Anything else stops trading (`invalid_strategy_target`).
- `reversal` is the strategy's explicit **reversal policy**: what a `BUY` target
  over an owned `SELL` (or the reverse) does.
  - `REFUSE_REVERSAL` (default): trading stops, the owned position stays open
    (`reversal_requires_confirmed_close`). hma, ema-hma and multiple-hma use it;
    their decisions never request a direct reversal, so the policy is only a guard.
  - `STOP_AND_REVERSE`: a confirmed close, then the opposite entry
    ([below](#stop-and-reverse-issue-10)). sma and moving-average use it.

The decisions reuse the rules shared with the backtests in
`strategies/signals.py`:

| Strategy | Signal value | Target |
| --- | --- | --- |
| hma | `calculate_hma_result(..., boundary)`: completed candles only | `configured_side_target(signal, direction) or FLAT` |
| ema-hma | `signals.ema_hma_signals(...)`: `(EMA trend, HMA trigger)` from one read of candles completed by the boundary (`completed_history`); None when unavailable | `agreement_target(trend, trigger, side) or FLAT` |
| multiple-hma | `signals.multiple_hma_signals(...)`: `(4H vote, 30m HMA trigger)` from 4H and 30-minute candles completed by the boundary; None when either is unavailable | `agreement_target(vote, trigger, side) or FLAT` |
| sma | `sma_side(...)` on the newest 21 ask opens, or `HOLD` at equality | signal side or keep the verified position; `STOP_AND_REVERSE` |
| moving-average | `moving_average_side(...)` on the newest 20 ask opens after the startup wait, or `HOLD` at equality | signal side or keep the verified position; `STOP_AND_REVERSE` |

Multiple timeframes: `signal` may read any number of timeframes.
`utils/candles.completed_closes(payload, timeframe, boundary)` works for any
resolution and returns only candles that have completed by the boundary, so a 4H
candle is usable from the boundary at which it closes and never before
(`tests/test_single_position_execution.py::MultiTimeframeTests`). The boundary is
the one `CycleGuard` accepted, so a strategy never reads "now", and a delayed
response cannot bring a candle that completed after the boundary into its
decision. With `count=N` it returns exactly the newest N completed closes and
skips the cycle when fewer have completed; `strategies.indicators.completed_history`
reads N + 1 candles for that, because the newest is usually still forming.
With `--verbose`, each selection logs `Completed candles selected` with the latest received, latest
completed and expected candle, the number of forming candles excluded and the
number used.

## One cycle

```text
wait for the next boundary      keepalive every 5 min; DEMO confirmations polled
(days == 5: wait for open)      confirmations still polled while closed
CycleGuard.start(boundary)      already executed or stale -> skip
candle settle delay             opt-in, once, until boundary + delay (not --read-only);
                                keepalive and confirmations polled as above;
                                stale after it -> skip (stage candle_settle)
prepare_trading_cycle()         ping/renew/verify account; failures stop or pause
--read-only: history probes, then next boundary (nothing below runs)
PendingOrders.resolve()         unconfirmed DEMO order -> skip (no decision)
CycleGuard.fresh("signal")
value = strategy.signal(...)    None -> skip
report the calculated signal
verified = broker positions     ownership reconciled (see below)
target = strategy.target(value, verified.side)
transition:
  target == verified            nothing
  FLAT, owned position          resolve(attempts=3), fresh("order"), close it
  BUY/SELL, flat, no unowned    resolve(), fresh("order"), open it
  BUY/SELL, flat, unowned open  entry blocked (warning, no order)
  BUY<->SELL, REFUSE_REVERSAL   stop: reversal_requires_confirmed_close
  BUY<->SELL, STOP_AND_REVERSE  confirmed close, revalidate, open (see below)
```

`--max-signal-delay` is checked at cycle start, before the signal, immediately
before each order and, in LIVE, by the gate after its broker reads and again
by the client after rate limiting, immediately before the HTTP request. A
boundary missed during an outage or a long wait is never replayed: a signal
that is too old never becomes valid after reconnecting.

## Candle settle delay (issue #17)

Capital.com can serve a candle that has already completed without its final
ticks, or with every ask price shifted by one candle, for seconds after its
boundary. Decisions made at the usual time (about +2 to +5 s) can therefore
differ from the settled history the backtests use. The
[research](../research/candle-publication-latency/RECOMMENDATION.md) found faults
up to about +20 s for timeframes up to `MINUTE_30` and about a minute for `HOUR`
and `HOUR_4`.

The engine can wait before a decision's reads. The delay is **opt-in and off by
default**: without the options below, every strategy keeps its original timing.

| Option | Default | Applies at |
| --- | --- | --- |
| `--candle-settle-delay S` | `0` | every boundary at which a candle of the strategy completes |
| `--hourly-candle-settle-delay S` | `--candle-settle-delay` | the strategy's `HOUR` or longer candles, in place of `--candle-settle-delay`, also when smaller or 0 |

- Each strategy declares the candle timeframes it decides on
  (`SinglePositionStrategy.candle_timeframes`; synthetic `HOUR_2` completes only
  at even hours). Each input completing at a boundary needs the hourly delay if its
  candle is `HOUR` or longer, and `--candle-settle-delay` otherwise. A decision
  reads every input **once**, after the longest delay any of its completing inputs
  needs. Where no candle of the strategy completes (an `HOUR` strategy polled at
  :30), it does not wait.
- Examples with `--candle-settle-delay 30 --hourly-candle-settle-delay 10`: an
  `HOUR` strategy reads at +10 s, and 0 instead of 10 means +2 s, as without a
  delay. multiple-hma (`HOUR_4` and `MINUTE_30`) reads at +30 s also when its
  `HOUR_4` candle completes, because its `MINUTE_30` candle completes at the same
  boundary. With the candidate values (hourly 75), it reads both at +75 s there.
- The delay counts from the boundary. A cycle that starts later than the delay
  does not wait again.
- Session validation, pending confirmations, positions and candles are all read
  **after** the wait, so ownership checks act on current broker state.
- The wait keeps the scheduler wait's read-only duties. An acknowledged DEMO order
  is polled every 10 s against its own confirmation deadline, so a confirmation
  published during the wait is found in time, and one still missing at its
  deadline stops trading then, not after the wait. The session keepalive runs every
  5 min. No signal is calculated and no order is sent while an order is
  unconfirmed: the cycle still skips at `PendingOrders.resolve()` after the wait.
- **The boundary never moves.** `CycleGuard` measures age from the original
  boundary. A cycle that becomes stale while waiting is skipped with
  `reason=stale_boundary stage=candle_settle`, before any read or order. The
  freshness checks before the signal and each order are unchanged.
- Impossible settings are refused before authentication. The parser refuses a
  delay that is not below `--max-signal-delay`. The engine refuses a delay that
  one of the strategy's inputs can need and that is not below its deadline (an
  hourly-only strategy never needs `--candle-settle-delay`), the smaller of
  `--max-signal-delay` and the schedule interval
  (`candle_settle_delay_exceeds_signal_deadline`). Example: sma and
  moving-average decide every minute and need less than 60 s.
- SIGINT/SIGTERM interrupt the wait. Nothing is read or sent.
- `--read-only` never waits.
- Request pacing, network recovery, uncertain-order handling, the LIVE gate,
  strategy rules and backtests are unchanged. A missing or failed read after the
  wait skips the cycle and keeps the position, as before.

**Candidate values, not yet confirmed:** `--candle-settle-delay 30
--hourly-candle-settle-delay 75`. In the issue #17 recording they reduced signal
disagreement with the settled data from 494 to 2 of 7,017 paired decisions. They
come from one dataset (HOUR_4 rests on six boundaries) and need the fresh DEMO
validation run described in the recommendation before they could become
defaults. Costs:

- Decisions and fills come later, so fills move further from the next-open
  fills the backtests assume.
- Less time is left for the order and its confirmation. The tightest case is
  sma and moving-average on `MINUTE`: about 29 s.
- sma and moving-average read the open of the newest candle. After a 30 s wait,
  that is the minute that has just started, not the previous one. This is their
  documented rule, but their visible behavior changes.

## Execution states

`SinglePositionExecution.status()` reports the in-memory state without a broker
request: `phase`, `desired` (the latest decision), `verified` (the last broker-
verified owned side), `owned_positions`, `pending_entries`, `pending_exits` and
`outcome_uncertain`, and `reversal` (`"BUY->SELL:<stage>"` while a reversal is
in progress within its boundary, otherwise None; stages `closing`,
`confirming_close`, `revalidating`, `entering`).

```text
            open acknowledged (HTTP 200)          confirmed + listed
   flat  ------------------------------> entry_pending ---------------> open
    ^                                        |                           |
    |      close confirmed + no longer listed|   close acknowledged       |
    +------------------------------ exit_pending <------------------------+
    |                                        |
    |   owned position no longer listed (broker stop, manual close): DEMO releases
    |   ownership and is flat; LIVE stops (journal must be reconciled)
    |
 any state -> halted: uncertain or unexpected order outcome, rejected or
              mismatched or partial confirmation, confirmation deadline, refused
              reversal, reversal close not reflected, LIVE opening budget spent
              after a reversal close, inconsistent ownership, unknown target
```

| State | Meaning | Orders allowed |
| --- | --- | --- |
| desired | What the latest decision asked for | — |
| verified | Owned side from the broker's position list | — |
| entry_pending / exit_pending | DEMO: HTTP 200 received, broker confirmation or position list not yet consistent | none; no decision is made |
| open (confirmed entry) | Confirmation names the deal and it is listed on the instrument | close only, or hold |
| flat (confirmed exit) | Confirmation accepted and the deal no longer listed | entry, if no unowned position on the instrument |
| rejected | Confirmation `REJECTED`/not `ACCEPTED` or details differ | none: trading stops (existing policy) |
| uncertain | Transport failure, interruption, unexpected status or exception during the request | none: trading stops, never retried |

## Order confirmation lifecycle

An HTTP request succeeding, HTTP 200, a deal reference or a strategy request is
never treated as a fill.

- **DEMO.** `createPosition`/`closePosition` HTTP 200 records a pending entry in
  `PendingOrders` before a deferred shutdown can take effect. It stays pending,
  across client replacement, until `/confirms/{dealReference}` is `ACCEPTED`
  with the same reference, instrument, direction, size and exactly one `OPENED`
  affected deal, and the position list shows that deal (open) or no longer shows
  it (close). A reversal's close additionally requires `affectedDeals` to be
  exactly that deal with status `FULLY_CLOSED`; anything else (such as
  `PARTIALLY_CLOSED`) stops trading (`order_confirmation_mismatch`,
  `close_not_fully_closed`). It is polled between boundaries. After 300 s
  (`ORDER_CONFIRMATION_TIMEOUT`) trading stops. Any other outcome
  (`REJECTED`, mismatch, missing reference) stops trading for manual
  reconciliation.
- **LIVE.** The gate confirms synchronously inside `execute()` (five checks
  1.1 s apart), verifies the opened position and broker stop, or verifies the
  closure, and records it in the durable journal. `PendingOrders` is disabled.
  A reversal's close (`closePosition(dealId, require_full_close=True)`, passed
  to `execute()`) must meet the DEMO rule before the position list is read:
  `ACCEPTED` for the submitted reference, and `affectedDeals` exactly that deal,
  `FULLY_CLOSED` (the shared `network_recovery.fully_closed`). Anything else
  stops the gate (`live_close_not_fully_closed`) with the intent still pending
  and the deal still owned in the journal, so no opposite entry is sent and a
  restart requires manual reconciliation. An ordinary close (FLAT, or any other
  strategy) is unchanged: `ACCEPTED` for its reference and no longer listed.
- **Both.** Any non-200 return, exception or interruption from an order request
  is an uncertain outcome: trading stops (`order_response_unexpected`,
  `order_outcome_uncertain`, or the client's `TradingUnavailable` with
  `mutation=True`). Order-changing requests are never retried.

## Position ownership

The strategy closes only positions it can prove it opened.

- **DEMO.** A deal becomes owned only when `PendingOrders` reconciles its
  confirmation: the confirmation names the deal and the position list shows it
  on the instrument. A position with the same instrument, side and size is
  never adopted (`test_ownership_is_never_inferred_from_a_matching_instrument_and_direction`).
  Ownership is kept in memory, so it survives client replacement after an
  outage but not a restart.
- **LIVE.** The engine reads the gate's journal-backed `owned` record and never
  edits it. The client already lists only gate-owned positions in LIVE.
- **Unowned positions on the instrument** (manual, another strategy, an earlier
  run) are never closed or adopted. While any is open, entries are blocked with
  a warning: the account would no longer hold only the strategy's position, and
  on a netting account the order could change the other position. Positions on
  other instruments are ignored. In LIVE the gate already refuses entries while
  any position or working order exists.
- **Broker-side closures** (stop, manual close, margin): in DEMO the owned deal
  is no longer listed, ownership is released and the strategy is flat; it may
  enter again. In LIVE the journal still records the position, so the engine
  stops (`live_owned_position_closed_outside_strategy`) instead of waiting for
  the gate to refuse the next entry.
- **Opposite orders.** The engine closes with `closePosition(dealId)` and never
  relies on an opposite market order: depending on the account mode that would
  close, hedge or be refused. A reversal is a confirmed close followed by a new
  entry, or a stop, depending on the strategy's policy (below).
- **Restart.** DEMO starts owning nothing, so a position left by an earlier run
  blocks entries until it is closed or managed on Capital.com; it is never
  adopted automatically. LIVE refuses to start while the previous journal has a
  pending intent or an owned position. Every exit reports
  `strategy_owned_positions` and states that DEMO ownership is not kept.

### Change from earlier DEMO behavior

Before issue #9, HMA, EMA-HMA and Multiple-HMA closed **every** position on the
instrument in DEMO, including positions they had not opened. They now close only
their own. Entries were, and still are, blocked while any position is open on
the instrument. LIVE behavior was already owned-only.

## Stop-and-reverse (issue #10)

### Previous behavior

- **Before PR #14**, moving-average and sma sent one market order on the opposite
  side without closing the open position. DEMO netting accounts ended **flat**
  (the order closed the position). DEMO hedging accounts opened a second,
  offsetting position, and positions accumulated. LIVE refused the order
  (`live_open_order_limit_reached`) and stopped.
- **PR #14 (issue #9)** removed the opposite order: the first reversal stopped
  trading with the owned position open (`reversal_requires_confirmed_close`).

### Semantics

moving-average and sma declare `STOP_AND_REVERSE`. Their online positions now
follow the backtests' directional semantics. Long/flat was not adopted.

| Verified position | Target | Action |
| --- | --- | --- |
| flat | BUY / SELL | open that side (blocked while an unowned position is on the instrument) |
| BUY / SELL | same side | hold, no order |
| BUY | SELL | close BUY, confirm the closure, then open SELL |
| SELL | BUY | close SELL, confirm the closure, then open BUY |
| BUY / SELL | FLAT | close the owned position |
| any | HOLD | no order |

### Reversal sequence

```text
verified = broker positions          owned deal = broker-listed deal this process opened
fresh("order"), closePosition(dealId)   one request; HTTP 200 recorded as pending close
                                        (require_full_close)
await closure (read-only, 1 s polls) PendingOrders.settle(): /confirms ACCEPTED,
  while fresh("reversal_confirmation")  affectedDeals == [that deal, FULLY_CLOSED],
                                        and the position list no longer shows it
                                        LIVE: the gate already checked the same rule
                                        and the list, synchronously, before returning
verify positions again               the closed deal is gone; no owned position;
                                     an unowned position on the instrument -> no entry
shutdown check, prepare_trading_cycle()  session valid, same account and host
shutdown check, LIVE --max-orders    budget spent -> stop flat (reversal_entry_not_permitted)
fresh("order"), createPosition(side)  one request; DEMO pending until confirmed and
                                        listed, which records ownership; LIVE: the gate
                                        applies every risk check and confirms
```

The engine never sends an opposite order over an open position, and it never
retries or duplicates a close or an entry. While the reversal's close is
pending, no other decision is made. A new boundary that arrives while it is
still unconfirmed is skipped (`order_confirmation_pending`).

### Netting and hedging accounts

The requests are identical on both: an explicit `closePosition(dealId)`, then a
new entry on a flat account. On a netting account the entry therefore never
reduces or offsets another position. On a hedging account no offsetting
position is ever created. Positions on other instruments are ignored. DEMO
validation used a netting account (the only one available). Hedging is covered
by the mocked-broker tests (`tests/test_confirmed_reversal.py`,
`tests/test_execution_assumptions.py::ReversalExecutionTests`).

### Stale signals

The closure is awaited only while the boundary is still valid
(`min(--max-signal-delay, schedule interval)`; 60 s for these one-minute
strategies). If it is not confirmed in time, the reversal is abandoned
(`Reversal entry abandoned reason=close_confirmation_pending`). That signal never
opens a position. The close stays pending, is reconciled at later boundaries
like any close (within the 300 s confirmation deadline), and the next fresh
decision is made from the verified, flat position. A signal that becomes stale
after the confirmed close (`stale_boundary stage=order`) likewise opens nothing.
In LIVE, the gate and the client recheck the deadline immediately before the send.

### LIVE limits

A reversal is one closing request and one **opening** order. `--max-orders`
counts opening orders per process (documented semantics, unchanged). Closing an
owned position stays allowed when the limit is reached, as before. Before the
opposite entry the engine reads the gate's opening count. When no opening order
is left, it sends nothing more and stops **flat** (`reversal_entry_not_permitted`).
With the default `--max-orders 1`, the first LIVE reversal therefore closes the
position and stops. `--max-orders N` allows the initial entry and N−1 completed
reversals.

Every other limit stays inside the LIVE gate and is applied to the opposite
entry as to any entry: account, endpoint and session identity, hedging mode,
direction restrictions, no other position or working order on the account,
margin, exposure, per-trade and cumulative charges, the session loss limit, the
planned stop loss and the mandatory broker stop (`stopDistance`, verified after
the fill). If the gate refuses the entry, nothing is sent, the gate stops the
process (`LiveSafetyStop`) and the strategy is flat. No default was relaxed, and
nothing bypasses the gate.

### Failures and recovery

All follow the existing fail-closed policies. Nothing is retried automatically.

| Failure | Outcome |
| --- | --- |
| Close answered non-200 | stop (`order_response_unexpected`); no entry |
| Close transport failure, interruption or exception | uncertain: stop, no recovery (`TradingUnavailable` mutation / `order_outcome_uncertain`) |
| Close confirmation `REJECTED` or for another reference | stop: DEMO `order_confirmation_mismatch`; LIVE `live_order_not_confirmed_accepted` |
| Partial closure (`PARTIALLY_CLOSED`, other or several deals, empty, missing or malformed `affectedDeals`) | stop, whatever the position list shows: DEMO `close_not_fully_closed`; LIVE `live_close_not_fully_closed` (journal pending and owning the deal) |
| Close confirmed but still listed (confirmation and list disagree) | DEMO: pending; the signal is abandoned; stop at the 300 s deadline (`order_confirmation_unresolved`). LIVE: stop (`live_closure_not_verified`) |
| Confirmation delayed or missing | pending; abandoned after the boundary; later boundaries skip; stop at the deadline |
| Closed deal listed again after confirmation | stop (`reversal_close_not_reflected`) |
| Read failure (network) while confirming | DEMO: pause, reconnect and reconcile; the pending close is kept and the next fresh decision decides; LIVE: stop |
| Unowned position appears on the instrument | no entry (`Reversal entry blocked`); flat; entries stay blocked until it is closed |
| Shutdown during the close request | deferred until it returns; acknowledged close recorded; no entry; exit 130/143 |
| Shutdown while confirming or revalidating | stop at once; no entry; the exit report names the interrupted reversal stage |
| Session invalid or account changed before the entry | stop or pause (`prepare_trading_cycle` policies); no entry |
| Signal stale after the close | no entry; the next fresh decision decides from flat |
| LIVE opening budget spent | stop flat (`reversal_entry_not_permitted`) |
| LIVE gate refuses the entry (charges, exposure, account, …) | stop flat (`LiveSafetyStop`) |
| Entry answered non-200, rejected or uncertain | stop (existing entry policies); flat or uncertain, reported |

## Network recovery and sessions

Unchanged policies, now for every strategy (see [network recovery](network-recovery.md)
and [session lifecycle](session-lifecycle.md)):

- read-only GETs: bounded retries (`--network-retries`, backoff, jitter);
- trade-changing requests: one attempt, never retried;
- DEMO outage: pause, probe every `--recovery-interval`, build a fresh client
  that must log in, rediscover and match the pinned account, reconcile positions
  and working orders and recheck pending orders, then resume at the next future
  boundary; `--max-outage` bounds the pause; an unconfirmed order bounds it to its
  deadline;
- authentication, permission, identity or malformed-response failures stop;
- an uncertain order outcome stops without recovery;
- LIVE never resumes automatically: a new LIVE session needs a restart and the
  full preflight;
- sessions are validated or renewed at each boundary (`prepare_trading_cycle`)
  and every 5 minutes while waiting.

## Graceful shutdown

SIGINT/SIGTERM while waiting or reading stop at once (exit 130/143). During an
order request they are deferred until that one request returns, and an HTTP-200
acknowledgement is recorded first; a second signal forces an immediate interrupt,
reported as an uncertain outcome. Stopping never sends an order and never closes
positions. Every exit reports owned positions and pending orders; unconfirmed
DEMO orders print a reconciliation warning. A remote stop (`--remote-control`) takes the
same path at the next safe point and never forces an interrupt.

## Command-line options

Every order-capable strategy accepts the shared execution options
(`trading_config.add_execution_arguments`), validated before credentials are
loaded:

| Option | Meaning |
| --- | --- |
| `--read-only` | DEMO only. Session and history reads per boundary; never calculates signals, reads positions or places orders. The client refuses mutations (`forbid_mutations`), also after recovery |
| `--cycles N` | Stop after N attempted boundaries |
| `--verbose` | Show candle, indicator, execution and scheduling diagnostics |
| `--no-color` | Plain output on a terminal ([colors](cli.md#terminal-colors)) |
| `--network-retries`, `--network-retry-delay`, `--network-retry-max-delay`, `--network-retry-jitter` | Read-only GET retries |
| `--recovery-interval`, `--max-outage`, `--no-network-recovery` | DEMO pause/resume |
| `--max-signal-delay` | Stale-cycle limit, seconds |
| `--candle-settle-delay`, `--hourly-candle-settle-delay` | Opt-in wait before reads, seconds after the boundary; default 0 ([candle settle delay](#candle-settle-delay-issue-17)) |

Strategy-specific options are unchanged (see the [CLI guide](cli.md)).

## Remaining strategy-specific differences

| Strategy | Signal input | Known online/backtest difference |
| --- | --- | --- |
| hma | completed candles; missing expected candle skips | LIVE limits only |
| ema-hma | completed candles (#11); missing expected candle or short history skips | LIVE limits only |
| multiple-hma | completed candles of both timeframes (#11); a 4H candle from the boundary at which it completes | broker 4H candles instead of aggregated buckets; no decision after the weekend reopening until the first new 4H candle completes; LIVE limits |
| sma | newest 21 ask opens at one-minute boundaries | confirmed stop-and-reverse with two separately filled legs; an unconfirmed close or a LIVE limit leaves it flat; opens one candle earlier than the simulation |
| moving-average | newest 20 ask opens, after the startup wait | as sma; the backtest has no startup wait |

Before #11, which candle ended the ema-hma/multiple-hma window depended on when
the broker published the new candle, not only on the boundary. In the PR #14 DEMO
validation (`docs/demo-validation-report.md`), the 5-minute window fetched about
4 s after the boundary ended with the just-completed candle in 13 of 15 cycles and
with the just-started candle in 2. Completed-candle selection removes this
dependence: both responses give the same inputs
(`docs/completed-candle-validation-report.md`).

## Adding a single-position strategy

1. Put the pure rule in `strategies/` (shared with its backtest adapter).
2. In the strategy's `main()`: build the parser with `add_trading_arguments`,
   the strategy's own options and `add_execution_arguments`; call
   `check_execution_arguments` and `network_policies(args)` before anything
   authenticates.
3. Build `SinglePositionStrategy` with a `signal` that reads only completed
   candles for the boundary (`completed_closes`) and returns None when the
   expected candle is missing, and a pure `target`.
4. Call `run(strategy, args, connect=..., wait=...)`. Do not add a loop, sleep,
   order call or position read to the module
   (`tests/test_shared_execution_safety.py` enforces this).
5. Register the DEMO/LIVE modes and `trading_options` in the registry only after
   the tests and a DEMO validation exist.

### Donchian (#12)

`DonchianStrategy.target(candles, direction)` is already position-aware and
pure. Its online module needs a `signal` returning completed candles (or None),
a `target` mapping None to `FLAT`, and `reversal=STOP_AND_REVERSE` for its
long-to-short changes. The confirmed close-then-open, its failure handling and
its LIVE budget check are the engine's, so no Donchian-specific execution code
is needed.

### Grid (#13)

Grid is multi-order and must not use this engine. It can reuse
`wait_until_targets`, `CycleGuard`, `NetworkSupervisor` (with its own pending
tracker), `GracefulShutdown`, `prepare_trading_cycle`, the read-retry policy,
`completed_closes`, `forbid_mutations` and `add_network_arguments`. Its working
orders, lots, ownership and LIVE risk policy need their own model; the
single-position restriction is not relaxed for it.
