# Management status, events and local interface

Issue #37, phase 1. A running strategy can publish a sanitized status snapshot and
structured events to a private local store. Separate local programs read them
through one frontend-independent interface. `tb-manage` is the first such reader,
and the read-only Discord monitor `tb-discord` ([Discord](discord.md), issue #38) is
the second. A dashboard can build on the same interface later, without touching the
execution engine. Remote control and the dashboard are separate issues.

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
tools/manage.py                tb-manage (frontend)
discord_monitor/               tb-discord (read-only Discord frontend); later a dashboard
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

`tb-backtest` and `trading-bot-hma --backtest` refuse all four options and never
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
| `reasons` | `no_status_recorded`, `heartbeat_stale`, `process_not_running`, `order_outcome_uncertain`, `orders_pending_confirmation`, `pending_orders_unknown` (a pending count is not recorded), `trading_halted`, `network_recovery_paused`, `starting`, `unowned_positions_on_instrument`, `position_state_inconsistent` (the recorded position contradicts its ownership count or phase), `boundary_overdue` (no update more than `--max-signal-delay` + 60 s after the expected boundary) |

## Events

Each event has `id` (store order), `run_id`, `seq` (per run, gaps mean drops), `at`,
`type` and `fields`:

| Type | Fields | Emitted when |
| --- | --- | --- |
| `lifecycle.starting` | `read_only` | Before authentication |
| `lifecycle.running` | | The client is verified, before the first wait |
| `lifecycle.stopped` | `reason`, `lifecycle`, `owned_positions`, `pending_orders`, `outcome_uncertain` | Every exit. Reasons include `cycles_complete`, `shutdown_requested`, `interrupted`, halt codes, `TradingUnavailable` codes, `configuration_error`, `live_safety_stop`, `read_only_cycle_failed` and `unexpected_failure` |
| `signal.changed` | `signal`, `previous`, `boundary` | A calculated signal differs from the previous one |
| `cycle.skipped` | `reason`, `boundary` | `stale_boundary`, `stale_after_settle_delay`, `order_confirmation_pending`, `stale_signal`, `signal_unavailable` |
| `cycle.failed` | `boundary` | A cycle failed during wait or evaluation, and the cycle was skipped |
| `order.requested` | `operation` (`open`/`close`), `direction`, `reversal` | The order request is about to be sent: after the freshness and pending-order checks, inside the order's critical section (a pending shutdown was checked). Its outcome is not known yet. A request that fails unexpectedly ends in `trading.halted` (or `lifecycle.stopped`) with `outcome_uncertain=true` |
| `order.not_sent` | `operation`, `direction`, `reason` | A requested order was withdrawn before it was sent: `cycle_expired` (the LIVE gate found the cycle expired during its checks) |
| `order.submitted` | `operation` (`open`/`close`), `direction`, `reversal`, `awaiting` | The broker acknowledged the order (HTTP 200). DEMO: `awaiting=broker_confirmation` |
| `order.confirmed` | `operation`, `direction`, `confirmed_by` | DEMO: `broker_confirmation` once the confirmation and the position list agree. LIVE: `live_gate`, emitted with the submission because the gate confirms and verifies before it returns |
| `trading.halted` | `reason`, `phase`, `outcome_uncertain` | A fail-closed stop (`ExecutionHalted`) |
| `recovery.paused` | `reason`, `phase` (`startup`/`scheduled`) | `NetworkSupervisor` pauses for a transient outage |
| `recovery.resumed` | `phase`, `pending_orders` | Connectivity and broker state were verified again |
| `market.status` | `status` (`open`/`closed`), `source` | Only for strategies with a five-day trading week. `source=trading_schedule` is the configured FX trading week (`TradingApi.is_market_open`), not broker market status |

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
`request_stop`, `pause_trading`,
`resume_trading` and `close_position` are reserved and refused with
`command_not_implemented`. Errors are fixed codes, and `tb-manage` prints them and
exits with status 1.

The interface reads only the local store. It needs no credentials and makes no
broker request or connection to the trading process. `tb-manage` imports no
broker, credential or execution module.

## Extension points

- **Frontends** (Discord, dashboard) call `ManagementInterface.handle` with
  `ControlRequest`/dict and render `ControlResponse.to_dict()`. They must not import
  the execution engine, load broker credentials or submit orders.
- **Local transport.** `ControlRequest.from_dict` and `ControlResponse.to_dict` are
  JSON-safe. A later Unix domain socket server (owner-only, inside the runtime
  directory) can carry them unchanged. Phase 1 needs none because every command is
  answered from the store.
- **Control commands.** Implement a reserved command in the remote-control issue
  through the engine's existing safe points (for example the `GracefulShutdown`
  path for a stop). Never send an order from a frontend.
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

Because strategies publish by default, tests must not reach the user's own store.
`tb-check-offline` points `XDG_STATE_HOME` to a temporary directory for the whole suite.
Test modules that run strategies also import `tests/isolated_state.py`, which does the
same when a module runs directly.
