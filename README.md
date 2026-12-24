# Trading bot

Capital.com trading strategies, guarded DEMO/LIVE integration tools, and a
unified multi-strategy historical backtester covering every strategy. Python
**3.12** and the existing **uv** lock workflow are used throughout.

Strategies run in three separate ways:

| Mode | Command | Broker access | Orders |
| --- | --- | --- | --- |
| Historical backtesting | `uv run tb-backtest --strategy NAME` | None; public market data or a local snapshot | Simulated only |
| DEMO trading (default) | `uv run tb-trade` (HMA) or `uv run tb-trade --strategy NAME` | Capital.com DEMO | **Real DEMO orders** |
| LIVE trading | `uv run tb-trade --strategy NAME --REAL` | Capital.com LIVE | **Real-money orders**, behind the LIVE gate |
| DEMO order test | `uv run test.py` | Capital.com DEMO only | **One real DEMO order** (BUY 100 EURUSD), left open |

DEMO is the default; LIVE always requires an explicit `--strategy` and `--REAL` or
`--real`. **`uv run tb-trade` with no arguments starts HMA on DEMO and can place
orders**; add `--read-only` for diagnostics without orders.
**`tb-trade`, `test.py` and the roundtrip tools can submit orders. They are not
offline tests.** No account connection is needed for installation, automated
tests, `--help` or `--list-strategies`.

## Quick start: offline

```bash
uv sync --locked
uv pip check --python .venv/bin/python
uv run --locked tb-check-environment
uv run --locked tb-check-offline
uv run tb-trade --list-strategies
uv run tb-backtest --list-strategies
uv run tb-trade --strategy hma --help
```

The offline runner blocks network connections, HTTP sends, and credential loading.
`uv --offline` alone controls package downloads; it does not block application
network access. Keep `.env` and integration state private and ignored.

The optional Discord monitor needs `uv sync --locked --extra discord` and
its own private `.env.discord`. Trading, backtesting and the offline checks need
neither. See [Discord monitoring](docs/discord.md).

## Strategies

| Strategy | DEMO | LIVE | Backtesting |
| --- | --- | --- | --- |
| `moving-average` | Yes | Yes | Yes |
| `sma` | Yes | Yes | Yes |
| `hma` | Yes | Yes | Yes |
| `ema-hma` | Yes | Yes | Yes |
| `multiple-hma` | Yes | Yes | Yes |
| `donchian` | No | No | Yes |
| `grid` | No | No | Yes |

Every strategy can be backtested. Donchian and Grid are historical simulations
only; `tb-trade` rejects them before any broker access. DEMO/LIVE support for them
is planned in #12 and #13 and is not implemented.

The backtests reuse each online strategy's **signal rule** and defaults, but not
necessarily its online candle timing, order execution or LIVE limits:

- moving-average and sma stop and reverse both in backtests and online. Online,
  each reversal closes the owned position, waits for the broker to confirm the
  closure, then opens the other side (#10). The two legs fill separately, and an
  unconfirmed close or a LIVE limit can leave the online run flat. With the LIVE
  default `--max-orders 1`, the first LIVE reversal only closes and stops;
- ema-hma and multiple-hma use completed candles both in backtests and online
  (#11). Online, multiple-hma uses the broker's own 4H candles, and after the
  weekend reopening it makes no decision until the first new 4H candle completes.

Every affected report states these differences. All five order-capable
strategies share one online lifecycle, the
[shared single-position execution](docs/shared-execution.md): candle-boundary
scheduling, stale-signal protection, DEMO order confirmation, broker-confirmed
ownership (only positions the process opened are closed), DEMO network
pause/resume, graceful shutdown and the LIVE gate. Offline tests are not a DEMO
validation: see the [DEMO validation plan](docs/demo-validation-plan.md). See
[strategy backtesting](docs/strategy-backtesting.md) and the
[safety comparison](docs/trading-safety.md#safety-capabilities-by-strategy). Each strategy is implemented once under
`src/trading_bot/strategies/` and declared once in
`src/trading_bot/strategies/registry.py`. The [CLI guide](docs/cli.md) covers
every option and default, which commands can place orders, the registry design,
migration from the older commands, and how to add a strategy without a new
wrapper script.

### Trading output

`moving-average`, `sma`, `hma`, `ema-hma` and `multiple-hma` show their
configured indicator periods and candle timeframes, the signal from each
successful evaluation, and the next scheduled time. Authentication shows a
masked account ID. A signal can repeat without an order. Submission and broker
confirmation are reported as separate events.

```text
Authenticated DEMO account ****0654
Next run: 14:52:00

HMA(16) | MINUTE
Signal: SELL
Next run: 14:53:00
```

Add `--verbose` to `tb-trade --strategy NAME` or the corresponding
`trading-bot-NAME` command for candle selection, indicator values, verified
position, target, decision and scheduling details. Both modes show warnings,
skipped cycles, order and closure events, and network recovery. The
[CLI guide](docs/cli.md#terminal-output) includes a verbose example.

On an interactive terminal, BUY is blue and SELL is red, confirmations and
recovery are green, warnings are yellow, and errors are red. Redirected output
is plain text. `--no-color` or the `NO_COLOR` environment variable turns colors
off, with or without `--verbose`; see [terminal colors](docs/cli.md#terminal-colors).

```bash
uv run tb-trade                                      # HMA on DEMO, places orders
uv run tb-trade --time-frame MINUTE_5                # HMA on DEMO, 5-minute candles
uv run tb-trade --read-only --cycles 1               # HMA DEMO diagnostics, no orders
uv run tb-trade --strategy ema-hma                   # another strategy on DEMO
uv run tb-trade --strategy hma --REAL                # LIVE, real money
uv run tb-trade --strategy hma --symbol EURUSD --size 100 --time-frame MINUTE_5
uv run tb-backtest --strategy grid --grid-lookback 100 --grid-intervals 20
```

Without `--strategy`, `tb-trade` runs HMA with its usual defaults (HMA 16,
`MINUTE_30`), exactly as `--strategy hma` does. `--REAL` without `--strategy` is
refused. `tb-trade` passes every other argument, unchanged, to the selected strategy's
existing parser. It then runs that strategy's existing authentication, LIVE
preflight, risk limits and network recovery, and refuses backtesting options.
`tb-backtest` refuses `--REAL`, account, risk-limit and scheduling options.

## Structure

```text
src/trading_bot/
  api/          Capital.com client, models, network/auth diagnostics and DEMO transport
  backtesting/  Shared historical data, engine, cost models, strategy adapters,
                evaluation safeguards, reports and the unified backtest CLI
  strategies/   Moving average, SMA, HMA, EMA/HMA, multiple HMA, Donchian, Grid,
                indicators, legacy backtest helpers and the strategy registry
  risk/         LIVE execution controls, costs, journals, confirmations, reconciliation
  config/       Credential parsing, endpoint selection, strategy defaults, fixed paths
  management/   Sanitized status, events, private local store, management interface, DEMO process control
  discord_monitor/  Optional Discord monitor and opt-in DEMO control (tb-discord) on that interface
  utils/        Scheduler, terminal colors, network recovery, private report writes
  tools/        Packaged CLI implementations (tb-trade, tb-backtest, diagnostics)
scripts/        Executable wrappers and legacy module aliases
tests/          Offline tests and public price fixtures
docs/           CLI, setup, configuration, safety, integration and migration notes
test.py         DEMO order test: one BUY 100 EURUSD, verified, with automatic diagnosis
```

`test.py` is the only Python module left in the repository root. The former root
compatibility modules (`main.py`, `hma.py`, `TradingApi.py`, `test_strategy.py` and
others) were removed; use the installed commands below and `trading_bot.*` imports
(see the [migration table](docs/cli.md#removed-root-level-modules)). The legacy
authenticated, read-only broker-history diagnostic runs as
`uv run python -m trading_bot.tools.history_probe`. Historical backtesting uses
independent market data providers and never loads Capital.com credentials. The fee
template remains in the repository root.

## Common commands and imports

| Purpose | Preferred command | Backward-compatible commands |
| --- | --- | --- |
| Offline suite | `uv run tb-check-offline` | `uv run scripts/check_offline.py`, `trading-bot-check-offline`, `uv run scripts/test_offline.py` |
| Environment check | `uv run tb-check-environment` | `uv run scripts/check_environment.py`, `trading-bot-check-environment` |
| Strategy list / help | `uv run tb-trade --list-strategies`, `uv run tb-trade --strategy hma --help` | `uv run trading-bot-hma --help` |
| DEMO strategy | `uv run tb-trade` (same as `uv run tb-trade --strategy hma`) | `uv run trading-bot-hma` |
| LIVE strategy | `uv run tb-trade --strategy hma --REAL` | `uv run trading-bot-hma --REAL` |
| DEMO read-only strategy diagnostics (any order-capable strategy) | `uv run tb-trade --strategy hma --read-only --cycles 1` | `uv run trading-bot-hma --read-only --cycles 1` |
| DEMO read-only preflight | `uv run tb-demo-roundtrip --read-only` | `uv run scripts/demo_roundtrip.py --read-only`, `trading-bot-demo-roundtrip --read-only` |
| LIVE read-only preflight | `uv run tb-live-preflight --REAL` | `uv run scripts/live_preflight.py --REAL`, `trading-bot-live-preflight --REAL` |
| Historical simulation, no broker access | `uv run tb-backtest --strategy NAME` (any strategy) | `trading-bot-backtest`, `uv run trading-bot-hma --backtest`, `uv run src/trading_bot/strategies/donchian.py --backtest`, `uv run scripts/backtest.py` |
| Legacy read-only broker-history diagnostic | `uv run python -m trading_bot.tools.history_probe` | — |
| Local status and events (published by default; `--no-management` disables), no broker access | `uv run tb-manage status` | — |
| Discord monitor (read-only by default), optional `discord` extra, no broker access | `uv sync --locked --extra discord`, then `uv run tb-discord` | — |
| DEMO strategy that a control user can pause, resume or stop ([process control](docs/management.md#process-control)) | `uv run tb-trade --strategy hma --remote-control` | `uv run trading-bot-hma --remote-control` |

The account-access commands above are documentation, not part of offline validation.

## DEMO order test

```bash
uv run test.py
```

`test.py` checks your setup end to end (computer, network, Capital.com DEMO
account, API credentials and trading permissions) by placing **one real market
order on your DEMO account**: BUY 100 EURUSD. It is not an offline unit test or a
read-only connection check. It takes no options besides `--help`: it always uses
DEMO, never LIVE, sends at most one order, never retries it and never closes
anything.

It confirms the execution with Capital.com and verifies the resulting position by
its `dealId` before printing `SUCCESS` (exit code 0). A successful run **leaves the
position open**; inspect or close it in your Capital.com DEMO account. Any failure
is diagnosed automatically from the evidence received. `FAILED` (exit code 1) is a
confirmed failure: no order was sent, or Capital.com rejected it. `UNKNOWN` (exit
code 2) means the order may have been executed; **check your DEMO account before
running the test again**. See the
[DEMO order test guide](docs/integration-testing.md#demo-order-test-testpy).
Every `tb-*` and `trading-bot-*` console command works from an installed
environment without checkout-relative import tricks; all `trading-bot-*` and
`scripts/` commands keep their arguments and behavior (see the [migration table](docs/cli.md#backward-compatible-commands-and-migration)).
Arguments such as `--REAL`/`--real`, `--account`, and existing risk limits retain
their prior meanings. A roundtrip without `--read-only` is order-capable by default.

```python
from trading_bot.api.client import TradingApi
from trading_bot.strategies.indicators import calculate_hma
from trading_bot.strategies.backtest import run_hma_backtest

# Supplied prices: pure simulation, no authentication or network calls.
result = run_hma_backtest([1 + i / 1000 for i in range(100)], period=20)
```

## Historical backtesting

One entry point, `tb-backtest` (also installed under its original name
`trading-bot-backtest`), runs every supported strategy on the same data, engine,
cost models and report:

```bash
uv run tb-backtest --list-strategies
uv run tb-backtest --strategy hma --symbol EURUSD --time-frame HOUR --size 100
uv run tb-backtest --strategy sma --start 2025-09-01 --end 2025-10-01 --slippage-pips 0.1
uv run tb-backtest --strategy ema-hma --long-period 200 --short-period 20 --hma-period 16
uv run tb-backtest --strategy multiple-hma --time-frame MINUTE_30 --long-term HOUR_4
uv run tb-backtest --strategy donchian --symbol EURUSD --time-frame HOUR --size 100
uv run tb-backtest --strategy donchian --cost-case high
uv run tb-backtest --strategy hma --end 2026-11-12 --slippage-pips 0.2
uv run tb-backtest --strategy grid --symbol EURUSD --time-frame HOUR \
  --start 2025-09-01 --end 2025-10-01 --ema-period 50 \
  --grid-lower 1.1500 --grid-upper 1.1900 --grid-intervals 40 \
  --level-size 100 --max-position 500 --slippage-pips 0.1
# Automatic bounds: lowest low / highest high of the 100 1H candles before --start.
uv run tb-backtest --strategy grid --symbol EURUSD --time-frame HOUR \
  --start 2025-09-01 --end 2025-10-01 --ema-period 50 --grid-lookback 100 \
  --grid-intervals 40 --level-size 100 --max-position 500 --slippage-pips 0.1
```

The grid strategy picks a long or short fixed-price grid from an EMA of completed
closes and simulates many working limit orders with per-lot accounting. Its
direction rule, fill and cost assumptions are in
[grid backtesting](docs/grid-backtesting.md).

Omitted options use each strategy's preserved defaults: HMA uses Dukascopy,
30-minute candles, the last 30 complete UTC days and continuous execution;
Donchian uses the verified study snapshot, 1H candles, 2023-11-01 to 2026-11-01
and the research window with base costs. The existing commands keep working with
their previous defaults and numbers (`uv run hma.py --backtest …`, removed with the
root modules, is now `uv run tb-backtest --strategy hma …`):

```bash
uv run src/trading_bot/strategies/donchian.py --backtest
uv run trading-bot-hma --backtest
uv run trading-bot-hma --backtest --time-frame MINUTE_5
uv run trading-bot-hma --backtest --data-source yfinance
uv run trading-bot-hma --backtest --initial-balance 5000 --size 200
uv run trading-bot-hma --backtest --data-source dukascopy --lookback-days 30 \
  --initial-balance 1000 --size 100 --time-frame MINUTE_30 --symbol EURUSD
```

Defaults are Dukascopy, the last 30 complete UTC calendar days, $1,000, 100 EUR
base units, EURUSD, 30-minute candles and HMA period 16 in BUY/flat mode. Both
`--time-frame` and `--time_frame` work. Use `--direction SELL` for the existing
SELL/flat mode and `--end YYYY-MM-DD` for a fixed historical period.

Signals share the live HMA implementation, use completed candles and fill at the
next observed open. Dukascopy provides historical bid/ask candles; Yahoo provides
indicative OHLC with unknown spread. Balance is initial cash plus realized net
cash P&L; equity adds unrealized P&L. Size is exposure, not dollars spent. The
default simulated collateral is 1:1; margin reserves funds without spending cash.
Commission, financing and slippage remain explicitly **unmodeled** unless configured.

Each run saves JSON, trade/equity CSVs and an interactive `equity.html` in ignored
`backtests/`; public price caches live in ignored `.cache/backtests/`. Backtest mode
rejects `--REAL` and account/risk/scheduling options. Without `--backtest`,
`trading-bot-hma` retains DEMO trading and `trading-bot-hma --REAL` retains guarded
LIVE trading; `tb-trade --strategy hma` is the preferred spelling of both.

See [backtesting architecture, parameters, provider limits and verified results](docs/backtesting.md)
and [the unified framework, compatibility notes and strategy integration guide](docs/backtesting-framework.md).

## Documentation

- [Shared instructions, problem investigation, issue workflow, and PR review corrections for Codex and Claude Code](docs/agent-workflow.md)
- [Command-line interface, strategy registry and migration](docs/cli.md)
- [Backtesting the order-capable strategies](docs/strategy-backtesting.md)
- [Automatic direction research](docs/automatic-direction-research.md)
- [Setup and dependencies](docs/setup.md)
- [Historical backtesting](docs/backtesting.md)
- [Unified backtesting framework](docs/backtesting-framework.md)
- [Fixed-grid backtesting](docs/grid-backtesting.md)
- [Configuration and environment selection](docs/configuration.md)
- [Trading safeguards and execution commands](docs/trading-safety.md)
- [Network retries, pause and recovery](docs/network-recovery.md)
- [Offline tests, read-only checks and order-capable integration tools](docs/integration-testing.md)
- [Migration, compatibility and backtest corrections](docs/refactoring.md)
- [Shared single-position execution and confirmed reversals](docs/shared-execution.md)
- [Management status, events, local interface (`tb-manage`) and DEMO process control](docs/management.md)
- [Discord monitoring, DEMO control and setup guide (`tb-discord`)](docs/discord.md)
- [Reversal DEMO validation report](docs/reversal-validation-report.md)
- [Changelog: online behavior changes](CHANGELOG.md)

Review the safety and integration documents before any authenticated command.


## Complete API client

See [API usage and safe DEMO examples](docs/api-usage.md) and the
[official-operation coverage matrix](docs/api-coverage.md).
The client covers 36 REST operations and five streaming destinations. New LIVE
mutation categories remain blocked pending dedicated risk policies; existing
LIVE open/close controls are preserved. `test.py` is the DEMO-only order test above.

For scheduler-related HTTP 401 failures, see [session renewal and HMA read-only diagnostics](docs/session-lifecycle.md).
For DNS/connection outages during scheduled trading, see [network recovery](docs/network-recovery.md).
