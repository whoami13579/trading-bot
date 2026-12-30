# Changelog

Notable changes to online trading behavior. Backtest results are unchanged
unless stated.

## Unreleased

### Removed: `trading-bot-*` commands and `scripts/` (issue #51)

- **Backward-incompatible for commands and imports.** The 13 `trading-bot-*` console
  commands and all 17 `scripts/` wrappers and import aliases were removed, without shims.
  They forwarded to code that is unchanged. Common replacements:

| Removed | Use instead |
| --- | --- |
| `trading-bot-NAME` (a strategy), also with `--REAL` | `tb-trade --strategy NAME`, also with `--REAL` |
| `trading-bot-hma --backtest …` | `tb-backtest --strategy hma …` |
| `trading-bot-backtest`, `trading-bot-ping` and the other tools | `tb-backtest`, `tb-ping`, … (same suffix) |
| `uv run scripts/check_offline.py` and other wrappers | `uv run tb-check-offline`, … |
| `from scripts import trading_config`, … | `from trading_bot.config import trading_config`, … |

- The [migration tables](docs/cli.md#removed-commands-and-imports) list every command and
  import. Run `uv sync --locked` after updating (with `--extra discord` if you use
  `tb-discord`), and update your own aliases, service files and schedulers.
- `tb-*` commands, strategies, defaults, options, safety gates, LIVE limits, remote control
  and backtest results are unchanged. `test.py` and
  `python -m trading_bot.tools.history_probe` remain.

### Added: opt-in pause, resume and stop of DEMO bots (issue #39)

- New `--remote-control` for DEMO trading runs, off by default. It accepts pause, resume and
  stop requests from the same user's local programs over an owner-only Unix socket. It is
  refused with `--REAL`, `--read-only` and `--no-management`. LIVE cannot be controlled.
- **Pause and stop do not close positions, and no strategy exit runs meanwhile.** A pause
  blocks new signals and orders while sent orders stay tracked. A resume first verifies the
  session, pending orders and broker positions, then uses the next future boundary. A stop is
  the existing graceful shutdown.
- A paused instance stays paused after a network outage and after a restart with
  `--remote-control`.
- A `--remote-control` run that cannot be controlled exits before authentication.
- `tb-discord` offers `/pause`, `/resume` and `/stop` once `DISCORD_CONTROL_USER_IDS` is set.
  They work only in the bot-control channel, each with a single-use, 30-second confirmation.
  Without that setting the monitor stays read-only.
- The management contract implements `pause_trading`, `resume_trading` and `request_stop`.
  Without a full target they now answer `invalid_request` instead of
  `command_not_implemented`. `close_position` stays refused.
- Runs without `--remote-control` trade, shut down and publish exactly as before. See
  [process control](docs/management.md#process-control).

### Changed: `tb-trade` runs HMA on DEMO by default (issue #36)

- **`uv run tb-trade` with no arguments now starts an order-capable DEMO strategy.** It
  previously exited with an error. It is the same as `tb-trade --strategy hma`, with
  HMA's existing defaults (`MINUTE_30`, HMA 16). Options without `--strategy` go to HMA:
  `tb-trade --time-frame MINUTE_5`, or `tb-trade --read-only --cycles 1` for
  diagnostics without orders.
- LIVE still requires an explicit strategy: `tb-trade --REAL` and `--real` without
  `--strategy` are refused before any strategy or broker code loads. LIVE gates are
  unchanged.
- `tb-trade --help` and `--list-strategies` stay offline. Explicit strategies, the
  `trading-bot-*` commands and `tb-backtest` are unchanged.

### Changed: management publishing is on by default (issue #43)

- Every online strategy run (`tb-trade` and the `trading-bot-*` commands; DEMO, LIVE
  and `--read-only`) now publishes its sanitized status and events to the private
  local store, as `--management` did. `tb-manage` and a separately running
  `tb-discord` see it without extra options. Discord stays optional.
- New `--no-management` records nothing for that run. It is refused with
  `--management`, `--management-dir` or `--instance-id`. Existing `--management`
  commands are unchanged.
- Concurrent runs of one strategy, symbol and environment share the default instance
  ID: the second trades but is not monitored, with a warning. Give each its own
  `--instance-id`.
- `--read-only` runs publish under their own default instance ID, such as
  `hma-eurusd-readonly`, so a diagnostic never replaces the status or events of a
  trading run. An explicit `--instance-id` is used unchanged.
- Trading decisions, orders, LIVE gates and shutdown are unchanged. Backtests keep no
  store. See [management](docs/management.md).

### Added: optional read-only Discord monitor `tb-discord` (issue #38)

- `tb-discord` is an independent process for a private Discord server, installed
  with the optional `discord` extra (`uv sync --locked --extra discord`). It reads
  the management store of strategies run with `--management` and has no broker
  access, broker credentials or command that changes anything.
- Seven guild-scoped slash commands: `/status`, `/strategy`, `/signal`,
  `/positions`, `/market`, `/orders` and `/logs`. Each reply is ephemeral and names
  the environment, `[DEMO]` or `[LIVE]`. It shows when the data was recorded and
  whether it is current, stale, stopped or unknown.
- Notifications go to configurable channels (bot-status, trade-signals, orders,
  positions, market-status, errors, system-logs, bot-control). Unset channels fall
  back to bot-status. Repeated warnings are throttled into summaries. Sending is
  paced per channel and respects rate limits. Discord downtime queues a bounded
  number of notifications. A reconnection or restart replays no history.
- Every interaction is authorized against the configured guild, the allowlisted
  channels and the allowlisted user IDs, deny by default. DMs and other servers are
  refused. The bot uses no gateway intents and no Administrator permission.
- Configuration lives in the private, Git-ignored `.env.discord`, separate from the
  Capital.com `.env`. `.env.discord.example` is the tracked placeholder template.
- New management events `order.requested` (an order is about to be sent) and
  `order.not_sent` (the LIVE gate withdrew it). Requested, submitted, confirmed and
  uncertain outcomes can therefore be told apart. Trading decisions and orders are
  unchanged.
- Notification channels are verified to belong to the configured server before
  anything is sent. Notifications being sent are reserved in the bounded queue,
  backoff saturates at 60 s, persistent store read failures are reported, and
  `/market` shows only the current run's market status as current.
- `tb-check-environment` accepts uninstalled optional extras and reports their
  state. CI installs all extras. See [Discord monitoring](docs/discord.md).
- The management store now creates a new database atomically, so a reader never
  sees one without its tables (a `store_read_failed` race at writer start).
- Management readers, including `tb-manage`, validate stored records and report a
  malformed one as `store_record_invalid` instead of raising. In `tb-discord` it
  affects only its own instance. Events recorded while the first store listing fails
  are delivered afterwards, with a notice when some may be missing.
- A status snapshot with a missing key is malformed, and an unknown pending order count
  makes the position unknown (`pending_orders_unknown`) instead of counting as zero.
  Readers return only allowlisted event fields, and `tb-discord` shows an unrecognized
  event type without its name or content.

### Added: optional management status, events and `tb-manage` (issue #37)

- All five trading strategies accept `--management`, `--management-dir DIR` and
  `--instance-id ID`. The bot then publishes a versioned, sanitized status snapshot
  and structured events to a private local SQLite store, by default
  `~/.local/state/trading-bot/management`. Events cover lifecycle, signal changes,
  submitted versus confirmed orders, skipped and failed cycles, halts, network
  recovery and schedule-based market status.
- `tb-manage list|status|events` reads that store through a typed,
  frontend-independent interface. It needs no credentials and makes no broker
  request. Status is assessed when read: a stale heartbeat or a stopped process
  makes the state `stale` and the position `unknown`, as does a recorded position
  that contradicts its ownership count.
- One writer per instance and environment, owner-only files and Git-ignored
  `/.runtime/`. Retention is bounded (2000 events, 30 days). Deal IDs, references,
  account data and exception text are never stored.
- Off by default (on since issue #43). Publishing is non-blocking and bounded. A storage failure only
  disables publishing; trading is unchanged. See [management](docs/management.md).

### Added: opt-in candle settle delay (issue #17)

- All five trading strategies accept `--candle-settle-delay S` and
  `--hourly-candle-settle-delay S`. A decision then reads its candles, positions
  and session S seconds after the boundary, once Capital.com has published the
  final values of the candle that has just completed. The hourly value replaces
  the ordinary one for the strategy's `HOUR` or longer candles, also when smaller
  or 0. A decision reads every input once, after the longest delay one of its
  completing candles needs.
- While waiting, acknowledged DEMO orders are still polled against their own
  confirmation deadline and the session keepalive still runs.
- Off by default. Without the options, timing and behavior are unchanged.
- The boundary does not move. `--max-signal-delay` still counts from it, a cycle
  that becomes stale while waiting reads and sends nothing, and settings that
  would leave every decision stale are refused before authentication.
- Candidate values from the issue #17 research are 30 and 75. They are not yet
  confirmed by a fresh DEMO run. With them, sma and moving-average use the open
  of the minute that has just started. See
  [candle settle delay](docs/shared-execution.md#candle-settle-delay-issue-17).

### Added: synthetic `HOUR_2` candles (issue #25)

- Online HMA, EMA-HMA and multiple-HMA can use two-hour candles made from two
  completed, aligned Capital.com `HOUR` candles. Choose a minute-based schedule
  for two-hour primary or trigger inputs.
- Backtesting accepts `HOUR_2` from provider history and verified snapshots, and
  as the multiple-HMA long-term input. Incomplete pairs are excluded, including
  at market closures. With an `HOUR_2` signal, multiple-HMA backtests build the
  long-term candles from the underlying `HOUR` candles.
- Online `HOUR_2` windows are limited to 486 completed candles (HMA period 162),
  which one 1,000-row request can supply in every season. See
  [two-hour CLI options](docs/cli.md#synthetic-two-hour-candles).

### Added: colored trading output and `--no-color` (issue #27)

- On an interactive terminal, all five trading strategies color signals, order
  events, warnings, errors and recovery, with and without `--verbose`. The text,
  the messages shown and the trading behavior are unchanged.
- stdout and stderr are checked separately. Redirected output, `--no-color` and a
  non-empty `NO_COLOR` give plain text.
- Log records and an application's own logging handlers stay plain. See
  [terminal colors](docs/cli.md#terminal-colors).

### Changed: concise trading terminal output and shared `--verbose` (issue #22)

- All five trading strategies report their configured indicator periods and
  timeframes, each calculated signal and the next scheduled time.
- `--verbose` adds execution time, candle selection, indicator values,
  verified position, target, decision and wait duration through `tb-trade`
  and the existing strategy commands.
- Submission, broker confirmation and closure have distinct messages.
  Warnings, skipped cycles, recovery and uncertainty remain visible in
  both modes. See [terminal output](docs/cli.md#terminal-output).

### Changed: `test.py` is a DEMO-only BUY order test with automatic diagnosis (issue #20)

**Backward-incompatible for `test.py`.** `uv run test.py` now places one BUY 100
EURUSD market order on Capital.com **DEMO**, confirms its execution, verifies the
resulting position by its `dealId`, and leaves that position open. Before, it
submitted a SELL and did not check whether it was executed.

- DEMO is enforced: the client is built for DEMO only, and `DemoTransport` refuses
  every other host, allows exactly one order with the fixed payload and blocks
  every close or other trade change.
- Removed options: `--REAL`, `--real`, `--symbol`, `--size`, `--account`,
  `--max-margin`, `--max-exposure`, `--max-charges`, `--max-loss`, `--max-orders`,
  `--stop-distance` and `--fee-profile`. Only `--help` remains; other arguments
  exit with code 1 before `.env` is read.
- Before ordering, it verifies the active DEMO account and the EURUSD market, and
  refuses to run while any EURUSD position or working order exists, or while any
  position or working order cannot be read with a valid instrument and deal ID.
- Results: `SUCCESS` (exit 0), `FAILED` (exit 1, confirmed failure) or `UNKNOWN`
  (exit 2, the order may have been executed: check the DEMO account before running
  it again). It never resubmits or closes anything.
- Failures are explained automatically from the evidence received, by the new
  `trading_bot.tools.order_diagnostics`, which makes no requests.

Strategies, `tb-*` and `trading-bot-*` commands, LIVE behavior, risk limits and
backtesting are unchanged. See the
[DEMO order test guide](docs/integration-testing.md#demo-order-test-testpy).

### Removed: legacy root-level compatibility modules (issue #18)

**Backward-incompatible for the removed files.** The 14 root-level compatibility
modules were deleted: `TradingApi.py`, `colors.py`, `ema_hma.py`, `hma.py`,
`indicators.py`, `main.py`, `multiple_hma.py`, `ping_service.py`, `scheduler.py`,
`sma.py`, `test_api_key.py`, `test_live_api.py`, `test_strategy.py` and
`tradingPosition.py`. Running them (`uv run hma.py`) or importing them
(`from TradingApi import TradingApi`, `import indicators`) is no longer supported.
They contained no implementation; use the supported commands and `trading_bot.*`
imports, which run the same code with the same arguments and defaults:

| Removed command | Supported replacement |
| --- | --- |
| `uv run main.py` | `uv run tb-trade --strategy moving-average` |
| `uv run sma.py` | `uv run tb-trade --strategy sma` |
| `uv run hma.py` | `uv run tb-trade --strategy hma` |
| `uv run ema_hma.py` | `uv run tb-trade --strategy ema-hma` |
| `uv run multiple_hma.py` | `uv run tb-trade --strategy multiple-hma` |
| `uv run hma.py --backtest` | `uv run tb-backtest --strategy hma` |
| `uv run ping_service.py` | `uv run tb-ping` |
| `uv run test_api_key.py` | `uv run tb-demo-roundtrip` |
| `uv run test_live_api.py` | `uv run tb-live-preflight` |
| `uv run test_strategy.py` | `uv run python -m trading_bot.tools.history_probe` |

Imports: `from trading_bot.api.client import TradingApi`,
`from trading_bot.strategies import indicators`,
`from trading_bot.strategies.sma import calculate_sma`, and so on (see the
[migration table](docs/cli.md#removed-root-level-modules)).

`test.py` remains in the repository root, byte-for-byte unchanged. Every `tb-*` and
`trading-bot-*` command and every `scripts/` wrapper is unchanged. Trading
algorithms, strategy defaults, safety mechanisms, LIVE risk limits and backtesting
behavior are unchanged. The source distribution now also contains the compressed
backtest regression fixture.

### Changed: ema-hma and multiple-hma decide on completed candles (issue #11)

**Online behavior change.** Capital.com returns a price history that normally ends
with the candle that has just started forming (its close is its first quote). The
online ema-hma and multiple-hma used that candle; multiple-hma's 4H vote also used
the 4H candle still in progress. Both now use only candles completed by the cycle
boundary, through the `completed_closes` selection HMA already uses:

- **ema-hma**: one read of 201 candles at each 5-minute boundary (was two reads, of
  200 and 48); the EMA 200/20 trend and the HMA16 trigger come from the newest 200
  and 48 completed closes of that one series;
- **multiple-hma**: the vote uses the newest 210 4H candles completed by the
  boundary (read 211), and the trigger the newest 60 completed 30-minute candles
  (read 61). A 4H candle is used from the boundary at which it completes, and the
  same candle is reused at every 30-minute boundary until the next one completes:
  at 10:30 UTC the newest is 04:00–08:00; 08:00–12:00 is first used at 12:00;
- the cycle is **skipped** (no decision, no order; an open position is kept) when
  the candle expected for the boundary is missing (delayed publication, market
  closed), the data is malformed, duplicated or unordered, or fewer candles than
  the window have completed. A missing candle is never read as a flat signal;
- multiple-hma therefore makes no decision after the weekend reopening until the
  first 4H candle of the new session completes (Sunday 22:30–23:30 UTC in winter);
- `--long_term` must be a candle timeframe up to `DAY` and a whole multiple of
  `--short_term`. `WEEK` is refused before login.

Signal rules, indicator formulas, periods, default timeframes and sizing are
unchanged, and hma is unchanged. Online and backtest signals are now identical for
the same completed candles. Backtest results are unchanged (byte-identical
trades, fills and equity); the ema-hma report no longer carries the forming-candle
warning, and the multiple-hma warning now describes its remaining difference
(broker 4H candles, weekend reopening). Validation:
[completed-candle validation report](docs/completed-candle-validation-report.md).

Review corrections (same issue):

- **Strict candle alignment.** Every candle in the ema-hma and multiple-hma windows
  must start on its UTC timeframe grid, and the newest must be exactly the
  expected one (for MINUTE_30 at 10:30: 10:00–10:30). A misaligned candle (for
  example 09:45–10:15) skips the cycle (`misaligned_candle_data`) instead of being
  used. Gaps between aligned candles (weekends, holidays) are allowed. hma's
  selection is unchanged.
- **History limit checked before login (narrower online range).** A Capital.com
  price request returns at most 1,000 candles and one extra candle is read, so
  ema-hma needs max(`--long_period`, 3 × `--hma_period`) ≤ 999 and multiple-hma
  `--hma_period` ≤ 333. Larger values, and invalid periods (the backtest's rules;
  an explicit `0` no longer silently means the default), exit with a CLI error
  before any credential or broker request. Previously ema-hma `--long_period 1000`
  started and then failed at every cycle. Defaults and `tb-backtest` are
  unchanged.
- **multiple-hma timeframes.** Online still accepts `--long_term` equal to
  `--short_term`; the backtester needs at least twice, so such configurations
  cannot be backtested and signal equivalence applies only to configurations both
  support. Now documented and tested.

### Changed: moving-average and sma reverse with a confirmed close (issue #10)

**Online behavior change.** On a signal change, moving-average and sma no longer
stop trading (`reversal_requires_confirmed_close`, PR #14). They now stop and
reverse:

1. close the owned position by its deal ID;
2. wait for the broker to confirm it `FULLY_CLOSED` and the position list to no
   longer show it, while the signal is still valid (`--max-signal-delay`);
3. recheck positions, ownership, unowned positions, shutdown, session and account
   and, in LIVE, the `--max-orders` opening budget;
4. open the opposite side, which is confirmed and recorded as owned like any entry.

The online positions now match the backtests' direction after each completed
transition (+100, −100, +100, −100 for size 100). They are never long/flat.
Netting and hedging accounts receive identical requests. No opposite market order
is ever sent over an open position.

What can still differ from the backtest (and is stated in each report):

- the two legs fill as separate market orders, at their own prices;
- if the closure is not confirmed while the signal is valid, that signal opens
  nothing and the run is flat until the next fresh decision;
- LIVE: a reversal uses one opening order. With the default `--max-orders 1`, the
  first LIVE reversal closes the position and the run stops flat
  (`reversal_entry_not_permitted`). Every other LIVE limit still applies to the
  opposite entry. No default was changed.

A partial closure, a rejected or inconsistent confirmation, or an uncertain
order outcome stops trading for manual reconciliation (existing policies). hma,
ema-hma and multiple-hma are unchanged: they declare the default
`REFUSE_REVERSAL` policy.

**LIVE closure confirmation matches DEMO (PR #15 review).** The LIVE gate
previously accepted a reversal close once the confirmation was `ACCEPTED` for its
reference and the deal was no longer listed; it did not read `affectedDeals`.
A reversal close now asks the gate (`closePosition(dealId,
require_full_close=True)`) for the DEMO rule as well: exactly the owned deal,
`FULLY_CLOSED`. Otherwise the gate stops (`live_close_not_fully_closed`) before
the opposite entry, with the journal still pending and owning the deal. Both
paths share one predicate (`network_recovery.fully_closed`). Ordinary closes
(FLAT, and every other strategy) are unchanged in DEMO and LIVE. Verified offline
only, with the real gate and a mocked broker; no LIVE request was made.

Details: [shared execution](docs/shared-execution.md#stop-and-reverse-issue-10),
[validation report](docs/reversal-validation-report.md).
