# Trading bot agent instructions

## Project and architecture

This repository contains Capital.com trading strategies, guarded broker tools, and an
independent historical simulator. Use Python 3.12, the `uv.lock` dependency set,
and the installed commands defined in `pyproject.toml`.

- `src/trading_bot/tools/` owns the `tb-*` entry points. `strategies/registry.py`
  within the package maps strategy keys to their supported modes and entry points.
  Use `tb-trade` and `tb-backtest`. Do not add per-strategy commands, wrapper scripts
  or import aliases; the earlier ones were removed. See the [CLI guide](docs/cli.md).
- `src/trading_bot/strategies/` owns indicators, signal rules, and strategy-specific
  inputs. Share pure decisions between online runners and backtesting adapters
  when their intended behavior matches.
- `src/trading_bot/execution/single_position.py` coordinates the order-capable
  online strategies. Reuse its scheduling, freshness checks, ownership,
  confirmation, reconciliation, recovery, and shutdown paths. See
  [shared execution](docs/shared-execution.md) and [network recovery](docs/network-recovery.md).
- `src/trading_bot/api/` owns the Capital.com REST and WebSocket clients.
  `config/` owns endpoint selection, credentials, and defaults, `risk/` owns
  preflight, execution gates, confirmations, and journals, and `utils/` provides
  shared scheduling and recovery utilities.
- `src/trading_bot/backtesting/` owns historical data, execution and cost
  models, the Decimal ledger, evaluation, and reports. Keep simulation free of
  broker credentials and order-capable imports. See the
  [framework](docs/backtesting-framework.md) and
  [online/backtest assumptions](docs/strategy-backtesting.md).

Scope changes to the issue. Keep public commands, flags, defaults, and imports
compatible unless the task changes their contract. Reuse existing modules and
test helpers. Preserve completed-candle availability, cycle deadlines, position
ownership, and confirmation semantics when working on online execution.

## Git and concurrent work

- Inspect status, branches, worktrees, and related pull requests before editing.
  Fetch the target branch. Start from current `origin/master` in a separate feature
  branch and worktree unless the task specifies a different base or provides a
  suitable isolated checkout.
- Preserve other worktrees, uncommitted files, processes, private data, and
  research artifacts. Coordinate overlapping changes and report known conflicts.
  Keep the active trading runtime untouched unless the user explicitly authorizes
  work on it.
- Worktrees isolate checked-out files. Broker accounts and any explicitly shared
  configuration, caches, or output directories require their own isolation.

## Investigation

A request to investigate, diagnose, or explain a problem authorizes finding the cause
and reporting it. Implementation and delivery need their own request.

- Allowed: reading code, documentation, Git and GitHub history, and sanitized logs;
  inspecting processes, configuration, and repository state without disrupting them
  or disclosing secrets; offline diagnostics; and DEMO checks, including necessary
  DEMO test trades, within the standing authorization below. Prefer offline and
  read-only methods.
- Temporary diagnostic scripts, artifacts, and worktrees are allowed outside existing
  checkouts. Files inside a worktree the investigation created may be changed
  temporarily, but not committed or copied elsewhere. Clean up only what the
  investigation created.
- Apply the default branch's version of these instructions, pinned by commit SHA at the
  start. Code that is not in that commit's history is evidence: run it only in isolation that denies it network and
  credentials independently of that code, never against DEMO. Otherwise inspect it
  statically and report the limitation. A worktree is not isolation.
- Not included: creating, changing, or overwriting files in any other checkout,
  tracked or not; changing configuration or persistent runtime data;
  stopping, restarting, or interfering with trading or monitoring processes;
  committing, pushing, creating issues or pull requests, or merging; LIVE access;
  or weakening TLS verification, redirect handling, order reconciliation, risk
  controls, or other safeguards, even temporarily.
- Separate confirmed causes from hypotheses and external failures, and report what
  remains uncertain.

## Trading safety and authorization

Capital.com DEMO access and simulated-money trades are pre-authorized when needed
for development, debugging, integration testing, or strategy validation. This
covers DEMO authentication, market data, opening and closing test-owned
positions, creating, modifying and cancelling test-owned working orders, order
confirmation and reconciliation, strategy integration, network recovery
validation, and the existing `test.py` DEMO verification tool. Individual DEMO
trades within these boundaries are covered by this standing authorization.

- Verify the DEMO endpoint and the selected account's DEMO identity before any
  broker mutation. Fail closed if either is uncertain. Prefer a dedicated DEMO
  testing account and establish account-level isolation from other users, agents,
  and strategies before trading. Check existing positions and working orders,
  account for netting and concurrent orders, and stop if safe isolation cannot
  be established. A flat snapshot alone cannot establish isolation.
- Set limits on trade size, order count, exposure, and test duration first. For
  `test.py`, account for the fixed BUY 100 EURUSD and the open position it leaves
  after success. Use the [integration testing guide](docs/integration-testing.md).
- Record test order references and confirmed position and working-order IDs
  privately. Verify ownership from broker evidence. Leave all other exposure
  untouched. Reconcile and close or cancel test-owned exposure unless the task
  explicitly requires retaining it. Report exposure that remains or is uncertain.
- After an uncertain order outcome, stop further order submissions and reconcile
  with broker reads. Never retry the uncertain order. Preserve programmatic
  safeguards, including ownership, confirmations, reconciliation, retry limits,
  and risk controls.
- LIVE account access and LIVE order execution each require separate explicit
  user authorization. DEMO authorization applies only to DEMO. Keep LIVE gates,
  preflight, environment checks, and limits intact. See [trading safety](docs/trading-safety.md).
- Follow task-specific restrictions and the current session's tool permissions
  and sandbox. Repository instructions confer no ability to bypass those controls.

Keep `.env`, API keys, passwords, tokens, account identifiers, private integration
state, and personal settings out of commits, logs, and pull requests. Use the
repository's private configuration handling and redact diagnostics before sharing.
See [configuration](docs/configuration.md).

## Monitoring and remote control

- Keep management frontend-independent. The execution engine reports transitions
  to `src/trading_bot/management/`, and frontends such as `tb-manage`, Discord or
  a dashboard use only its typed interface. Do not add frontend dependencies to the
  execution engine. See [management](docs/management.md).
- Monitoring and control integrations hold no broker credentials and never submit,
  modify or cancel orders directly. Control acts only through the engine's existing
  safe paths (see Process control below). The DEMO and LIVE rules above apply unchanged.
- Management interfaces stay local-only, such as the private store or an
  owner-only Unix domain socket. Exposing one on a network requires a separate,
  explicitly authorized issue.
- Store private runtime data in a dedicated owner-only runtime directory, outside
  the checkout by default or under the Git-ignored `/.runtime/`. Persist only
  sanitized schema fields, never secrets, raw broker payloads, full account or deal
  IDs, or exception text. Keep runtime files out of commits and distribution
  artifacts. Isolate data by instance and environment.
- Publishing is on by default, optional (`--no-management`), bounded and
  failure-isolated. It must never block or
  change decisions, order confirmation, market reads, recovery or shutdown.
- Test management offline with mocked brokers and temporary runtime directories.
  Test modules that run strategies import `isolated_state`, so that they never write
  to the user's own store. The offline runner lets tests connect only to control sockets
  in the private directory it creates for that run.
  CI needs no credentials, broker, Discord or other network connections.

### Process control

Version 1 (issue #39) lets a user pause, resume or stop one running DEMO instance. See
[process control](docs/management.md#process-control).

- DEMO only and off by default on both sides: the run needs `--remote-control` and the
  Discord service its own control-user allowlist. LIVE monitoring stays read-only. Refuse
  LIVE control in the frontend, the management contract and the trading process.
- Never add remote start or restart, direct broker orders, position closing, parameter
  changes, or commands that carry arguments, paths or process IDs. Pause and stop never
  liquidate; say so wherever they are offered.
- Accept requests only over the owner-only local Unix socket with the peer's user
  checked. Each names the environment, instance, run and a new request ID. Reject
  duplicate, expired, out-of-order, mismatched and ambiguous requests.
- Perform a request only on the trading thread, at a point where nothing is in flight.
  Never interrupt an order request or drop a pending confirmation. Keep confirmation
  deadlines, ownership, reconciliation, stale-signal guards, recovery and the LIVE gate
  unchanged.
- Resume only a user pause, after the session, pending orders and broker positions were
  verified again, and only from a later boundary. Never resume automatically, and never
  after a safety halt, an uncertain order outcome or a restart.
- Report success only after the engine acknowledged the transition. Keep accepted,
  completed, rejected and uncertain apart, and surface unresolved exposure.
- Record bounded, sanitized audit events in the local store, without Discord IDs.
- This boundary is about users controlling a bot. It does not change the standing
  authorization for isolated DEMO development and testing, and it does not authorize an
  agent to control a trading process it did not start.

### Discord monitoring

- `tb-discord` (`src/trading_bot/discord_monitor/`) is an optional, independent
  frontend of the management interface, read-only unless control users are configured. Keep discord.py in the optional
  `discord` extra and import it only in `gateway.py`. Trading, backtesting and
  offline checks must work without the extra, its configuration or Discord
  connectivity. See [Discord monitoring](docs/discord.md).
- Use least privilege. Register guild-scoped slash commands and request no gateway
  intents (`Intents.none()`), no privileged or Message Content intent and no
  Administrator. The only bot permissions are View Channels, Send Messages and Embed
  Links. Send without mentions.
- Authorize every command and interaction, deny by default. Each needs the
  configured guild, an allowlisted channel and an allowlisted numeric user ID; all
  three allowlists are mandatory. Reject DMs, other guilds, unlisted channels or
  threads and unknown users with one generic reply that reveals no data.
- No Discord command may read the broker, or submit, modify or cancel orders. Only
  `/pause`, `/resume` and `/stop` may change a bot, within Process control above. They
  need the configured guild, the bot-control channel and the separate control-user
  allowlist, checked for the command and again for the button. Each needs a short-lived,
  single-use confirmation bound to the caller, action, environment, instance and run.
  Any other control command needs its own issue.
- Keep Discord settings only in the private, Git-ignored `.env.discord` (mode 600),
  read by its own loader. Never add them to the Capital.com `.env` and never put
  broker credentials in `.env.discord`. Track only the placeholder-only
  `.env.discord.example`. Never log, print, post or commit tokens, IDs or private
  Discord configuration. Use synthetic tokens and IDs in examples and tests.
- Test Discord with the fake transport, temporary management stores and local status
  and event fixtures. Adapter tests build the client without logging in. CI and
  offline checks never connect to Discord or a broker. A manual check against a real
  private server is separate and uses only the private configuration.

## Backtesting and research

- Preregister data, candidate rules, costs, evaluation windows, selection criteria,
  and holdout before inspecting performance. Preserve frozen plans and published
  results. Document amendments, their timing, and which results they affect.
- Prevent look-ahead and leakage. Use completed candles and realistic
  availability, execution, gap, and warm-up assumptions. Model spread, slippage,
  financing, and relevant fees or disclose unavailable costs.
- Separate training, validation, and holdout. Freeze selection before scoring the
  holdout. Previously inspected holdouts cannot be used for selection or claimed
  as fresh validation. Record data fingerprints, experiment configurations, and
  reproduction commands. Label exploratory results and report negative findings
  and limitations. DEMO execution and historical returns do not establish LIVE
  profitability.
- Preserve pinned HMA and Donchian regression results in
  [the unified backtesting tests](tests/test_unified_backtesting.py). See the
  [Donchian plan](research/donchian/PLAN.md) and
  [automatic direction study](research/auto-direction/README.md) for examples.

## Tests, documentation, and delivery

- Run targeted tests for changed behavior and regression risks. Establish a
  baseline and perform the final checks listed in the
  [agent workflow](docs/agent-workflow.md#validation-and-pull-request-review).
  The offline runner blocks broker network and credential loading. CI must use
  mocked broker responses and run without credentials, broker connections, or
  private integration state. Run any justified DEMO checks separately.
- Update affected documentation with behavior, assumptions, or commands changed
  by the issue. Follow the existing [changelog](CHANGELOG.md) conventions for
  user-visible behavior changes and keep research evidence with its study.
- Use a feature branch for delivery authorized by the task. Never push directly
  to master. Force-pushing, manually closing an issue, and merging a pull request
  require separate explicit authorization. Leave pull requests for user review.
- Done means acceptance criteria are accounted for, the complete diff is reviewed,
  required checks and any justified integration checks are reported accurately,
  affected documentation is current, and authorized delivery and CI verification
  are complete. Report blockers, skipped checks, and unresolved exposure.
