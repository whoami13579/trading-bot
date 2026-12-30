# Command-line interface and strategy registry

Two commands cover strategy use:

- `tb-trade` runs order-capable strategies against Capital.com: **DEMO by
  default**, LIVE only with an explicit `--strategy` and `--REAL` or `--real`.
  **With no arguments it starts HMA on DEMO and can place orders.**
- `tb-backtest` runs historical simulations: no broker access, no credentials,
  no orders.

Both select a strategy with `--strategy`; only `tb-trade` has a default (`hma`, DEMO
only). Strategy code lives only in
`src/trading_bot/strategies/`. Both commands read one registry
(`src/trading_bot/strategies/registry.py`) for which strategy supports which
mode.

## Strategy capability matrix

| Strategy | DEMO | LIVE | Backtesting | Description |
| --- | --- | --- | --- | --- |
| `moving-average` | Yes | Yes | Yes | Price vs. 20-candle moving average (1-minute) |
| `sma` | Yes | Yes | Yes | SMA 9/21 crossover (1-minute) |
| `hma` | Yes | Yes | Yes | Hull moving average, configured side / flat |
| `ema-hma` | Yes | Yes | Yes | EMA 200/20 trend filter with HMA confirmation |
| `multiple-hma` | Yes | Yes | Yes | 4H 13-indicator vote with 30-minute HMA confirmation |
| `donchian` | No | No | Yes | Donchian channel breakout (historical simulation only) |
| `grid` | No | No | Yes | Candle-directed fixed grid (historical simulation only) |

`uv run tb-trade --list-strategies` prints this matrix from the registry, and
`uv run tb-backtest --list-strategies` prints each backtest's defaults. Neither
command needs credentials or network access.

Donchian and Grid are historical simulations only. `tb-trade` rejects them in
every mode, before importing any strategy or broker code. DEMO and guarded LIVE
trading for them is planned, not implemented: Donchian in #12, Grid in #13. A
mode becomes available only when it is implemented, tested and validated on DEMO,
never through a registry flag alone.

A backtest reproduces each strategy's **signal rule**, not necessarily its online
candle timing, order execution or LIVE limits. Every backtest report of an
order-capable strategy lists the differences (`online_differences`); details are in
[strategy backtesting](strategy-backtesting.md#what-equivalent-means-here). Online,
every order-capable strategy runs the
[shared single-position execution](shared-execution.md); their signal inputs and
decisions still differ
([comparison](trading-safety.md#safety-capabilities-by-strategy)).

## Command reference

### Preferred `tb-*` commands

| Command | Purpose | Account access / orders |
| --- | --- | --- |
| `tb-trade` | HMA on DEMO, same as `tb-trade --strategy hma` | **Order-capable** (DEMO) |
| `tb-trade --strategy NAME` | Unified DEMO/LIVE strategy runner | **Order-capable** (DEMO by default) |
| `tb-trade --strategy NAME --REAL` | Same strategy on LIVE | **Real-money orders**, behind the LIVE gate |
| `tb-trade --strategy NAME --read-only` | DEMO session/history diagnostics of any order-capable strategy | DEMO reads, no orders (the client refuses mutations) |
| `tb-backtest --strategy NAME` | Historical simulation of any registered strategy | None |
| `tb-check-offline` | Full offline test suite under network/credential guards | None |
| `tb-check-environment` | Offline environment, dependency and help-path checks | None |
| `tb-demo-readonly` | Explicit DEMO connection checks | DEMO reads, no orders |
| `tb-diagnose-demo-auth` | DEMO authentication diagnostics (offline unless explicitly approved) | Optional single DEMO request |
| `tb-demo-roundtrip` | DEMO BUY/close then SELL/close integration test | **Order-capable** unless `--read-only` |
| `tb-live-preflight` | LIVE read-only preflight (`--REAL`) | LIVE reads; order test needs extra flags and typed confirmation |
| `tb-ping` | Repeating session keep-alive/ping service | Authenticated reads, no orders |
| `tb-manage` | Status and events that strategies publish by default ([management](management.md)) | None: reads the private local store only |
| `tb-discord` | Discord monitor: seven read-only slash commands and notifications, and opt-in `/pause`, `/resume`, `/stop` of DEMO bots ([Discord](discord.md)). Needs the `discord` extra and `.env.discord` | None: reads the private local store; connects only to Discord and, with control enabled, the DEMO bot's local socket |

Run each with `uv run` from the checkout, for example `uv run tb-trade --help`.

### Safe commands (no credentials, no network)

```bash
uv run tb-trade --help
uv run tb-trade --list-strategies
uv run tb-trade --strategy hma --help        # the strategy's own options
uv run tb-backtest --help
uv run tb-backtest --list-strategies
uv run tb-check-offline
uv run tb-check-environment
uv run tb-manage list                         # local management store, no broker
uv run tb-discord --help                      # also without the discord extra
```

`tb-discord --check-config` reads the private `.env.discord`, validates it and the
store, and prints a summary without the token or IDs. It does not connect to
Discord. `tb-discord` options: `--config FILE` (default `.env.discord` in the checkout),
`--runtime-dir DIR` (the management store, as for `tb-manage`), `--poll-interval
SECONDS` (default 5, 1-3600) and `--check-config`. It exits with status 2 for a
configuration error or a missing `discord` extra.

`tb-trade` itself rejects an unknown, repeated or backtest-only strategy, LIVE without
`--strategy`, an unsupported mode, a backtesting option, or a foreign environment
selector. It exits with status 2 before it imports a strategy or broker module. The
strategy's parser rejects other invalid arguments with status 2 before broker
authentication. `tb-backtest` refuses `--REAL`, `--real`, `--account`, LIVE risk
limits, scheduling and read-only options with status 2, before any data access.

### `tb-trade`

```bash
uv run tb-trade                                                 # HMA on DEMO, places orders
uv run tb-trade --time-frame MINUTE_5                           # HMA on DEMO, 5-minute candles
uv run tb-trade --read-only --cycles 1                          # HMA DEMO diagnostics, no orders
uv run tb-trade --strategy hma                                  # DEMO, same as uv run tb-trade
uv run tb-trade --strategy hma --REAL                           # LIVE (real money)
uv run tb-trade --strategy hma --symbol EURUSD --size 100 --time-frame MINUTE_5
uv run tb-trade --strategy hma --time-frame MINUTE --verbose
uv run tb-trade --strategy hma --no-color                       # plain text on a terminal
uv run tb-trade --strategy hma --no-management                  # no local status or events
uv run tb-trade --strategy ema-hma --long_period 100 --time_frame MINUTE_15
uv run tb-trade --strategy hma --read-only --cycles 1           # DEMO diagnostics, no orders
uv run tb-trade --strategy sma --read-only --cycles 2           # the same for any strategy
```

Rules:

- Without `--strategy`, `tb-trade` runs `hma` on DEMO with HMA's existing defaults
  (`MINUTE_30`, HMA 16). `--strategy` may appear only once (`--strategy=hma` also
  works). `tb-trade --help` shows the general help; for HMA's options use
  `tb-trade --strategy hma --help`.
- **DEMO is the default.** LIVE requires an explicit `--strategy` and exactly `--REAL`
  or `--real`; `tb-trade --REAL` alone is refused. Abbreviations,
  `--REAL=…`, `--live`, `--demo` and `--environment` are refused.
- Every other argument goes, unchanged, to the strategy's own parser. That parser
  applies its defaults and validation, and rejects unknown options with status 2.
  `tb-trade` never drops an argument, and the strategy is the only default it adds.
- The strategy's existing `main()` runs exactly once. `tb-trade` runs the same
  authentication, account verification, LIVE preflight, risk limits, journals,
  confirmation, reconciliation, network recovery and shutdown code as running the
  strategy module directly. It has no broker code of its own.
- tb-backtest options that the selected strategy's trading command does not accept
  are refused with a pointer to `tb-backtest`, before any strategy is loaded. That
  covers simulation and research options (`--backtest`, `--start`, `--data-source`,
  `--snapshot`, `--execution-model`, …) and parameters of other strategies (for
  example `--hma-period` for sma). When only the spelling differs, the message names
  the trading spelling: ema-hma trades with `--long_period`, not `--long-period`.
- `tb-trade --strategy hma --help` omits the `--backtest` options of the HMA parser,
  which tb-trade refuses.
- Exit status is the strategy's own: argparse errors exit with 2, and strategies
  keep their documented stop codes.

#### Options shared by every order-capable strategy

| Option | Default | Notes |
| --- | --- | --- |
| `--REAL`, `--real` | off (DEMO) | Selects LIVE; never guessed or inherited |
| `--account` | none | Identifies the already-active account; never switches accounts |
| `--symbol` | `EURUSD` | Instrument epic |
| `--size` | `100` | Finite positive size |
| `--verbose` | off | Show candle, indicator, position, decision and scheduling diagnostics |
| `--no-color` | off | Plain terminal output; see [terminal colors](#terminal-colors) |
| `--management`, `--no-management` | on | Publish sanitized status and events to a private local store for `tb-manage` and `tb-discord`; `--no-management` records nothing. See [management](management.md) |
| `--management-dir DIR`, `--instance-id ID` | per user, `STRATEGY-SYMBOL` (`…-readonly` with `--read-only`) | Store location and instance name; refused with `--no-management` |
| `--remote-control` | off | DEMO trading runs only: accept local pause, resume and stop requests ([process control](management.md#process-control)). Refused with `--REAL`, `--read-only` or `--no-management` |
| `--max-margin`, `--max-exposure`, `--max-charges`, `--max-loss` | USD 5, 120, 1, 2 | LIVE limits |
| `--max-orders` | `1` | LIVE opening orders per process. Closes are not counted. A moving-average/sma reversal uses one opening order; when none is left it only closes and stops flat (`reversal_entry_not_permitted`) |
| `--stop-distance` | `0.001` | LIVE broker stop distance, price units |
| `--fee-profile` | `.live-integration/fees.json` | Existing verified fee evidence |

moving-average and sma reverse with a confirmed close followed by the opposite
entry. No option enables or changes this, and `--max-signal-delay` also bounds
how long a reversal waits for its close confirmation (see
[stop-and-reverse](shared-execution.md#stop-and-reverse-issue-10)).

The LIVE contract mapping remains **EURUSD, size 100, USD accounts**. See
[configuration](configuration.md) and [trading safety](trading-safety.md).

#### Option categories

| Category | Examples | `tb-trade` | `tb-backtest` |
| --- | --- | --- | --- |
| Command options | `--strategy`, `--list-strategies`, `--help` | own | own |
| Shared by both commands, every strategy | `--symbol`, `--size` (grid: `--level-size`) | forwarded | yes |
| Trading only | `--REAL`/`--real`, `--account`, LIVE limits, `--fee-profile`, `--read-only`, `--cycles`, `--verbose`, `--no-color`, network, candle settle and management options (all order-capable strategies); `--days`, `--schedule-time-frame` (hma, ema-hma, multiple-hma), multiple-hma `--short_term` | forwarded to the strategy's parser | refused (exit 2) |
| Backtesting only | `--start`, `--end`, `--data-source`, `--initial-balance`, cost options, `--execution-model`, `--snapshot`, `--average-period`, `--fast-period`, … | refused (exit 2) | yes |
| Strategy-specific, in both commands | hma `--hma-period`/`--hma_period`, `--direction`, `--time-frame`/`--time_frame`; ema-hma `--long_period`, `--short_period`, `--hma_period`, `--time_frame`; multiple-hma `--hma_period`, `--long_term` | forwarded for that strategy only | for that strategy only |

The overlap for each strategy is declared once, in the registry
(`Strategy.trading_options`). An offline test checks every declaration against
the strategy's real parser: each declared option must be accepted, and every other
tb-backtest option must be rejected by that parser or refused by tb-trade.

#### Strategy-specific options

| Strategy | Options (defaults) |
| --- | --- |
| `moving-average` | none; newest 20 one-minute ask opens, decided at each one-minute boundary |
| `sma` | none; newest 21 one-minute ask opens, SMA 9/21, decided at each one-minute boundary |
| `hma` | `--hma-period`/`--hma_period` (16), `--time-frame`/`--time_frame` (`MINUTE_30`), `--schedule-time-frame`, `--direction` (`BUY`), `--days` (7; 5 waits for market open) |
| `ema-hma` | `--long_period` (200; at least 2), `--short_period` (20; at least 1 and below `--long_period`), `--hma_period` (16; at least 2), with max(`--long_period`, 3 × `--hma_period`) at most 999 for native candles or 486 for `HOUR_2`; `--time_frame` (`MINUTE_5`; one of `MINUTE`, `MINUTE_5`, `MINUTE_15`, `MINUTE_30`, `HOUR_2`), `--schedule-time-frame`, `--days` (7) |
| `multiple-hma` | `--long_term` (`HOUR_4`; a candle timeframe up to `DAY`, including `HOUR_2`, a whole multiple of `--short_term`, equal allowed online), `--short_term` (`MINUTE_30`; a minute schedule timeframe or `HOUR_2`), `--schedule-time-frame`, `--hma_period` (20; 2 to 333 for native candles or 2 to 162 for an `HOUR_2` trigger), `--days` (5) |

Every order-capable strategy also accepts the shared execution options:
`--read-only` (DEMO only), `--cycles N`, `--verbose`, `--no-color`, and the [network recovery](network-recovery.md)
options (`--network-retries`, `--network-retry-delay`, `--network-retry-max-delay`,
`--network-retry-jitter`, `--recovery-interval`, `--max-outage`,
`--max-signal-delay`, `--no-network-recovery`). They also accept the opt-in
`--candle-settle-delay S` and `--hourly-candle-settle-delay S` (default 0: read at
the boundary, as before). These delay each decision's reads until the broker
has published the just-completed candles. See
[candle settle delay](shared-execution.md#candle-settle-delay-issue-17). All of
these options are validated before any credential is read. See
[shared execution](shared-execution.md#command-line-options).

#### Terminal output

`moving-average`, `sma`, `hma`, `ema-hma` and `multiple-hma` share the
same output policy through `tb-trade` and their `trading-bot-NAME` commands.
A default `uv run tb-trade --strategy hma --time-frame MINUTE` run can produce
the following output.

```text
Authenticated DEMO account ****0654
Next run: 14:52:00

HMA(16) | MINUTE
Signal: SELL
Next run: 14:53:00
```

The scheduler prints the next boundary in local time when it begins waiting,
including on startup and after skipped cycles. When a finite run ends, no
further wait is scheduled. EMA-HMA reports the EMA trend and HMA trigger.
Multiple-HMA reports its long-timeframe vote and short-timeframe trigger.
Moving-average and SMA report `HOLD` when the compared values are equal.

With `--verbose`, the same HMA cycle shows execution time, configuration,
candle selection and validation, indicator values, verified position and target,
the action and its reason, and the scheduler's wait duration. The example
below omits the UTC log prefixes.

```text
Current execution time: 14:52:02
Strategy: HMA(16) | MINUTE | Symbol: EURUSD | Size: 100.0 | Trading days: 7
Configured direction: BUY | Schedule timeframe: MINUTE
Completed candles selected timeframe=MINUTE boundary_utc=2026-11-17T06:52:00+00:00 latest_received_utc=2026-11-17T06:51:00+00:00 latest_completed_utc=2026-11-17T06:51:00+00:00 expected_completed_utc=2026-11-17T06:51:00+00:00 forming_excluded=0 used=48
HMA(16) previous: 1.17345 | current: 1.17342

HMA(16) | MINUTE
Signal: SELL
Current strategy-owned position: FLAT | Target: FLAT
Action: NO TRADE (verified position matches the target)
Current time: 14:52:02
Next run: 14:53:00 (In 60.0 seconds)
```

A strategy reports its signal after it calculates one, including when it
already holds the target. A BUY-only HMA strategy can report `Signal: SELL`
and close a BUY position or stay flat. `BUY order submitted` and
`Position close submitted` indicate broker acknowledgement. `Order confirmed`
appears separately after the broker confirms the execution and the position
state is verified. Pending confirmations may be checked between cycles.

Both modes keep skipped-cycle reasons, warnings, failures, uncertain orders,
network recovery and shutdown messages visible. Skipped evaluations and
`--read-only` history checks produce no strategy signal.

#### Terminal colors

On an interactive terminal, all five strategies use one color scheme through
`tb-trade` and the `trading-bot-NAME` commands:

| Output | Color |
| --- | --- |
| `BUY` or `LONG` signal, `BUY order submitted` | Blue |
| `SELL` or `SHORT` signal, `SELL order submitted` | Red |
| `HOLD`, `NEUTRAL` or `FLAT` signal | Gray |
| Authentication and reauthentication | Green |
| `Order confirmed` (entry or closure) | Green |
| `Position close submitted` | Yellow |
| Broker state reconciled, connectivity recovered, trading resumed | Green |
| WARNING messages, the LIVE banner and the LIVE exit notice | Yellow |
| ERROR and CRITICAL messages, failed login and refused order responses | Red |
| DEBUG messages (`--verbose`) | Gray |
| Strategy name and parameters, next run, everything else | Terminal default |

In a signal, only the direction words are colored. EMA-HMA and Multiple-HMA
color each component separately: in `EMA trend BUY | HMA trigger SELL`, `BUY` is
blue and `SELL` is red. Log messages are colored as whole lines. A submitted order
is never green, because submission is not confirmation.

Colors are turned on for each stream separately. Signals go to stdout and runtime
events to stderr, so with `2> trading.log` the signals stay colored and the file
is plain text. A stream is plain text when any of these applies:

- it is redirected to a file or pipe, or is otherwise not a terminal (for example, CI);
- `--no-color` is given;
- the `NO_COLOR` environment variable has a non-empty value;
- `TERM` is `dumb`.

```bash
uv run tb-trade --strategy hma --verbose --no-color
NO_COLOR=1 uv run tb-trade --strategy hma
```

Colors and `--verbose` are independent: colors never change which messages are
shown or what they say. They are added only when a line is written, so log records
and the handlers of an application that configures `logging` itself stay plain.
The final line of a stopped run, printed by Python as the process exits, is not
colored. `tb-backtest` output has no colors, and it accepts neither `--no-color` nor
`--verbose`.

#### Parameter validation

The spellings are unchanged from the original commands. `ema-hma` and
`multiple-hma` accept only the underscore forms, as before. An unsupported
ema-hma `--time_frame` or multiple-hma `--short_term` is now rejected before
authentication (it previously failed after login).

**Native history limit and period checks (ema-hma, multiple-hma).**
For native timeframes, these strategies read one more candle than they use, because the newest
candle is usually still forming. A Capital.com price request returns at most 1,000
candles (`api.markets.MAX_HISTORICAL_PRICES`), so at most 999 completed candles
are supported online:

| Strategy | Completed candles needed | Read | Largest accepted |
| --- | --- | --- | --- |
| ema-hma | max(`--long_period`, 3 × `--hma_period`); 200 by default | needed + 1 (201) | `--long_period 999`, `--hma_period 333` |
| multiple-hma | 3 × `--hma_period` (60 by default) and 210 long-term | needed + 1 (61, 211) | `--hma_period 333` |

A larger value, or an invalid period, exits with a CLI error (exit 2) before any
credential is read or broker request is made, in every mode (`--read-only`, DEMO,
LIVE). The periods follow the backtest's rules: ema-hma long ≥ 2, short ≥ 1 and
below long, HMA ≥ 2; multiple-hma HMA ≥ 2. An explicit `0` is now rejected; before,
it silently meant the default. Defaults are unchanged.

**Backward compatibility.** The only previously working value that is now refused
is ema-hma `--long_period 1000`: before issue #11 it read exactly 1,000 candles;
with the extra forming candle it would need 1,001 (on the #11 branch before this
check it started and then failed at every cycle after login). `--hma_period` 334
or more already failed before #11 (a request of more than 1,000 candles) and is
now refused before login. Also newly refused: an explicit `0`, which silently meant
the default, and an ema-hma `--short_period` not below `--long_period` (which
failed or always gave BUY online; the backtest already refused it). `tb-backtest`
is not limited by the broker request size: it uses its own data sources.

**multiple-hma timeframes.** Online, `--long_term` may equal `--short_term` (for
example `MINUTE_30`/`MINUTE_30`), as before. `tb-backtest` requires `--long-term`
to be at least twice `--time-frame`, so such configurations cannot be backtested
with the existing multiple-hma backtester, and online/backtest signal equivalence
applies only to configurations both support (for example `MINUTE_5`/`HOUR`,
`MINUTE_30`/`HOUR_4`).

#### Synthetic two-hour candles

`HOUR_2` uses completed `HOUR` candles in fixed UTC pairs (00:00 and 01:00
for the 00:00–02:00 bar, then 02:00 and 03:00 for the next bar). With a
two-hour primary or trigger input, set `--schedule-time-frame` to `MINUTE`,
`MINUTE_5`, `MINUTE_15`, or `MINUTE_30`. The schedule determines when to check
for newly completed candles. A two-hour long-term vote can use the existing
short-term schedule.

```bash
uv run tb-trade --strategy multiple-hma --short_term MINUTE_30 --long_term HOUR_2
uv run tb-trade --strategy hma --time-frame HOUR_2 --schedule-time-frame MINUTE_30
uv run tb-backtest --strategy multiple-hma --time-frame MINUTE_30 --long-term HOUR_2
uv run tb-backtest --strategy hma --time-frame HOUR_2
```

Online, the history must fit one request of at most 1,000 native `HOUR` rows.
Besides the 2 × N rows of N pairs, the request allows for two newer hours and for
the two hours that each market closure can leave without a partner: one closure
for each weekend the window spans and four others, such as holidays. The largest
window this supports all year is 486 completed two-hour candles, so the HMA
period is at most 162 and the ema-hma `--long_period` at most 486. Larger
configurations are rejected before authentication, because no retry could satisfy
them. Smaller windows request more rows than this minimum where the cap allows it.

A malformed response or a missing expected pair skips the decision. So does a
history that is too short, with one of two reasons in the log:
`insufficient_completed_history` means the broker returned fewer rows than
requested, and `unpaired_source_history` means a full response had more missing
hours than the request allows for. The window is never shortened. Read-only trade probes
report the native `HOUR` request. See the
[aggregation and publication rules](strategy-backtesting.md#synthetic-two-hour-inputs).

### `tb-backtest`

`tb-backtest` is the unified backtester. Its default strategy is `hma`. The command
name is not part of the configuration hash, so reports made with the removed
`trading-bot-backtest` name keep their hashes.

```bash
uv run tb-backtest --strategy moving-average
uv run tb-backtest --strategy sma
uv run tb-backtest --strategy hma
uv run tb-backtest --strategy ema-hma
uv run tb-backtest --strategy multiple-hma
uv run tb-backtest --strategy donchian
uv run tb-backtest --strategy grid                                   # automatic bounds
uv run tb-backtest --strategy grid --grid-lower 1.15 --grid-upper 1.19
uv run tb-backtest --strategy grid --grid-lookback 100 --grid-intervals 20
```

Strategy options belong to the strategies that declare them. `--hma-period`
is shared by hma (default 16), ema-hma (16) and multiple-hma (20). Any other
strategy rejects a foreign option before loading data. The four strategies added
with issue #7 reuse the online signal functions and defaults; their rules,
options, warm-ups and simulation assumptions are in
[strategy backtesting](strategy-backtesting.md).

| Strategy | Backtest options (defaults) | Default timeframe, data, execution |
| --- | --- | --- |
| `moving-average` | `--average-period` (20) | `MINUTE`, dukascopy, continuous |
| `sma` | `--fast-period` (9), `--slow-period` (21) | `MINUTE`, dukascopy, continuous |
| `hma` | `--hma-period` (16), `--direction` (`BUY`) | `MINUTE_30`, dukascopy, continuous |
| `ema-hma` | `--long-period` (200), `--short-period` (20), `--hma-period` (16) | `MINUTE_5`, dukascopy, continuous |
| `multiple-hma` | `--hma-period` (20), `--long-term` (`HOUR_4`); `--time-frame` is the signal timeframe | `MINUTE_30`, dukascopy, continuous |
| `donchian` | `--entry-lookback` (20), `--exit-lookback` (10) | `HOUR`, snapshot, research |
| `grid` | `--ema-period`, `--grid-lower`/`--grid-upper` or `--grid-lookback`, `--grid-intervals`, `--level-size`, `--max-position` | `HOUR`, dukascopy, grid |

See [historical backtesting](backtesting.md), the
[framework guide](backtesting-framework.md) and
[grid backtesting](grid-backtesting.md) for the common options.

## Removed commands and imports

**This is an intentional backward-incompatible cleanup.** Issue #51 removed the 13
`trading-bot-*` console commands and the 17 files in `scripts/`; issue #18 had already
removed the [root-level modules](#removed-root-level-modules). They only forwarded to
the implementations below, which keep their arguments, defaults, safety checks and
behavior. There are no aliases or deprecation shims: an old command is now "not found"
and an old import raises `ModuleNotFoundError`.

After updating a checkout, run `uv sync --locked` once (add `--extra discord` if you use
it). This also uninstalls the old commands from the environment. Then update your own
shell aliases, service files, schedulers and imports. As with any update, stop bots that
run from that checkout first.

| Removed command | Replacement |
| --- | --- |
| `trading-bot-hma` | `tb-trade --strategy hma` |
| `trading-bot-sma` | `tb-trade --strategy sma` |
| `trading-bot-ema-hma` | `tb-trade --strategy ema-hma` |
| `trading-bot-multiple-hma` | `tb-trade --strategy multiple-hma` |
| `trading-bot-moving-average` | `tb-trade --strategy moving-average` |
| `… --REAL` / `… --real` on any of the above | `tb-trade --strategy NAME --REAL` |
| `trading-bot-hma --backtest …` | `tb-backtest --strategy hma …` (without `--backtest`) |
| `trading-bot-backtest`, `scripts/backtest.py` | `tb-backtest` |
| `trading-bot-check-offline`, `scripts/check_offline.py`, `scripts/test_offline.py` | `tb-check-offline` |
| `trading-bot-check-environment`, `scripts/check_environment.py` | `tb-check-environment` |
| `trading-bot-demo-readonly`, `scripts/demo_readonly.py` | `tb-demo-readonly` |
| `trading-bot-diagnose-demo-auth`, `scripts/diagnose_demo_auth.py` | `tb-diagnose-demo-auth` |
| `trading-bot-demo-roundtrip`, `scripts/demo_roundtrip.py` | `tb-demo-roundtrip` |
| `trading-bot-live-preflight`, `scripts/live_preflight.py` | `tb-live-preflight` |
| `trading-bot-ping`, `scripts/ping_service.py` | `tb-ping` |

All other options are the same. `trading-bot-hma --backtest` accepted the underscore
spellings `--hma_period` and `--time_frame`, and so does `tb-backtest`.

| Removed import | Canonical import |
| --- | --- |
| `scripts.backtest` | `trading_bot.tools.backtest` |
| `scripts.check_environment` | `trading_bot.tools.check_environment` |
| `scripts.check_offline` | `trading_bot.tools.check_offline` |
| `scripts.demo_readonly` | `trading_bot.tools.demo_readonly` |
| `scripts.demo_roundtrip` | `trading_bot.tools.demo_roundtrip` |
| `scripts.diagnose_demo_auth` | `trading_bot.tools.diagnose_demo_auth` |
| `scripts.integration_roundtrip` | `trading_bot.tools.roundtrip` |
| `scripts.live_execution` | `trading_bot.risk.live_execution` |
| `scripts.live_preflight` | `trading_bot.tools.live_preflight` |
| `scripts.live_risk` | `trading_bot.risk.live_risk` |
| `scripts.network_errors` | `trading_bot.api.network_errors` |
| `scripts.ping_service` | `trading_bot.tools.ping_service` |
| `scripts.strategy_costs` | `trading_bot.risk.strategy_costs` |
| `scripts.strategy_defaults` | `trading_bot.config.strategy_defaults` |
| `scripts.test_offline` | `trading_bot.tools.check_offline` |
| `scripts.trade_reconciliation` | `trading_bot.risk.trade_reconciliation` |
| `scripts.trading_config` | `trading_bot.config.trading_config` |

The registry's descriptive `Strategy.legacy_commands` field was removed as well.

### Entry points that remain

These have no `tb-*` command of their own, or are implementations rather than aliases:

| Entry point | Why it remains |
| --- | --- |
| `uv run test.py` | The order-capable [DEMO order test](integration-testing.md#demo-order-test-testpy) |
| `uv run python -m trading_bot.tools.history_probe` | Authenticated, read-only broker-history diagnostic |
| `uv run src/trading_bot/strategies/donchian.py --backtest` | Donchian run that prints only and saves no report files, used by the [Donchian study](../research/donchian/README.md); otherwise use `tb-backtest --strategy donchian` (same numbers) |
| `uv run python -m trading_bot.backtesting.study_data`, `….donchian_study` | Reproduce the Donchian study |
| `python -m trading_bot.strategies.NAME`, including `hma --backtest` | The strategy `main()` that `tb-trade` calls; use `tb-trade` and `tb-backtest` |
| `research/*/*.py` | Study reproduction scripts |

### Removed root-level modules

The 14 root-level compatibility modules were removed (issue #18). They only
re-exported `trading_bot` modules, so the replacements below run the same code with
the same arguments and defaults. Running or importing the old files is no longer
supported. `test.py` remains in the root; since issue #20 it is the DEMO-only
[order test](integration-testing.md#demo-order-test-testpy).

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

| Removed import | Canonical import |
| --- | --- |
| `from TradingApi import TradingApi` | `from trading_bot.api.client import TradingApi` |
| `tradingPosition` | `trading_bot.api.models` |
| `colors`, `scheduler` | `trading_bot.utils.colors`, `trading_bot.utils.scheduler` |
| `import indicators` | `from trading_bot.strategies import indicators` |
| `from sma import calculate_sma` | `from trading_bot.strategies.sma import calculate_sma` |
| `main`, `hma`, `ema_hma`, `multiple_hma` | `trading_bot.strategies.moving_average`, `.hma`, `.ema_hma`, `.multiple_hma` |
| `ping_service`, `test_api_key`, `test_live_api`, `test_strategy` | `trading_bot.tools.ping_service`, `.demo_roundtrip`, `.live_preflight`, `.history_probe` |

`tb-trade` adds no new strategy behavior. A strategy's own `main()` and
`tb-trade --strategy NAME` pass identical parsed arguments to the identical
startup function. Offline tests check this for every strategy, also through the
installed `tb-trade` executable. `test.py` is not a strategy or a unit test: it places one
real DEMO BUY 100 EURUSD order and verifies it. Its former options (`--REAL`/`--real`,
`--symbol`, `--size`, `--account`, the LIVE limits) were removed in issue #20.

## Architecture

```text
tb-trade (tools/trade.py)            tb-backtest (backtesting/cli.py)
   │  validates selection/mode            │  existing parser, options, defaults
   ▼                                      ▼
strategies/registry.py  ◄── capability table ──►  backtesting/adapters.py (ADAPTERS)
   │  "trading_bot.strategies.hma:main"            simulation parameters/defaults
   ▼  (imported only on dispatch)                 ▼
strategies/<name>.py main()  ──►  config/trading_config.create_trading_api ──► risk/, api/
```

- **Registry.** `registry.STRATEGIES` explicitly declares each strategy: key,
  name, supported modes (`demo`, `live`, `backtest`), the `module:function` of
  its existing trading `main()`, and its backtest adapter key.
  Construction rejects inconsistent records. For example, LIVE without DEMO, a
  trading mode without an entry point, a backtest without an adapter, and an entry
  point outside `trading_bot.strategies` are all refused. Lookup is by registered
  key only; user input never becomes an import path.
- **Lazy loading.** The registry module imports nothing from the project, so help,
  listing and rejected commands load no strategy or broker module. A strategy
  module loads only when `tb-trade` dispatches to it. `tb-backtest` never imports
  `trading_bot.api` or `trading_bot.risk`.
- **Single sources of truth.** Trading options and defaults stay in each
  strategy's parser and in `config/strategy_defaults.py`. Simulation parameters
  and defaults stay in the backtesting adapters. The registry names those
  implementations and does not copy them. Offline tests fail if the registry's
  backtest set differs from `ADAPTERS`, or if a trading entry is not the strategy
  module's own `main()` (for hma, `trade()`, which calls it).
- **Option overlap.** `tb-backtest` options come from its parser
  (`backtesting.cli.option_names()`, from the public `Action.option_strings`).
  Each strategy's overlap with its trading parser is `Strategy.trading_options`.
  `tb-trade` refuses `option_names() - {--symbol, --size, ...} - trading_options`.
- **Report warnings.** Each backtest adapter declares `online_differences`, which
  every report shows.
- **Mode gate.** `tb-trade` checks the requested mode (`demo`, or `live` with
  `--REAL`/`--real`) against the registry before dispatch. Registering a strategy
  does not grant it a mode.

## Adding a strategy

1. Implement it under `src/trading_bot/strategies/`. For trading, provide a
   `main()` that builds its own `argparse` parser with `add_trading_arguments`
   (plus `add_network_arguments` where it applies). It must authenticate only
   through `create_trading_api` and use the existing risk controls. For
   backtesting, provide a pure strategy class.
2. Add one `Strategy(...)` entry to `STRATEGIES` in `registry.py`. List only the
   modes that already work. Declare in `trading_options` the trading options that
   tb-backtest also defines with the same meaning. Use `{DEMO}` alone until LIVE is reviewed, because
   `tb-trade` then refuses `--REAL` for it.
3. For backtesting, put the signal rule in a broker-free module
   (`strategies/indicators.py` or `strategies/signals.py`) and call it from both
   the online loop and a candle strategy class in `backtesting/strategy.py`. Then
   add a `StrategyAdapter` to `ADAPTERS` in `backtesting/adapters.py`, using the
   same key. `tb-backtest` picks it up automatically, including options it shares
   with other strategies (see [the framework guide](backtesting-framework.md)).
4. Declare the adapter's `online_differences`: every way its online candles,
   orders or limits differ from the simulation. Add offline tests, update the
   capability matrix in this document and the README, and add the strategy to the
   [safety comparison](trading-safety.md#safety-capabilities-by-strategy). The registry tests show which expectations to extend.

No executable wrapper, root-level script or new console-script entry is needed.
The strategy is available as `tb-trade --strategy NAME` and/or
`tb-backtest --strategy NAME` as soon as it is registered.
