# Management status, events and local interface

Issue #37, phase 1. A running strategy can publish a sanitized status snapshot and
structured events to a private local store. Separate local programs read them
through one frontend-independent interface. `tb-manage` is the first such reader,
and the read-only Discord monitor `tb-discord` ([Discord](discord.md), issue #38) is
the second. A dashboard can build on the same interface later, without touching the
execution engine. Issue #39 adds opt-in [process control](#process-control) of DEMO runs.

Publishing is **on by default** for every online run of the order-capable strategies:
DEMO, LIVE and `--read-only` (issue #43). It needs no Discord, extra dependency or
configuration, and trading is the same with or without it. With `--no-management` a
strategy writes no management files and starts no thread.

## Architecture

```text
execution/single_position.py  SinglePositionExecution
    |  monitor.<transition>(...)   memory only, isolated, never raises
    v
management/monitor.py          ExecutionMonitor: status view + snapshots from status()
    |  bounded queue, one latest status
    v
management/publisher.py        ManagementPublisher: daemon writer thread, heartbeat
    v
management/store.py            ManagementStore -> <runtime>/<env>/<instance>.sqlite3
                                         ^ read-only (mode=ro)
management/store.py            ManagementReader
management/interface.py        ControlRequest -> ManagementInterface -> ControlResponse
tools/manage.py                tb-manage (frontend, read-only)
discord_monitor/               tb-discord (Discord frontend); later a dashboard

Only with --remote-control (DEMO):
management/control_socket.py   ControlClient -> <runtime>/demo/<instance>.sock -> ControlServer
management/control.py          ProcessControl: requests in, taken by the trading thread
```

The `trading_bot.management` package imports no broker, credential, risk or
order-capable module. It cannot submit, modify or cancel an order. The engine
reports the transitions it already makes. It reuses `SinglePositionExecution.status()`,
the `PendingOrders` confirmation callback, the `NetworkSupervisor` pause and resume,
`GracefulShutdown` and the existing halts. Strategy rules, ownership,
reconciliation, stale-signal checks, DEMO/LIVE boundaries and risk gates are
unchanged.

## Publishing options

Every order-capable strategy (`tb-trade --strategy KEY` and the `trading-bot-*`
commands) accepts:

| Option | Default | Notes |
| --- | --- | --- |
| `--management` | on | Explicit form of the default, kept for existing commands |
| `--no-management` | off | Record nothing for this run: no directory, lock or database is created or changed |
| `--management-dir DIR` | `$XDG_STATE_HOME/trading-bot/management`, else `~/.local/state/trading-bot/management` | Store location. Relative paths are resolved against the current directory |
| `--remote-control` | off | DEMO trading runs only: accept pause, resume and stop from this user's local programs ([process control](#process-control)). Refused with `--REAL`, `--read-only` or `--no-management` |
| `--instance-id ID` | `STRATEGY-SYMBOL`, such as `hma-eurusd`; `STRATEGY-SYMBOL-readonly` with `--read-only` | Name in the store. 1-64 characters: lower-case letters, digits, `-`, `_`. Must be unique per environment on the machine |

```bash
uv run tb-trade --strategy hma                          # publishes as hma-eurusd
uv run tb-trade --strategy hma --no-management          # records nothing
uv run tb-trade --strategy hma --time-frame MINUTE_5 --instance-id hma-m5
uv run tb-manage list
uv run tb-manage status --instance hma-m5
uv run tb-manage events --instance hma-m5 --limit 20
```

`--no-management` cannot be combined with `--management`, `--management-dir` or
`--instance-id`, in any order. The command exits with status 2 before
authentication and records nothing. `--management` combines freely with the other two.

`tb-backtest` and `trading-bot-hma --backtest` refuse all these options and never
create a store. `--read-only` runs publish their lifecycle and skipped or failed
cycles.

Two concurrent runs of one strategy, symbol and environment, for example hma on two
timeframes, share the default instance ID. The second keeps trading but is **not
monitored**: it logs `Management publishing disabled reason=instance_in_use`. Give
each its own `--instance-id`.

A `--read-only` diagnostic never verifies positions or orders. It therefore has its own
default instance ID, such as `hma-eurusd-readonly`. It cannot replace the status or
events of the trading instance, for example a halt with an uncertain order, and the two
can run at the same time. An explicit `--instance-id` is used exactly as given: do not
reuse a trading instance's ID for a diagnostic. Once both are recorded, `tb-manage status`
and `events` need `--instance`.

Defaults for the store live in `src/trading_bot/management/`:

| Setting | Value | Module |
| --- | --- | --- |
| Events kept per instance and environment | 2000 | `store.DEFAULT_MAX_EVENTS` |
| Maximum event age | 30 days | `store.DEFAULT_MAX_EVENT_AGE_DAYS` |
| SQLite lock wait (write or read) | 1 s | `store.SQLITE_TIMEOUT` |
| Queued events before dropping | 256 | `publisher.DEFAULT_CAPACITY` |
| Heartbeat interval | 30 s | `publisher.DEFAULT_HEARTBEAT_INTERVAL` |
| Writer wait at shutdown | 2 s | `publisher.DEFAULT_CLOSE_TIMEOUT` |
| Consecutive write failures before disabling | 3 | `publisher.DEFAULT_MAX_FAILURES` |

## Storage, privacy and isolation

```text
<runtime>/                         0700, created if missing; refused if group/other access
  demo/ | live/                    0700
    <instance>.sqlite3             0600: meta, one status row, bounded events
    <instance>.sqlite3-wal, -shm   0600 while a writer runs (WAL)
    <instance>.lock                0600: flock held by the writing process
    <instance>.sock                0600: control socket, only while a --remote-control run holds the lock
    <instance>.paused              0600, empty: the user paused this instance; a restart starts paused
```

- **Outside the checkout by default.** When a repository-local directory is
  needed, use `--management-dir .runtime`. `/.runtime/` is Git-ignored, and
  `MANIFEST.in` never includes it.
- **Restrictive permissions.** An existing runtime directory with group or other
  permissions is refused, never adopted or changed: run `chmod 700 DIR`. Databases,
  sidecars and locks must be regular files owned by the user. Links are refused.
- **One writer per instance and environment.** The writer holds an exclusive lock
  for its whole run. A second process with the same instance ID and environment
  keeps trading, but its publishing is disabled
  (`Management publishing disabled reason=instance_in_use`). DEMO and LIVE always
  use separate directories.
- **No misattribution.** Each database records its schema version, instance ID and
  environment. The writer and readers refuse a database whose record differs from
  its path (`store_identity_mismatch`), for example a copied file. The status row
  must name the same instance, environment and run. Every event and status carries
  the writing run's random `run_id`.
- **Validated when read.** Readers check the shape and types of the stored status and
  of every returned event. Invalid JSON, a missing essential field or a wrongly typed
  value fails that read with `store_record_invalid`, never with the content or an
  exception, and is neither repaired nor skipped. Every snapshot key the writer emits
  is required. A missing key is damage, while an explicit null means "none" or "not
  known"; an unknown pending count makes the position `unknown` (reason
  `pending_orders_unknown`), never zero. Order events must name their operation, and
  `trading.halted` and `lifecycle.stopped` must record `outcome_uncertain`. Readers
  return only allowlisted event fields, and none for an unrecognized event type. A smaller `limit` can still read the
  events beside a malformed one. An unreadable runtime directory is
  `store_read_failed`, not an empty store.
- **Sanitized content only.** Fields are allowlisted and typed (`schema.py`). Reason
  codes must match `[a-z0-9][a-z0-9_]{0,63}`, otherwise `unspecified`. Display text
  is single-line, printable and at most 80 characters. The schema has no field for
  deal IDs, order references, account identifiers, credentials, tokens, URLs, raw
  broker payloads or exception text.
- **Retention.** Every write, including status-only and heartbeat-only writes (at
  least once per heartbeat interval while a writer runs), removes events older than
  30 days and all but the newest 2000. The status row is replaced by each run.
- **Atomic creation.** A new database is created complete, under the instance lock:
  the schema and identity are committed in a temporary `<instance>.sqlite3.init`
  (owner-only, never listed or read), which then replaces the final path in one
  rename. A reader therefore finds either no database or an initialized one, never a
  file without its tables (formerly a `store_read_failed` race). Leftovers of an
  interrupted creation are removed by the next writer.
- **Crash safety.** A writer that exits normally returns the database to a
  self-contained rollback journal. After a crash the WAL remains readable, and the
  free lock shows that the process is gone.

## Failure isolation

Observability never blocks order confirmation, market reads, recovery or shutdown.

- The trading thread only updates memory under a short lock. Every monitor method
  catches and counts its own errors. Signals and `SystemExit` pass through as
  before.
- One daemon thread opens the store and performs every write. An unavailable store
  (`instance_in_use`, `runtime_directory_not_private`, `management_platform_unsupported`,
  `store_open_failed`, …) disables
  publishing with one warning, and trading continues.
- The queue is bounded. Further events are dropped and counted. Their `seq` numbers
  leave a visible gap, and the status reports `publisher.dropped_events`. Only the
  latest status is kept.
- A failed write's events are discarded and never replayed. Only the newest
  unwritten status snapshot is kept, in one slot, and the next writer pass writes it
  with its heartbeat. A heartbeat therefore never refreshes an older snapshot as if
  it were current. While storage fails, the last stored snapshot keeps its old
  heartbeat and becomes `stale` after three intervals. After three consecutive
  failures publishing is disabled.
- At exit the engine waits at most 2 s for the writer. The thread is a daemon, so it
  never keeps the process alive.

## Platform support

Publishing needs `fcntl.flock`, `os.O_NOFOLLOW` and owner checks (`os.getuid`,
`os.fchmod`). Linux, including WSL, and other POSIX systems with these facilities
are supported. On platforms without them, such as native Windows, modules still
import and trading runs normally. Publishing is refused with one warning,
`Management publishing disabled reason=management_platform_unsupported`, and no
runtime files are created. There is no fallback without symlink protection or the
writer lock. `tb-manage` still reads an existing store there, and process state is
`unknown`. This is tested by simulating the missing facilities. No native Windows
interpreter has run it. The warning appears on every default run there;
`--no-management` avoids it.

## Status snapshot (schema version 1)

```json
{
  "schema_version": 1,
  "instance": {"id": "hma-eurusd", "environment": "demo", "run_id": "9f2c…",
               "strategy": "hma", "label": "HMA(55) | MINUTE_30", "symbol": "EURUSD",
               "candle_timeframes": ["MINUTE_30"], "schedule_interval_seconds": 1800,
               "max_signal_delay_seconds": 120.0, "read_only": false,
               "started_at": "2026-12-19T08:00:01.123456Z"},
  "lifecycle": "running",
  "phase": "open",
  "halt_reason": null,
  "stop_reason": null,
  "position": {"state": "open", "side": "BUY", "verified_at": "…",
               "owned_positions": 1, "unowned_positions": 0},
  "orders": {"pending_entries": 0, "pending_exits": 0, "outcome_uncertain": false,
             "reversal": null},
  "last_signal": {"signal": "BUY", "boundary": "…", "at": "…"},
  "last_boundary": "…", "next_boundary": "…",
  "updated_at": "…", "heartbeat_at": "…", "heartbeat_interval_seconds": 30.0,
  "publisher": {"dropped_events": 0, "write_failures": 0}
}
```

- `lifecycle`: `starting`, `running`, `paused` (network recovery), `waiting_market_open`,
  `stopped` or `halted`.
- `phase`: `SinglePositionExecution.status()`: `flat`, `open`, `entry_pending`,
  `exit_pending` or `halted`.
- `position.state`: `unverified` until this run first reads the broker's position
  list, then `flat` or `open` from that list. DEMO ownership is never carried
  across a restart. A confirmed order updates it only after the broker confirmation
  and the position list both reflect it. `PendingOrders` records ownership,
  then drops the confirmed order from its pending entries, and only then reports the
  confirmation. The snapshot published with `order.confirmed` therefore already shows
  the updated pending count and ownership, also for confirmations found while waiting
  between boundaries. If ownership recording fails or is interrupted, the order stays
  pending. If the run stops (or the report fails) after ownership was recorded but
  before the confirmation was reported, the snapshot's `state` is `unknown`, with no
  `side` or `verified_at`, whenever the last reported `flat` or `open` contradicts
  `owned_positions` or `phase`. The ownership count alone never makes it `flat` or
  `open`.
- `orders`: acknowledged orders still awaiting confirmation, and whether an order
  outcome is uncertain.
- `control`: only for `--remote-control` runs. `enabled` (requests are accepted), `paused`
  (by the user) and `paused_since`, which is null when the pause comes from an earlier run.
  The lifecycle stays `running` while paused by the user, because `lifecycle=paused` means
  network recovery.
- Times are UTC, `YYYY-MM-DDTHH:MM:SS.ffffffZ`. `next_boundary` is the boundary the
  scheduler waits for.

### Reading a snapshot safely

A stored snapshot is never treated as current, healthy or flat by itself.
`schema.assess(status, now, process)` (shown by `tb-manage status`) reports:

| Field | Values |
| --- | --- |
| `availability` | `unknown` (no snapshot), `stale` (heartbeat older than 3 intervals, or the writer no longer holds its lock), `stopped` (the run ended) or `current` |
| `position` | `unknown` unless current or stopped. Otherwise, in this order of precedence: `uncertain` (order outcome uncertain), `changing` (order awaiting confirmation), `unknown` when the recorded position contradicts its ownership count or phase, `unverified`, or the verified `flat` or `open` |
| `health` | `healthy` only when current, running (or waiting for the market to open) and none of the `reasons` apply. Otherwise `attention`, `stopped` or `unknown` |
| `reasons` | `no_status_recorded`, `heartbeat_stale`, `process_not_running`, `order_outcome_uncertain`, `orders_pending_confirmation`, `pending_orders_unknown` (a pending count is not recorded), `trading_halted`, `network_recovery_paused`, `starting`, `paused_by_user`, `unowned_positions_on_instrument`, `position_state_inconsistent` (the recorded position contradicts its ownership count or phase), `boundary_overdue` (no update more than `--max-signal-delay` + 60 s after the expected boundary) |

## Events

Each event has `id` (store order), `run_id`, `seq` (per run, gaps mean drops), `at`,
`type` and `fields`:

| Type | Fields | Emitted when |
| --- | --- | --- |
| `lifecycle.starting` | `read_only` | Before authentication |
| `lifecycle.running` | | The client is verified, before the first wait |
| `lifecycle.stopped` | `reason`, `lifecycle`, `owned_positions`, `pending_orders`, `outcome_uncertain` | Every exit. Reasons include `cycles_complete`, `shutdown_requested`, `interrupted`, halt codes, `TradingUnavailable` codes, `configuration_error`, `live_safety_stop`, `read_only_cycle_failed` and `unexpected_failure` |
| `signal.changed` | `signal`, `previous`, `boundary` | A calculated signal differs from the previous one |
| `cycle.skipped` | `reason`, `boundary` | `stale_boundary`, `stale_after_settle_delay`, `order_confirmation_pending`, `stale_signal`, `signal_unavailable`, `paused_by_user` (only for the cycle a pause interrupts, not for every boundary of the pause) |
| `cycle.failed` | `boundary` | A cycle failed during wait or evaluation, and the cycle was skipped |
| `order.requested` | `operation` (`open`/`close`), `direction`, `reversal` | The order request is about to be sent: after the freshness and pending-order checks, inside the order's critical section (a pending shutdown was checked). Its outcome is not known yet. A request that fails unexpectedly ends in `trading.halted` (or `lifecycle.stopped`) with `outcome_uncertain=true` |
| `order.not_sent` | `operation`, `direction`, `reason` | A requested order was withdrawn before it was sent: `cycle_expired` (the LIVE gate found the cycle expired during its checks) |
| `order.submitted` | `operation` (`open`/`close`), `direction`, `reversal`, `awaiting` | The broker acknowledged the order (HTTP 200). DEMO: `awaiting=broker_confirmation` |
| `order.confirmed` | `operation`, `direction`, `confirmed_by` | DEMO: `broker_confirmation` once the confirmation and the position list agree. LIVE: `live_gate`, emitted with the submission because the gate confirms and verifies before it returns |
| `trading.halted` | `reason`, `phase`, `outcome_uncertain` | A fail-closed stop (`ExecutionHalted`) |
| `recovery.paused` | `reason`, `phase` (`startup`/`scheduled`) | `NetworkSupervisor` pauses for a transient outage |
| `recovery.resumed` | `phase`, `pending_orders` | Connectivity and broker state were verified again |
| `market.status` | `status` (`open`/`closed`), `source` | Only for strategies with a five-day trading week. `source=trading_schedule` is the configured FX trading week (`TradingApi.is_market_open`), not broker market status |
| `control.accepted`, `control.completed`, `control.rejected` | `action`, `source`, `request` (the full random request ID), `reason` | Audit of [process control](#process-control): an accepted request and its outcome. A completed stop is recorded as `lifecycle.stopped` |
| `control.refused` | The same | A submission that was not accepted, such as a duplicate. It says nothing about an earlier request with the same ID |

Market closure is never inferred from missing candles. A missing candle is reported
as `cycle.skipped reason=signal_unavailable`.

## Management interface (contract version 1)

```python
from trading_bot.management.interface import ManagementInterface
from trading_bot.management.store import ManagementReader

interface = ManagementInterface(ManagementReader())          # default runtime directory
response = interface.handle({"command": "get_status", "instance_id": "hma-eurusd"})
response.to_dict()
# {"version": 1, "ok": true, "command": "get_status",
#  "data": {"environment": "demo", "instance_id": "hma-eurusd", "process": "running",
#           "status": {...}, "assessment": {...}}, "error": null}
```

| Command | Request fields | `data` |
| --- | --- | --- |
| `ping` | | `contract_version`, `schema_version` |
| `list_instances` | `environment` | `instances`: `environment`, `instance_id`, `process` |
| `get_status` | `environment`, `instance_id` | `status` (or null), `assessment`, `process` |
| `get_events` | `environment`, `instance_id`, `limit` (1-500, default 50), `after_id` | `events`, oldest first |

`environment` and `instance_id` may be omitted only when exactly one recorded
instance matches (otherwise `instance_ambiguous` or `instance_not_found`). Unknown
fields, non-string keys or commands, and wrongly typed `environment`, `instance_id`,
`limit`, `after_id` or `version` values are refused with `invalid_request`. Field
types are checked before any lookup, so malformed JSON input never raises.
`close_position` is reserved and refused with `command_not_implemented`. Errors are
fixed codes, and `tb-manage` prints them and exits with status 1.

These commands read only the local store. They need no credentials and make no
broker request or connection to the trading process. `tb-manage` has no control
commands and imports no broker, credential or execution module.

## Process control

Issue #39. A user can pause, resume or stop one running **DEMO** instance. Both sides must
opt in: the run with `--remote-control`, and the frontend with a control client.
`tb-discord` offers it to its configured control users
([setup](discord.md#process-control-pause-resume-stop)). LIVE is never controllable.

```bash
uv run tb-trade --strategy hma --remote-control
```

> **Pause and stop do not close positions.** While a bot is paused or stopped its strategy
> also sends no normal exits. DEMO positions have no broker stop from this bot. Manage them
> on Capital.com.

| Command | What the engine does |
| --- | --- |
| `pause_trading` | Drops the current boundary. No signal or order, entry or exit, until resumed. Pending confirmations and their deadline, session keepalive and network recovery continue. An overdue or inconsistent order still stops trading |
| `resume_trading` | Only for a user pause. Checks that no order is pending, verifies the session and account, reads the broker's positions again, then waits for the next future boundary. If a check fails, it stays paused |
| `request_stop` | The existing graceful shutdown, as for SIGTERM (exit status 143). The process is not restarted. A process supervisor must be told not to restart on 143 |

There is no remote start, restart, order, close or parameter command.

**Safe points.** The trading thread takes a request only where nothing is in flight: once a
second in the scheduler, settle, market-closed and outage waits, at each boundary, before
the signal, and immediately before each order. An order request is never interrupted: its
acknowledgement is recorded first and the order stays tracked. During a stop-and-reverse, a
pause after the close leaves the strategy flat, without the opposite entry.

**Restart.** A pause survives a restart with `--remote-control`: the new run starts paused
until it is resumed. The pause is recorded in `<instance>.paused`, which only the holder of
the instance lock reads or changes. A new run reads it after the previous run released the
lock, and before it accepts requests, authenticates or trades. If the file cannot be
written, the pause still takes effect, but a restart would not stay paused. The reply and
the `control.completed` event (`pause_not_recorded`) then say so, and writing is retried. A
run without `--remote-control` does not look at the file. To start unpaused without a
frontend, delete that file while the bot is stopped.

**Start.** A `--remote-control` run that cannot be controlled does not start: it exits with
`remote_control_unavailable` and a reason before authentication, for example
`instance_in_use`, `control_socket_path_too_long` or `control_platform_unsupported`. If
control fails later, trading keeps its current state. Stop the process locally if needed.

### Request and outcome

```python
interface = ManagementInterface(reader, control=ControlClient(reader))
interface.handle({"command": "pause_trading", "environment": "demo",
                  "instance_id": "hma-eurusd", "run_id": "9f2c…",
                  "request_id": secrets.token_hex(16), "source": "my_frontend"})
```

All six fields are required, and a target is never guessed. `run_id` comes from the status
the user saw, so a request never reaches a later run. `data["state"]` is:

| State | Meaning |
| --- | --- |
| `accepted` | Handed to the trading thread, but not confirmed within 15 s. A pause or stop still takes effect at the next safe point. A resume is rejected if it is not taken within 15 s |
| `completed` | The engine performed it. A stop is complete once the run has recorded its end |
| `rejected` | Not performed, as the trading process or its audit events say; `reason` says why |
| `uncertain` | No definite answer, for example the process died or no longer remembers the request. Check the status and Capital.com |

`ok` is true only for `completed`. `data["exposure"]` lists owned and unowned positions,
pending orders and an uncertain outcome as last recorded; `unresolved` means that a manual
reconciliation is needed. The client submits once and never resubmits. It resolves
a lost answer by reading the request's state, or the one `control.completed` or
`control.rejected` event with its full request ID. Without that evidence the result is
`uncertain`. The process never forgets an outstanding request. It remembers the last 64
outcomes and, separately, the last 64 refused submissions.

Reasons: `control_demo_only`, `control_not_configured`, `control_not_enabled`,
`control_unavailable`, `control_platform_unsupported`, `instance_not_found`,
`instance_not_running`, `instance_mismatch`, `run_mismatch`, `instance_stopping`,
`duplicate_request`, `request_expired` (older than 30 s), `out_of_order_request`,
`another_request_in_progress`, `superseded_by_stop`, `already_paused`, `not_paused`,
`orders_pending_confirmation`, `network_recovery_in_progress`, `revalidation_failed`,
`safety_halt`, `not_confirmed_yet`, `control_response_missing`, `run_replaced`,
`unknown_request`, `run_ended`, `process_exited_without_record`.

### Transport and audit

- An owner-only Unix socket (`0600`) in the owner-only runtime directory. There is no
  network listener. Both ends check with `SO_PEERCRED` that the peer runs as the same user.
  Any program of that user can therefore control the bot, as it could with a signal.
- The socket exists only while the run holds its instance lock. A socket left by a crash is
  replaced; anything else at that path is refused.
- One JSON object of at most 4096 bytes per connection, with exactly the expected keys, and
  2 s per connection. A bad client cannot block the trading thread.
- Every well-formed request is logged and recorded as `control.*` events in the bounded
  store (2000 events, 30 days). No Discord ID, broker ID or free text is recorded.
- Needs Linux (including WSL). Elsewhere a `--remote-control` run does not start.

## Extension points

- **Frontends** (Discord, dashboard) call `ManagementInterface.handle` with
  `ControlRequest`/dict and render `ControlResponse.to_dict()`. They must not import
  the execution engine, load broker credentials or submit orders.
- **Control commands.** Add an action to `control.ACTIONS` only under its own issue, and
  perform it in `SinglePositionExecution._control_tick`. Never send an order from a frontend.
- **New events or fields.** Add them to `schema.EVENT_TYPES` with a fixed type. An older
  reader drops the ones it does not know. A new snapshot key must be optional in
  `schema.valid_status` within one schema version. Bump
  `SCHEMA_VERSION` for incompatible snapshot changes and `CONTRACT_VERSION` for
  incompatible request or response changes.
- **Authoritative market status.** A broker market-status read could later replace
  `source=trading_schedule`. It must stay outside the decision path unless an issue
  changes the strategy rules.

## Tests

`tests/test_management.py` runs offline under `tb-check-offline`. It drives the real
engine against the fake DEMO broker. It covers submitted versus confirmed orders,
pending and uncertain orders, halts, shutdown, skipped and failed cycles,
recovery, schedule-based market status, private content and permissions,
retention (also without new events), isolation between instances and environments,
misattribution, stale heartbeats and snapshots whose write failed, crashed writers,
a full queue, failing, hanging and unavailable stores, consistent snapshots for
confirmations between boundaries, malformed requests and stored records, simulated
platforms without POSIX facilities, default, explicit and disabled publishing through
every strategy entry point, conflicting options, and a separate reader process with network and credential access
blocked.

`tests/test_remote_control.py` covers process control with the real engine, the fake DEMO
broker and real sockets: pauses at each point of a cycle, in-flight, pending, overdue and
uncertain orders, reversals, outages, stops, restarts, lost answers, dead processes,
malformed and foreign clients, LIVE refusals, and a client controlling a running engine.

Because strategies publish by default, tests must not reach the user's own store.
`tb-check-offline` creates one private directory per run, points `XDG_STATE_HOME` and the tests'
temporary files to it, and lets tests connect only to control sockets inside it.
Test modules that run strategies also import `tests/isolated_state.py`, which does the
same when a module runs directly.
