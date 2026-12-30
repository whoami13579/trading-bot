# Structural refactor review

> This document records each refactor as it was when made. `scripts/`, the
> `trading-bot-*` commands and the root modules named below have since been removed: see
> [Issue #18](#issue-18-removal-of-the-legacy-root-level-modules),
> [Issue #51](#issue-51-removal-of-scripts-and-the-trading-bot--commands) and the
> [migration tables](cli.md#removed-commands-and-imports).

## Scope and baseline

Implemented locally on branch `master`, starting from a clean working tree at
`ce720a8995a1819a2d63dc7423f576dd2fc846a4`. No existing uncommitted work was
present. The private prior audit was reviewed as context; its private reports and
integration state were not migrated or published. No files were deleted.

`test.py` remains at its original path with its bytes unchanged. `.env` and all
previous private integration-state files are protected by before/after hashes.
The existing DEMO-default, explicit LIVE selection, endpoint/account checks,
order limits, stops, cost checks, journals, uncertain-outcome stops, position
ownership checks, reconciliation and network-error behavior were retained.
No trading accounts were contacted and no actual requests/orders were submitted.

## Complete public source tree

This includes every tracked/nonignored project file, including compatibility
modules. Ignored `.env`, `.demo-integration/`, `.live-integration/`, local reports,
`.venv/`, Python caches, `src/trading_bot.egg-info/`, `build/` and `dist/` remain
local and are intentionally not expanded here.

```text
trading-bot/
├── docs/
│   ├── configuration.md
│   ├── integration-testing.md
│   ├── refactoring.md
│   ├── setup.md
│   └── trading-safety.md
├── scripts/
│   ├── backtest.py
│   ├── check_environment.py
│   ├── check_offline.py
│   ├── demo_readonly.py
│   ├── demo_roundtrip.py
│   ├── diagnose_demo_auth.py
│   ├── integration_roundtrip.py
│   ├── live_execution.py
│   ├── live_preflight.py
│   ├── live_risk.py
│   ├── network_errors.py
│   ├── ping_service.py
│   ├── strategy_costs.py
│   ├── strategy_defaults.py
│   ├── test_offline.py
│   ├── trade_reconciliation.py
│   └── trading_config.py
├── src/
│   └── trading_bot/
│       ├── api/
│       │   ├── __init__.py
│       │   ├── auth_diagnostics.py
│       │   ├── client.py
│       │   ├── demo_transport.py
│       │   ├── models.py
│       │   └── network_errors.py
│       ├── config/
│       │   ├── __init__.py
│       │   ├── paths.py
│       │   ├── strategy_defaults.py
│       │   └── trading_config.py
│       ├── risk/
│       │   ├── __init__.py
│       │   ├── confirmations.py
│       │   ├── journal.py
│       │   ├── legacy_demo.py
│       │   ├── live_execution.py
│       │   ├── live_risk.py
│       │   ├── strategy_costs.py
│       │   └── trade_reconciliation.py
│       ├── strategies/
│       │   ├── __init__.py
│       │   ├── backtest.py
│       │   ├── ema_hma.py
│       │   ├── hma.py
│       │   ├── indicators.py
│       │   ├── moving_average.py
│       │   ├── multiple_hma.py
│       │   └── sma.py
│       ├── tools/
│       │   ├── __init__.py
│       │   ├── backtest.py
│       │   ├── check_environment.py
│       │   ├── check_offline.py
│       │   ├── demo_readonly.py
│       │   ├── demo_roundtrip.py
│       │   ├── diagnose_demo_auth.py
│       │   ├── live_preflight.py
│       │   ├── ping_service.py
│       │   └── roundtrip.py
│       ├── utils/
│       │   ├── __init__.py
│       │   ├── colors.py
│       │   ├── files.py
│       │   └── scheduler.py
│       └── __init__.py
├── tests/
│   ├── fixtures/
│   │   └── eurusd_ecb_daily.json
│   ├── reference_indicators.py
│   ├── test_auth_diagnostics.py
│   ├── test_backtest.py
│   ├── test_buy_sell_integration.py
│   ├── test_demo_safety.py
│   ├── test_historical_signals.py
│   ├── test_independent_auth.py
│   ├── test_indicators.py
│   ├── test_live_integration.py
│   ├── test_network_failures.py
│   ├── test_package_layout.py
│   ├── test_reconciliation.py
│   ├── test_sessions.py
│   ├── test_shared_config.py
│   ├── test_strategy_environments.py
│   └── test_trade_integration.py
├── .env.example
├── .gitignore
├── .python-version
├── MANIFEST.in
├── README.md
├── TradingApi.py
├── colors.py
├── ema_hma.py
├── hma.py
├── indicators.py
├── live_fee_profile.example.json
├── main.py
├── multiple_hma.py
├── ping_service.py
├── pyproject.toml
├── scheduler.py
├── sma.py
├── test.py
├── test_api_key.py
├── test_live_api.py
├── test_strategy.py
├── tradingPosition.py
└── uv.lock
```

## Implementation relocations and retained legacy paths

> The root-level aliases and wrappers listed below were later removed in issue #18;
> see [Issue #18](#issue-18-removal-of-the-legacy-root-level-modules). This section
> records the state at the time of the refactor.

`git mv` was used for the implementations. Each old path was recreated as a
lightweight alias/wrapper; hence the final unstaged Git view shows modifications
to old files and new package files rather than deleted legacy paths. The index
was returned to its initial clean state without changing working-tree files.

| Original path | Canonical implementation | Retained original path |
| --- | --- | --- |
| `TradingApi.py` | `src/trading_bot/api/client.py` | Import alias |
| `colors.py` | `src/trading_bot/utils/colors.py` | Import alias |
| `ema_hma.py` | `src/trading_bot/strategies/ema_hma.py` | Import alias and CLI wrapper |
| `hma.py` | `src/trading_bot/strategies/hma.py` | Import alias and CLI wrapper |
| `indicators.py` | `src/trading_bot/strategies/indicators.py` | Import alias |
| `main.py` | `src/trading_bot/strategies/moving_average.py` | Import alias and CLI wrapper |
| `multiple_hma.py` | `src/trading_bot/strategies/multiple_hma.py` | Import alias and CLI wrapper |
| `ping_service.py` | `src/trading_bot/tools/ping_service.py` | Import alias and CLI wrapper |
| `scheduler.py` | `src/trading_bot/utils/scheduler.py` | Import alias |
| `scripts/check_environment.py` | `src/trading_bot/tools/check_environment.py` | Import alias and CLI wrapper |
| `scripts/demo_readonly.py` | `src/trading_bot/tools/demo_readonly.py` | Import alias and CLI wrapper |
| `scripts/diagnose_demo_auth.py` | `src/trading_bot/tools/diagnose_demo_auth.py` | Import alias and CLI wrapper |
| `scripts/integration_roundtrip.py` | `src/trading_bot/tools/roundtrip.py` | Import alias |
| `scripts/live_execution.py` | `src/trading_bot/risk/live_execution.py` | Import alias |
| `scripts/live_risk.py` | `src/trading_bot/risk/live_risk.py` | Import alias |
| `scripts/network_errors.py` | `src/trading_bot/api/network_errors.py` | Import alias |
| `scripts/strategy_costs.py` | `src/trading_bot/risk/strategy_costs.py` | Import alias |
| `scripts/strategy_defaults.py` | `src/trading_bot/config/strategy_defaults.py` | Import alias |
| `scripts/test_offline.py` | `src/trading_bot/tools/check_offline.py` | Import alias and CLI wrapper |
| `scripts/trade_reconciliation.py` | `src/trading_bot/risk/trade_reconciliation.py` | Import alias |
| `scripts/trading_config.py` | `src/trading_bot/config/trading_config.py` | Import alias |
| `sma.py` | `src/trading_bot/strategies/sma.py` | Import alias and CLI wrapper |
| `test_api_key.py` | `src/trading_bot/tools/demo_roundtrip.py` | Import alias and CLI wrapper |
| `test_live_api.py` | `src/trading_bot/tools/live_preflight.py` | Import alias and CLI wrapper |
| `test_strategy.py` | `src/trading_bot/tools/history_probe.py` | Import alias and CLI wrapper; retained broker-history diagnostic |
| `tradingPosition.py` | `src/trading_bot/api/models.py` | Import alias |

All production package imports now use `trading_bot.*`. Legacy aliases replace
the importing module with the canonical module in `sys.modules`; old and new
callers therefore share class identity, configuration globals and monkeypatch
points rather than maintaining two copies. Existing automated tests deliberately
continue using legacy imports as compatibility coverage; new tests exercise the
canonical imports and installed commands.

## Other added and modified files

New shared implementation modules and package initializers:

- `src/trading_bot/__init__.py`
- `src/trading_bot/api/__init__.py`
- `src/trading_bot/api/auth_diagnostics.py`
- `src/trading_bot/api/demo_transport.py`
- `src/trading_bot/config/__init__.py`
- `src/trading_bot/config/paths.py`
- `src/trading_bot/risk/__init__.py`
- `src/trading_bot/risk/confirmations.py`
- `src/trading_bot/risk/journal.py`
- `src/trading_bot/risk/legacy_demo.py`
- `src/trading_bot/strategies/__init__.py`
- `src/trading_bot/strategies/backtest.py`
- `src/trading_bot/tools/__init__.py`
- `src/trading_bot/utils/__init__.py`
- `src/trading_bot/utils/files.py`

Other added files:

- `MANIFEST.in`
- `docs/configuration.md`
- `docs/integration-testing.md`
- `docs/refactoring.md`
- `docs/setup.md`
- `docs/trading-safety.md`
- `scripts/backtest.py`
- `scripts/check_offline.py`
- `scripts/demo_roundtrip.py`
- `scripts/live_preflight.py`
- `scripts/ping_service.py`
- `tests/test_backtest.py`
- `tests/test_package_layout.py`

Modified metadata/documentation: `README.md`, `pyproject.toml`, and `uv.lock`.
The project is now an editable src package with 13 console commands, Python >=3.12,
and an isolated setuptools build. The seven runtime dependency versions were
retained. `MANIFEST.in` explicitly includes public checkout tools, docs, tests and
the ECB fixture in the sdist. The wheel contains package modules and metadata.
No existing tests, `.env.example`, fee template, `.gitignore`, fixture or
`test.py` was changed. No tracked file was deleted.

## Architectural decisions

- `api/` contains the client, position model, sanitized network/auth diagnostics
  and prepared DEMO request guard.
- `strategies/` contains unchanged live strategies/indicators, the moving-average
  strategy previously named `main.py`, and a pure historical simulator.
- `risk/` owns execution controls, costs, reconciliation, durable intent,
  confirmation polling and legacy single-BUY ownership helpers.
- `tools/` holds importable CLI implementations; `scripts/` supplies executable
  wrappers. This extra package directory lets installed console commands work
  without depending on a checkout's `scripts` namespace or working directory.
  Shared helpers no longer import the demo/LIVE CLI modules in a cycle.
- `config/paths.py` anchors editable installs to the checkout, preserving exact
  credential/journal paths independently of the working directory. A wheel uses
  a fixed `<sys.prefix>/share/trading-bot` root with no implicit credential search;
  absent configuration fails closed. Developer checkers require the checkout.
- The root fee template is retained for command compatibility; no redundant
  top-level `config/` directory was introduced.
- README now links to setup, configuration, safety and integration documents.
  Existing useful operational instructions/commands are preserved there.

## Confirmed backtest defects and corrections

The old downtrend branch printed SELL but called `buy`. Its long and short P&L
signs were reversed, the signal status never updated, and one shared price field
could not track position direction. Repeated same-side signals alternately opened
and closed positions even though the trend-following code intended a held side.

The simulator now targets BUY or SELL, holds repeated signals, and reverses at the
observed quote: close the old side, realize `(exit - entry) * direction`, then
open the new side. Downtrends use SELL. Only completed positions affect realized
simulation P&L; an open final side and its unrealized mark are reported separately.
No final liquidation is invented. Empty/short/flat histories open no positions;
invalid quotes or periods fail clearly. The legacy buffer adapter is retained.

WMA/HMA calculations now reuse the production indicator implementation. The
three-period rolling warmup and original slope comparison are retained; the
backtest reads only each observed prefix. New tests verify that future quotes
cannot change earlier signals/trades. The historical CLI fetches quotes using
`order_execution=False` and never calls an order method. Obsolete sample-profit
comments were not carried into the corrected simulator; Git retains the originals.

These are idealized one-unit **gross quote-price differences**, not broker cash
settlement. Bid/ask spread, fees, slippage, financing, currency conversion and
latency are not modeled. Same-observation signal/fill prices are an explicit
idealized assumption. Live signal rules and execution behavior are unchanged.

## Compatibility and safety evidence

- Every one of the 26 former module paths aliases its canonical implementation.
  Root `test.py` continues importing the two legacy `scripts.*` modules unchanged.
- Old CLI options, defaults, `--REAL`/`--real`, explicit environment routing,
  account selection and risk flags are exercised by the existing suite.
- Old/new script help and all 13 installed help commands are tested under API,
  HTTP, credential and socket guards, including from a temporary working directory.
- Importing every package module, as well as importing `test.py` under a distinct
  module name, does not authenticate or execute a strategy.
- An AST comparison with HEAD confirmed 18 API/config/risk/strategy/utility
  implementations are equivalent except for imports and ROOT relocation; nine
  extracted transport/journal/confirmation/ownership definitions are AST-identical.
- Shared WMA/HMA output exactly matched the removed duplicate over 36 combinations
  of periods and history lengths; the live indicator warmup convention is unchanged.
- Existing mock regressions cover authentication, separate DEMO/LIVE hosts,
  no fallback, DNS/timeout failures, duplicate/uncertain orders, ownership,
  unrelated positions, costs, limits, stops, locks and transaction reconciliation.

## Validation performed

| Command/check | Result |
| --- | --- |
| `uv sync --python 3.12` | Installed editable `trading-bot==0.1.0`, CPython 3.12.10 |
| `uv sync --locked --offline --check` | Environment current; no changes required |
| `uv pip check --python .venv/bin/python` | Eight installed packages compatible (project plus seven dependencies) |
| `uv run --locked scripts/check_offline.py` | 253 tests: 252 passed, one optional broker-history fixture skipped |
| `uv run --locked scripts/check_environment.py` | Compilation, dependency versions, guarded imports, synthetic indicator/readers and legacy/new/installed help paths passed |
| `uv build --offline` | Source distribution and wheel built successfully |
| `uv pip install --offline --no-deps --target <temporary-dir> dist/trading_bot-0.1.0-py3-none-any.whl` | Wheel installed; every package module imported from an unrelated directory under socket/API guards |
| `git diff --check HEAD` | No whitespace errors |
| Credential and private-file scan of public files and both archives | No credential matches, high-confidence key/token/credential-URL patterns, or private configuration/state paths found |
| Protected hashes and HEAD/index verification | `test.py`, `.env`, prior private integration files and HEAD unchanged; index empty |

The skipped `test_capital_demo_historical_snapshots` requires an absent optional
`tests/fixtures/eurusd_demo_prices.json`. No fixture was fetched and no account
access was attempted. An initial new CLI-test harness had a mutable `sys.argv`
path bug; it was corrected and the full suite rerun successfully. No remaining
failed tests. Offline mocks verify behavior but do not certify broker availability
or real account execution; authenticated integration runs need separate approval.

## Security and preserved local data

No credentials or tokens were printed. `.env` remains ignored and untracked;
private integration directories, local reports, cache/build outputs and virtual
environment remain excluded by the unchanged `.gitignore`. Distribution content
was inspected for private paths and exact configured credential matches. Static
pattern checks are bounded checks, not proof against every possible encoded secret.
The existing private reports and durable trading journals must not be deleted as
part of cosmetic cleanup. Package building and installation used only dependency
infrastructure/local files, never Capital.com account endpoints.

## Remaining recommendations (not implemented)

- Review pre-existing LIVE gate/ownership and journal-lock scope concerns from the
  private audit in a separate safety task. Structural equivalence preserves old
  limitations too; this refactor does not certify or redesign the trading controls.
- Review the existing SMA-specific duplicate separately: its short-history behavior
  differs from the shared validator, so replacing it would change strategy behavior.
- Consider a quote-aware/cost-aware simulation and independent strategy benchmarks
  as a separate feature, with explicit execution timing assumptions.
- Reassess the existing encryption dependency and retire legacy wrappers only after
  external callers and stored operational commands have migrated. No runtime
  dependency or compatibility module was removed during this refactor.
- Do not run default roundtrip or strategy commands merely to check installation;
  use the offline runner, environment checker or `--help` instead.

## Final local Git status

29 modified tracked files; 54 untracked files; zero staged files; zero deletions.
All 83 changed/new files are local. Nothing was committed, pushed or sent as a PR.
HEAD remains the starting commit above.

```text
 M README.md
 M TradingApi.py
 M colors.py
 M ema_hma.py
 M hma.py
 M indicators.py
 M main.py
 M multiple_hma.py
 M ping_service.py
 M pyproject.toml
 M scheduler.py
 M scripts/check_environment.py
 M scripts/demo_readonly.py
 M scripts/diagnose_demo_auth.py
 M scripts/integration_roundtrip.py
 M scripts/live_execution.py
 M scripts/live_risk.py
 M scripts/network_errors.py
 M scripts/strategy_costs.py
 M scripts/strategy_defaults.py
 M scripts/test_offline.py
 M scripts/trade_reconciliation.py
 M scripts/trading_config.py
 M sma.py
 M test_api_key.py
 M test_live_api.py
 M test_strategy.py
 M tradingPosition.py
 M uv.lock
?? MANIFEST.in
?? docs/configuration.md
?? docs/integration-testing.md
?? docs/setup.md
?? docs/trading-safety.md
?? scripts/backtest.py
?? scripts/check_offline.py
?? scripts/demo_roundtrip.py
?? scripts/live_preflight.py
?? scripts/ping_service.py
?? src/trading_bot/__init__.py
?? src/trading_bot/api/__init__.py
?? src/trading_bot/api/auth_diagnostics.py
?? src/trading_bot/api/client.py
?? src/trading_bot/api/demo_transport.py
?? src/trading_bot/api/models.py
?? src/trading_bot/api/network_errors.py
?? src/trading_bot/config/__init__.py
?? src/trading_bot/config/paths.py
?? src/trading_bot/config/strategy_defaults.py
?? src/trading_bot/config/trading_config.py
?? src/trading_bot/risk/__init__.py
?? src/trading_bot/risk/confirmations.py
?? src/trading_bot/risk/journal.py
?? src/trading_bot/risk/legacy_demo.py
?? src/trading_bot/risk/live_execution.py
?? src/trading_bot/risk/live_risk.py
?? src/trading_bot/risk/strategy_costs.py
?? src/trading_bot/risk/trade_reconciliation.py
?? src/trading_bot/strategies/__init__.py
?? src/trading_bot/strategies/backtest.py
?? src/trading_bot/strategies/ema_hma.py
?? src/trading_bot/strategies/hma.py
?? src/trading_bot/strategies/indicators.py
?? src/trading_bot/strategies/moving_average.py
?? src/trading_bot/strategies/multiple_hma.py
?? src/trading_bot/strategies/sma.py
?? src/trading_bot/tools/__init__.py
?? src/trading_bot/tools/backtest.py
?? src/trading_bot/tools/check_environment.py
?? src/trading_bot/tools/check_offline.py
?? src/trading_bot/tools/demo_readonly.py
?? src/trading_bot/tools/demo_roundtrip.py
?? src/trading_bot/tools/diagnose_demo_auth.py
?? src/trading_bot/tools/live_preflight.py
?? src/trading_bot/tools/ping_service.py
?? src/trading_bot/tools/roundtrip.py
?? src/trading_bot/utils/__init__.py
?? src/trading_bot/utils/colors.py
?? src/trading_bot/utils/files.py
?? src/trading_bot/utils/scheduler.py
?? tests/test_backtest.py
?? tests/test_package_layout.py
?? docs/refactoring.md
```

# Unified `tb` CLI and strategy registry (issue #7)

[Issue #7](https://github.com/whoami13579/trading-bot/issues/7) adds the
preferred `tb-trade` and `tb-backtest` commands and a shared strategy capability
registry. Strategy algorithms, trading execution and backtest results are
unchanged. The full reference is in the [CLI guide](cli.md).

## Before and after

Before: each order-capable strategy had its own console command
(`trading-bot-hma`, …) and root script (`hma.py`, …). Backtesting had a separate
unified command (`trading-bot-backtest`) whose strategy list came from
`backtesting.adapters.ADAPTERS`. Nothing recorded, in one place, which strategy
supported DEMO, LIVE or backtesting.

After:

- `src/trading_bot/strategies/registry.py` explicitly declares every strategy's
  key, name, supported modes, trading entry point (`module:function` of its
  existing `main()`), backtest adapter key and legacy commands. It imports
  nothing from the project.
- `src/trading_bot/tools/trade.py` (`tb-trade`) checks the strategy, the
  requested mode, foreign environment selectors and backtesting options. It then
  calls the strategy's own `main()` exactly once with the remaining arguments.
- `tb-backtest` is a second console-script name for the existing
  `trading_bot.tools.backtest:main`. That CLI gained `--list-strategies`,
  rejection of a repeated `--strategy`, a pointer to `tb-trade` for trading-only
  strategies, and earlier rejection of broker/LIVE options (still exit 2, now
  with a specific message instead of "unrecognized arguments").
- `pyproject.toml` adds nine `tb-*` console commands and keeps all thirteen
  `trading-bot-*` commands.

No new trading engine, parser, default, risk check or broker code was added.
Simulation parameters stay in the backtesting adapters, and trading options stay
in each strategy's parser. Tests fail if the registry diverges from `ADAPTERS`
or from the legacy console-script targets.

## Legacy root-level file inventory

> Superseded by [Issue #18](#issue-18-removal-of-the-legacy-root-level-modules), which
> removed every root module below except `test.py`. Kept as a record of issue #7.

Each file was checked for its role, its callers and its compatibility contract.
None were removed. Every root module is part of the compatibility contract that
`tests/test_package_layout.py` (`LEGACY`) enforces. Most are documented commands,
and `test.py` itself imports two of the `scripts.*` aliases.

| File | Role | Decision |
| --- | --- | --- |
| `main.py` | Moving-average CLI wrapper and import alias | Retained: documented command and tested alias; docstring now names `tb-trade --strategy moving-average` |
| `sma.py` | SMA CLI wrapper and import alias | Retained; points to `tb-trade --strategy sma` |
| `hma.py` | HMA CLI wrapper (including `--backtest`) and import alias | Retained; points to `tb-trade --strategy hma` |
| `ema_hma.py` | EMA/HMA CLI wrapper and import alias | Retained; points to `tb-trade --strategy ema-hma` |
| `multiple_hma.py` | Multiple-HMA CLI wrapper and import alias | Retained; points to `tb-trade --strategy multiple-hma` |
| `ping_service.py` | Ping CLI wrapper and import alias | Retained (`tb-ping` is preferred) |
| `test_api_key.py` | DEMO roundtrip CLI wrapper and import alias | Retained (`tb-demo-roundtrip` is preferred) |
| `test_live_api.py` | LIVE preflight CLI wrapper and import alias | Retained (`tb-live-preflight` is preferred) |
| `test_strategy.py` | Read-only broker-history diagnostic wrapper | Retained: no `tb-*` equivalent |
| `TradingApi.py`, `tradingPosition.py`, `colors.py`, `scheduler.py`, `indicators.py` | Import aliases only | Retained: tested import compatibility, used by existing tests |
| `test.py` | Original order-capable SELL script | Unchanged, byte for byte |
| `scripts/*.py` | Executable wrappers and `scripts.*` import aliases | Retained: `test.py` and the tests import `scripts.trading_config` and `scripts.network_errors` |

The wrappers contain no strategy or API implementation, so keeping them adds no
duplication. They can be retired later, together with their tests and
documentation, once external callers and stored operational commands use the
`tb-*` commands.

## Verification

- Offline suite: 647 tests before the change and 687 after (40 new tests in
  `tests/test_unified_cli.py`; one console-script count assertion in
  `tests/test_package_layout.py` was updated from 13 to 22). All pass, none are
  skipped.
- Every legacy strategy console script and `tb-trade --strategy NAME` reach the
  same startup function with identical parsed arguments. This is checked in
  process and through the installed executables, with broker startup replaced by
  a recorder. The tests send no request and authenticate nothing.
- Installed `tb-backtest` and `trading-bot-backtest` produce identical
  `report.json` files and configuration hashes for HMA, Donchian, and Grid with
  manual and automatic bounds. The same reports matched those produced by the
  unmodified `origin/master` code (`cb42301`).
- Help, listing and rejected `tb-trade` commands are run in child processes whose
  audit hook fails on any strategy, `trading_bot.api`, `trading_bot.risk` or
  credential-loading import, any socket connection or DNS lookup, and any `.env`
  or private-state access.

## Backtesting for every order-capable strategy (issue #7, extended scope)

At the reviewer's request, issue #7 also gave moving-average, sma, ema-hma and
multiple-hma a historical backtest. Every registered strategy now supports
`tb-backtest`, and Donchian and Grid remain simulation-only. Details:
[strategy backtesting](strategy-backtesting.md).

- **Shared rules:** `strategies/signals.py` (new, broker-free) holds the decision
  and position rules and the default periods and timeframes. Pure
  `two_ema_signal` and `multiple_signal` were extracted in
  `strategies/indicators.py`; their former API wrappers now call them.
  `moving_average.py`, `sma.py`, `ema_hma.py` and `multiple_hma.py` import their
  defaults from `signals`, and the moving-average and sma loops call the shared
  side functions. Their control flow, order calls, printing and error handling
  are unchanged. Offline tests compare the extracted functions with the former
  formulas, and drive each online loop with a mocked broker against the backtest
  decisions.
- **Simulation:** four candle classes in `backtesting/strategy.py`. Causal
  higher-timeframe aggregation (`calendar.completed_groups` and
  `completed_aggregates`) uses only buckets that had closed and are complete;
  nothing is filled.
- **Adapters:** four new `StrategyAdapter`s. Each adapter now carries its own
  parameter-to-attribute mapping, which replaces a module-level map whose
  `hma_period` entry would have misread other strategies. An opt-in
  `uses_time_frame` lets `plan()` pass the signal timeframe to multiple-hma.
  `plan()` now resolves the timeframe before building the strategy.
- **CLI:** an option declared by several strategies (`--hma-period`) is
  registered once. Its default depends on `--strategy`, and other strategies
  reject it with exit 2, as before.
- **Registry:** the four strategies now declare the `backtest` mode with an
  adapter of the same key. The registry tests require the backtest set to equal
  `ADAPTERS`.

Unchanged: HMA, Donchian and Grid results and configuration hashes (pinned tests,
plus identical real-data reports before and after), the online strategies'
behavior, and every safety control. Offline tests: 687 after the CLI commit,
719 after this one (32 new in `tests/test_strategy_backtests.py`). One existing
assertion of the adapter key set was updated to the seven strategies.

## PR #8 review corrections

| Finding | Resolution |
| --- | --- |
| Moving-average/SMA backtests reverse (close, then open); online they send an opposite order without closing | Verified the online path. DEMO: a netting account ends flat, a hedging account holds offsetting positions. LIVE: the gate refuses the order (`live_open_order_limit_reached`) and stops. Reports state the difference; tests pin all three cases. Online behavior unchanged; follow-up #10 |
| Online EMA-HMA/Multiple-HMA read forming candles; backtests use completed ones | Verified: only HMA filters (`completed_closes`). The backtests stay causal, and reports state the difference. Tests show forming candles change real EMA-HMA decisions and that 4H candles are never used before they close. Follow-up #11 |
| Safety differs between strategies | Comparison table in [trading safety](trading-safety.md#safety-capabilities-by-strategy); docs no longer imply equal guarantees. Shared execution component: #9 |
| Stale help text listing only hma, donchian, grid | `tb-trade --help` lists backtestable strategies from the registry |
| `tb-trade --strategy hma --help` advertised refused `--backtest` options | New `hma.trade` entry point: `hma.main(simulation_help=False)` keeps those options parseable but suppressed from help. `trading-bot-hma`/`hma.py` are unchanged |
| Options of unrelated strategies treated as shared trading options | Per-strategy rule: `option_names() - {--symbol, --size, ...} - Strategy.trading_options`. Each declaration is checked against the strategy's real parser |
| Private argparse use (`parser._actions`) | `backtesting.cli.option_names()` records the public `Action.option_strings` returned by `add_argument`; a test checks that no `._actions` remains in `src/` |

Report bytes: reports of the five order-capable strategies gain an
`online_differences` list (JSON), a warning block at the top of the terminal
report and a warning box in `equity.html`. Donchian and Grid reports are
byte-identical. Every trade, number, assumption and configuration/data hash is
unchanged. This was verified on the seven real-data runs, on fixture runs against
`origin/master`, and by a test that runs the same backtest with and without the
warnings.

Offline tests: 719 before the corrections, 731 after (12 new in
`tests/test_execution_assumptions.py`; several existing CLI tests updated to the
corrected behavior).

Planned online support for the simulation-only strategies: Donchian #12, Grid #13.

## Issue #9: shared single-position online execution

All five order-capable strategies now run one online lifecycle,
`src/trading_bot/execution/single_position.py`, described in
[shared execution](shared-execution.md). It reuses `wait_until_targets`,
`CycleGuard`, `PendingOrders`, `NetworkSupervisor`, `GracefulShutdown` and the LIVE
gate; nothing was copied into the strategy modules, which now hold only options,
defaults, signal inputs and pure decisions. Changes to existing components:
`PendingOrders(on_reconciled=...)` records ownership from confirmations;
`TradingApi.forbid_mutations()` backs `--read-only` and survives recovery;
`trading_config.add_execution_arguments`/`check_execution_arguments` share the
options; `signals.configured_side_target` is the HMA rule shared with its backtest.

Explicit online behavior changes:

| Change | Strategies | Why |
| --- | --- | --- |
| DEMO closes only the position the process opened (confirmed by the broker); unowned positions are never closed or adopted and block entries | hma, ema-hma, multiple-hma (closed every position on the instrument); all | Issue #9 ownership |
| A reversal stops trading (`reversal_requires_confirmed_close`); no opposite market order | sma, moving-average | Minimum safety change; confirmed reversals are #10 |
| One-minute UTC boundary scheduling; the window is rebuilt from the broker each boundary | sma, moving-average (drifting `sleep(60)`, rolling list) | Shared scheduling |
| DEMO confirmation tracking, stale-cycle skips, DEMO pause/resume, deferred shutdown, `--read-only`, `--cycles`, network options | ema-hma, multiple-hma, sma, moving-average (HMA had them) | Shared lifecycle |
| Unexpected order status or exception stops as uncertain | all (non-200 used to print and continue) | No untracked orders |
| LIVE owned position no longer listed stops at once | all (previously stopped at the next entry) | Accurate stop reason |
| Unsupported ema-hma `--time_frame` / multiple-hma `--short_term` rejected before login | ema-hma, multiple-hma | Fail before authentication |

Unchanged: every signal rule, period, timeframe, default and option spelling;
EMA-HMA/Multiple-HMA forming-candle inputs (#11); the moving-average startup wait;
the LIVE gate and every risk limit; retry and recovery policies; every backtest.

Tests changed to the new behavior, each with the same intent: six HMA recovery
scenarios now open their own position before closing it (they injected a position
the run never opened); `ReversalExecutionTests` pins the refused reversal on netting
and hedging DEMO accounts and in LIVE instead of the opposite-order outcomes; the
sma/moving-average loop tests drive the scheduler instead of `time.sleep`; the
`update_prices` buffer test became a renewal-failure test of the shared loop;
`FakeBroker` serves per-order deal references and confirmations. New:
`tests/test_single_position_execution.py`, `tests/test_strategy_migrations.py`,
`tests/test_shared_execution_safety.py`.

Backtest regression: the seven strategies were run on cached real data
(moving-average and sma 2026-10-13..2026-10-31, hma/ema-hma/multiple-hma
2026-10-13..2026-11-10, donchian default study run, grid on the study snapshot
2024-01-02..2024-04-01) from `origin/master` and from this branch, with sockets
blocked. `trades.csv`, `trade_details.csv`, `equity.csv` and `grid_orders.csv`
are byte-identical; `report.json` differs only in `data.cache_hit` and, for
moving-average and sma, the `online_differences` warning text.

Offline tests: 731 before issue #9, 806 after. No DEMO or LIVE order was sent and
no Capital.com session was opened for this change; the
[DEMO validation plan](demo-validation-plan.md) is prepared but not executed.

## Issue #10: confirmed stop-and-reverse (moving-average, sma)

moving-average and sma now reverse through the shared engine instead of stopping
at the first reversal. The engine gained an explicit, per-strategy reversal
policy (`SinglePositionStrategy.reversal`): `REFUSE_REVERSAL` (default; hma,
ema-hma, multiple-hma, unchanged) or `STOP_AND_REVERSE` (moving-average, sma). A
reversal closes the owned deal by its ID and waits, within the signal's validity,
for a `FULLY_CLOSED` confirmation and the position list. It then rechecks
positions, ownership, unowned positions, shutdown, session/account and the LIVE
opening budget, and opens the other side. See
[stop-and-reverse](shared-execution.md#stop-and-reverse-issue-10).

Changes to existing components: `PendingOrders.record_close(require_full_close=True)`
(reversal closes only) and `PendingOrders.settle()` (one check without the
skipped-cycle warning). `_open`/`_close` now return whether a request was sent.
`status()` reports an in-progress `reversal`. The backtest warning text for
moving-average and sma was rewritten (`adapters.REVERSAL`); no simulation changed.

Unchanged: every signal rule, period, timeframe and default; the LIVE gate and
every LIVE limit and default (a reversal uses one opening order of
`--max-orders`; at the limit it closes and stops flat); the confirmation
deadline; retry and recovery policies; hma, ema-hma and multiple-hma.

Tests: `tests/test_confirmed_reversal.py` (new); `ReversalExecutionTests`, the
moving-average LIVE migration test and the sma/moving-average
`OnlineEquivalenceTests` now pin the completed reversals instead of the stop.
Validation: [reversal validation report](reversal-validation-report.md).

## Issue #18: removal of the legacy root-level modules

The 14 root-level compatibility modules were removed: `TradingApi.py`, `colors.py`,
`ema_hma.py`, `hma.py`, `indicators.py`, `main.py`, `multiple_hma.py`,
`ping_service.py`, `scheduler.py`, `sma.py`, `test_api_key.py`, `test_live_api.py`,
`test_strategy.py` and `tradingPosition.py`. Each only replaced itself in
`sys.modules` with a `trading_bot` module or called its `main()`, so no
implementation moved or changed. `test.py` is the only remaining root module and is
byte-for-byte unchanged; its `scripts.*` imports are unaffected. `scripts/` and every
`tb-*` and `trading-bot-*` command are unchanged. Replacements are listed in the
[CLI migration table](cli.md#removed-root-level-modules).

Dependencies migrated:

- tests imported or patched the aliases (`from TradingApi import TradingApi`,
  `patch("TradingApi.requests.post")`, `import test_api_key`, `import indicators`,
  …); they now use the canonical modules, which are the same objects, so every
  mock reaches the same code;
- `tests/test_strategy_environments.py` loaded entry points by root name and ran
  root files for `--help`; it now loads the canonical modules and calls the same
  `main()` the wrappers called (`test.py` is still run by path);
- `tests/test_strategy_migrations.py` asserted `import main`/`import sma` aliases;
  it now asserts that the registry and the `trading-bot-*` console command resolve
  to the same `main`;
- `tests/test_package_layout.py` drops the root aliases from `LEGACY`, still
  forbids the removed names in production imports, checks the history-probe module
  `--help` outside the checkout and adds a test that the removed modules are not
  reintroduced;
- `tb-check-environment` runs `test.py --help` and
  `python -m trading_bot.tools.history_probe --help` instead of the removed files;
- the strategy registry's `legacy_commands` lists only existing commands;
- `MANIFEST.in` lists `test.py` only and now ships the compressed regression fixture
  `tests/fixtures/backtest_regression.json.gz` in the source distribution.

Strategies, defaults, execution, safety gates, LIVE limits and backtest results are
unchanged. Earlier sections of this document and other validation reports keep the
commands as they were recorded.

## Issue #51: removal of `scripts/` and the `trading-bot-*` commands

An intentional backward-incompatible cleanup. All 17 files in `scripts/` were wrappers or
`sys.modules` aliases without an implementation of their own, so the directory is gone.
The 13 `trading-bot-*` console commands had the same targets as `tb-*` commands, or ran a
strategy `main()` that `tb-trade` runs. The [migration tables](cli.md#removed-commands-and-imports)
list every replacement and the
[entry points that remain](cli.md#entry-points-that-remain), with the reason for each.

Dependencies migrated:

- CI runs `tb-check-offline`; `MANIFEST.in` no longer lists `scripts/`;
- tests import and patch the canonical modules, which are the objects the aliases
  returned, so every mock reaches the same code;
- tests that compared a legacy command with `tb-trade` now compare the strategy's own
  `main()` with `tb-trade`, in process and through `python -m` and the installed
  executable. The backtest comparison uses `python -m trading_bot.backtesting.cli`;
- `tests/test_package_layout.py` and `tests/test_unified_cli.py` check that exactly the 11
  `tb-*` commands are installed, that the removed names are gone, that the migration
  tables are complete, and that active files do not mention removed interfaces;
- `tb-check-environment` no longer runs the wrappers' `--help`; it still runs every
  installed command's;
- the registry's descriptive `legacy_commands` field was removed.

Strategies, defaults, options, execution, safety gates, LIVE limits, remote control and
backtest results are unchanged. Source changes outside the registry field and the
environment check are docstrings only. Docstring edits in `backtesting/` change the
Donchian study's code hashes, as every edit there does: archived study directories are
not resumed, and a reproduction uses a fresh directory.
