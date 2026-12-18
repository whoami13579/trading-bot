# Backtesting the order-capable strategies

Every strategy that `tb-trade` can run also has a historical backtest:

```bash
uv run tb-backtest --strategy moving-average
uv run tb-backtest --strategy sma
uv run tb-backtest --strategy hma
uv run tb-backtest --strategy ema-hma
uv run tb-backtest --strategy multiple-hma
uv run tb-backtest --strategy donchian      # historical simulation only
uv run tb-backtest --strategy grid          # historical simulation only
```

This page covers the four strategies that gained a backtest in issue #7:
moving-average, sma, ema-hma and multiple-hma. They run on the
[unified framework](backtesting-framework.md) with the same providers, cache,
coverage audit, Decimal ledger, bid/ask execution, cost options, reports and
reproducibility hashes as HMA. HMA is documented in
[historical backtesting](backtesting.md), Donchian in the
[framework guide](backtesting-framework.md) and Grid in
[grid backtesting](grid-backtesting.md).

## What "equivalent" means here

Three levels must be kept apart:

| Level | moving-average, sma | ema-hma, multiple-hma | hma |
| --- | --- | --- | --- |
| **Signal rule** (same prices in, same BUY/SELL/flat decision out) | equivalent: same functions | equivalent: same functions (`signals.ema_hma_signals`, `signals.multiple_hma_signals`) | equivalent |
| **Candle selection** (which prices go in, and when) | differs: one candle later | equivalent: completed candles both ways (online since #11). multiple-hma: online makes no decision after the weekend reopening until the first new long-term candle completes | equivalent: completed candles both ways |
| **Position and execution** (what the account holds afterwards) | same intended positions (stop-and-reverse both ways); **fills differ**: online uses two confirmed orders, and can end flat when a close is unconfirmed in time or a LIVE limit forbids the entry | equivalent position rule | equivalent position rule |
| **LIVE limits** (`--max-orders`, risk limits, broker stop) | not simulated | not simulated | not simulated |

Signal equivalence is tested. It does **not** imply that a backtest reproduces
what a DEMO or LIVE account would hold, pay or earn. Every backtest report of an
order-capable strategy lists its differences under `online_differences` in
`report.json`. It also prints them at the top of the terminal report and shows
them in `equity.html`. Donchian and Grid have no online mode, so their reports
carry no such section.

### One rule implementation for trading and backtesting

The signal rules live in broker-free modules:

- `trading_bot.strategies.indicators`: SMA, EMA, HMA, `hma_signal`, and the extracted
  `two_ema_signal` and `multiple_signal`.
- `trading_bot.strategies.signals`: `moving_average_side`, `price_side`, `sma_side`,
  the position rules `reversal_target` and `agreement_target`, and every default
  period and timeframe.

The online strategies call these same functions and import their defaults from
`signals`, so the defaults cannot drift apart. The backtest classes in
`trading_bot/backtesting/strategy.py` only convert completed candles into the
price lists that the online code reads.

Online behavior is unchanged. The extracted functions compute the former
expressions exactly, as the offline tests confirm. The tests also drive each
unchanged online loop with a mocked broker and check that every online decision
equals the backtest rule on the same prices (`tests/test_strategy_backtests.py`,
`OnlineEquivalenceTests`). The tests in `tests/test_execution_assumptions.py`
pin where execution and candle selection differ.

## Strategy rules, parameters and defaults

Prices are Capital.com **ask** prices online. Backtests use the ask side of
Dukascopy bid/ask candles and the indicative price for Yahoo data.

### moving-average

| Item | Online (`moving_average.py`) | Backtest |
| --- | --- | --- |
| Input | Open ask of the newest 20 one-minute broker candles at each one-minute boundary (the newest has just started) | Open ask of each completed candle, last 20 |
| Rule | Newest price > mean → BUY; < mean → SELL; equal → no order | Same function (`moving_average_side`) |
| Position | Enters the side when flat (broker-verified, owned); a reversal closes the owned position, waits for broker confirmation, then opens the new side (#10) | Stop and reverse into the new side; hold otherwise |
| Parameters | none (20 and `MINUTE` are fixed) | `--average-period` (20), `--time-frame` (`MINUTE`) |
| Warm-up | 20 candles each boundary; no decision until the newest open first crosses the mean | 20 completed candles |

### sma

| Item | Online (`sma.py`) | Backtest |
| --- | --- | --- |
| Input | Open ask of the newest 21 one-minute broker candles at each one-minute boundary | Open ask of each completed candle, last 21 |
| Rule | SMA(9) > SMA(21) → BUY; < → SELL; equal → no order | Same rule (`sma_side`) |
| Position | Same as moving-average | Stop and reverse; hold otherwise |
| Parameters | none (9, 21 and `MINUTE` are fixed) | `--fast-period` (9), `--slow-period` (21; must exceed fast), `--time-frame` (`MINUTE`) |
| Warm-up | 21 candles each boundary | 21 completed candles |

### ema-hma

| Item | Online (`ema_hma.py`) | Backtest |
| --- | --- | --- |
| Input | Close ask of the newest 200 candles **completed** by each 5-minute boundary, from one read of 201 (the newest may be forming and is discarded); missing, malformed, misaligned or short history skips the cycle | Close ask of completed candles |
| Trend | EMA(20) < EMA(200) over exactly 200 closes → SELL, else BUY | Same function (`signals.ema_hma_signals` → `two_ema_signal`) over the same window |
| Trigger | HMA(16) slope over the newest 48 of those closes: rising → BUY, else SELL | Same function (`hma_signal`) |
| Position | Disagreement → close; agreement → open the agreed side only when flat; an existing position is held, even an opposite one | Same rule (`agreement_target`) |
| Parameters | `--long_period` (200), `--short_period` (20), `--hma_period` (16), `--time_frame` (`MINUTE_5`), `--days`; same period rules as the backtest, and max(long, 3 × HMA) ≤ 999 (one Capital.com request of at most 1,000 candles), checked before login | `--long-period`/`--long_period`, `--short-period`/`--short_period` (must be shorter), `--hma-period`/`--hma_period`, `--time-frame`/`--time_frame`; no request limit |
| Warm-up | max(long, 3 × HMA) = 200 completed candles, or the cycle is skipped | max(long, 3 × HMA) = 200 completed candles |

As in the online code, EMA(200) over exactly 200 closes equals its SMA seed.

### multiple-hma

| Item | Online (`multiple_hma.py`) | Backtest |
| --- | --- | --- |
| Signal timeframe | `--short_term` (`MINUTE_30`): HMA(20) slope over the newest 60 **completed** closes (read 61) | `--time-frame` (`MINUTE_30`), same `hma_signal` |
| Long-term vote | the newest 210 `--long_term` (`HOUR_4`) broker candles **completed** by the boundary (read 211): six SMAs and six EMAs (10/20/30/50/100/200) against the latest close, plus an HMA(27) slope. Sum > 1 → BUY, < −1 → SELL, otherwise "Neutral" | Same function (`multiple_signal`) over the last 210 **completed** long-term candles |
| Position | Same agreement rule as ema-hma; "Neutral" never agrees, so it closes | Same rule (`agreement_target`) |
| Parameters | `--hma_period` (20; 2 to 333, so 3 × HMA + 1 fits one 1,000-candle request), `--short_term`, `--long_term` (a candle timeframe up to `DAY` and a whole multiple of `--short_term`, **equal allowed**), all checked before login, `--days` | `--hma-period`/`--hma_period`, `--long-term`/`--long_term` (a whole multiple **≥ 2** of `--time-frame`), `--time-frame` |
| Warm-up | 210 completed long-term and 60 completed signal candles, or the cycle is skipped | max(3 × HMA, ratio × 212) signal candles: 1,696 30-minute candles for 4H (about 7 calendar weeks) |

**Multi-timeframe alignment.** Long-term candles are aggregated from the
completed signal-timeframe candles already in the decision window. They use the
UTC-aligned OHLC rule of the snapshot frames (`calendar.completed_groups`). A
long-term candle is used only if:

- it had **fully closed** by the decision time, which is the close of the newest
  signal candle, so a 4H candle closing at 04:00 is first used by the decision at
  04:00 and never at 03:30;
- every constituent slot that the FX calendar expects to trade is present. A
  candle with a missing constituent is excluded and never filled. Weekend-edge
  candles count as complete when only their closed-market slots are absent.

If fewer than 210 such candles exist, no decision is made and the position is
held. This matches the online strategy, which skips the cycle when fewer than
210 long-term candles have completed.

Online (#11), the broker's own long-term candles are used, and only those
completed by the cycle boundary: with the defaults, at 10:30 UTC the newest
eligible HOUR_4 candle is 04:00–08:00, reused at 11:00 and 11:30, and 08:00–12:00
is first used at 12:00. On Capital.com DEMO (read-only, 2026-12-11), HOUR_4
candles were UTC-aligned (00, 04, …, 20) and equal to this aggregation of the
30-minute ask candles, open and close, including the partial Friday 20:00 and
Sunday 20:00 candles.

## Execution assumptions and known differences

All four strategies run on the **continuous** execution model by default. A
completed-close decision fills at the next observed open at the ask (BUY) or bid
(SELL), with no forced liquidation at the end. Optional commission, slippage and
financing assumptions apply, and unconfigured costs are reported as unmodeled.
`--execution-model research` also works; `grid` does not.

### 1. Reversals (moving-average, sma): same positions, different fills

The backtest **closes and reopens** on every signal change (stop and reverse), the
intent of these strategies. Online, both run the
[shared single-position execution](shared-execution.md#stop-and-reverse-issue-10)
with its `STOP_AND_REVERSE` policy (issue #10). The owned position is closed by
its deal ID. The broker must confirm it `FULLY_CLOSED` and the position list must
no longer show it. Only then is the opposite side opened. What an account holds
after each completed transition:

| Run | After BUY, SELL, BUY, SELL signals (size 100) | Verified by |
| --- | --- | --- |
| Backtest | +100, −100, +100, −100 | `ReversalExecutionTests` |
| DEMO, netting or hedging account | +100, −100, +100, −100, one position at a time; identical requests in both modes (open, close, open, close, …) | mocked netting and hedging accounts; DEMO netting account ([report](reversal-validation-report.md)) |
| LIVE, `--max-orders 1` (default) | +100, then the SELL signal closes it and the run stops **flat** (`reversal_entry_not_permitted`) | real LIVE gate, mocked broker |
| LIVE, `--max-orders N` | as DEMO for the first N − 1 reversals; the next one closes and stops flat | real LIVE gate, mocked broker |

History: before issue #9 the online strategies sent one opposite market order
without closing. A netting DEMO account went flat (net 100, 0, 100, 0). A hedging
DEMO account accumulated offsetting positions (1, 2, 3, 4). LIVE stopped at that
order inside the gate. PR #14 (issue #9) stopped trading at the first reversal
instead. Both behaviors are gone.

Remaining differences, which the report warning still states:

- **Fills.** The simulation fills the close and the new entry at the same next
  open. Online they are two market orders, sent after the close is confirmed
  (5–6 s apart in the DEMO validation, including session revalidation), so each leg pays its own spread and
  slippage at its own price.
- **Unconfirmed or refused reversals.** When the closure is not confirmed while
  the signal is valid, that signal opens nothing. The online run is flat until
  the next fresh decision, where the simulation is already reversed. LIVE limits
  (`--max-orders`, charges, exposure, loss) can also leave it flat and stopped.
- **Transaction costs:** a reversal is two executed legs in both, close plus open
  (for N signals: 2N − 1 legs), but online leg prices and costs are the broker's.
- **P&L:** realized and unrealized P&L follow the simulated fills. They are not
  an estimate of any account's result.

### 2. Candle selection: timing differs for moving-average and sma only

| Strategy | Online input at a decision | Backtest input |
| --- | --- | --- |
| moving-average, sma | at each one-minute boundary (+2 s): the open ask of the candle that has just started (previously polled every 60 s, drifting) | the same opens of **completed** candles; decides at that candle's close, fills at the next open, one candle later |
| ema-hma | at each 5-minute boundary (+2 s): the newest 200 and 48 **completed** candles (`completed_closes`), stale and missing candles skipped (#11) | the newest 200 and 48 **completed** candles |
| multiple-hma | at each 30-minute boundary (+2 s): the newest 60 completed 30-minute candles and the newest 210 broker 4H candles **completed by the boundary** (#11) | completed 30-minute candles, and only 4H candles that had fully closed with no missing constituent |
| hma | completed candles (`completed_closes`), with stale and missing candles skipped | completed candles |

The backtest never uses a candle, or a higher-timeframe candle, before it has
closed. Look-ahead is not introduced to imitate the online timing. Since #11 the
online ema-hma and multiple-hma use completed candles too, so given the same
completed candles they decide identically (`OnlineEquivalenceTests`,
`test_completed_candle_signals.py`). `FormingCandleTests` keeps showing that the
forming candle the broker returns would have changed real EMA-HMA decisions.

Remaining multiple-hma differences (its report warning):

- online reads the broker's long-term candles, the simulation aggregates
  signal-timeframe candles and drops a bucket with a missing constituent. A
  broker candle cannot reveal a missing constituent;
- after the weekend reopening, online makes no decision until the first long-term
  candle of the new session has completed (Sunday 22:30–23:30 UTC in winter with
  the defaults, from 21:30 in summer), because the candle it expects does not
  exist. The simulation already decides from Friday's last long-term candle.

Timeframe compatibility: online accepts `--long_term` equal to `--short_term`
(backward compatible); the backtester requires at least twice the signal
timeframe and refuses equal timeframes. Such online configurations cannot be
evaluated with the existing multiple-hma backtester, and signal equivalence is
claimed only for configurations both support.

Strict alignment (ema-hma and multiple-hma, online): every selected candle must
start on its UTC timeframe grid and the newest completed one must be exactly the
expected candle for the boundary; a misaligned timestamp skips the cycle
(`misaligned_candle_data`). Gaps between aligned candles (weekends, holidays) are
allowed. hma keeps its previous selection rule.

A completed candle's close is the broker's at the time of the read (+2 s by
default); a tick published later for that interval is not seen, as for hma. The
opt-in [candle settle delay](shared-execution.md#candle-settle-delay-issue-17)
(issue #17) moves the read later, closer to the settled history the backtests use.
Backtests themselves are unchanged and still fill at the next open.

#### Synthetic two-hour inputs

Online and historical aggregation use the same UTC intervals. Each pair opens
at the first hour's open, sets its high and low from the extrema of both hours,
and closes at the second hour's close. For Capital.com and Dukascopy this is
calculated independently for the bid and ask. The Capital.com reader requires
complete, valid bid and ask OHLC for both hours. Yahoo supplies indicative OHLC.
Capital.com documents the `lastTradedVolume` response field without specifying
whether it can be summed across candles, so two-hour bars leave volume absent.
[Capital.com historical-price reference](https://open-api.capital.com/#tag/Prices)

A decision can use a pair only after both hours have ended and the source candles
are present at the read. If a source hour arrives late, the current cycle skips
and a later scheduled cycle can use the pair if it is still the expected one.
An already published hour can still be revised by the broker. The
[publication latency study](../research/candle-publication-latency/RECOMMENDATION.md)
covers that issue. Historical providers supply final observations and lack
Capital.com publication timestamps, so ordinary backtests model availability at
interval close. Identical source observations at the same cutoff yield identical
two-hour candles.

With `HOUR_2` as the multiple-hma long-term input, the historical strategy also
requires the expected pair at each decision. A finer signal stream must cover
every aligned slot of both hours. After a weekend, holiday, or trading break,
the strategy holds the position until the first full expected pair is available.
Ordinary backtest fills still follow the selected execution model.

With `HOUR_2` as the multiple-hma signal timeframe, two-hour candles alone cannot
supply a longer vote timeframe. In US daylight-saving time the FX week opens and
closes at 21:00 UTC, so its first and last hour have no pair, although the
broker's own `HOUR_4` and `DAY` candles contain them. The backtest therefore loads
the native `HOUR` candles, or derives them from the snapshot's 30-minute candles,
and aggregates both the signal candles and the long-term candles from them. The
long-term history starts with the first signal candle of the decision window and
ends at the decision, as for other signal timeframes. The hourly coverage is
audited separately, so a missing session-edge hour is refused without
`--allow-data-gaps` for downloaded data. The report records these candles and
their fingerprint under `data.signal_source`.

### 3. Not simulated (all order-capable strategies)

- **LIVE limits.** A LIVE run stops at `--max-orders` (default: one opening order
  per process), the other LIVE risk limits and its broker stop. Each
  moving-average/sma reversal uses one opening order. When none is left, the
  reversal only closes and the run stops flat.
- **Process startup.** moving-average waits until the price first crosses its
  average. (The sma artifact of the old rolling list, one price counted twice for
  21 minutes, is gone: each boundary reads the broker's window.)
- **Scheduling.** `--days 5` waits for the market to reopen; historical candles
  exist only while the market trades.
- **Safety machinery.** Order confirmation, ownership, network pauses, stale-cycle
  protection and shutdown are the shared online execution's; see
  [trading safety](trading-safety.md#safety-capabilities-by-strategy).

### 4. Periods fixed online are configurable in the backtest

`--average-period`, `--fast-period` and `--slow-period` default to the fixed
online values. Other values are research settings that the online command cannot
trade.

## Example commands

```bash
uv run tb-backtest --strategy sma --start 2025-09-01 --end 2025-10-01 --slippage-pips 0.1
uv run tb-backtest --strategy moving-average --average-period 30 --lookback-days 7
uv run tb-backtest --strategy ema-hma --long-period 100 --short-period 10 --time-frame MINUTE_15
uv run tb-backtest --strategy multiple-hma --time-frame MINUTE_30 --long-term HOUR_4 \
  --data-source snapshot --start 2025-09-01 --end 2025-10-01
```

Each option belongs to the strategies that declare it. For example,
`--hma-period` applies to hma (default 16), ema-hma (16) and multiple-hma (20),
and any other strategy rejects it with exit status 2. Out-of-range values exit
with status 1 (`Backtest failed`). Both happen before any data is loaded.

## Reference results (EURUSD, September 2025)

Common settings: Dukascopy bid/ask data, 2025-09-01 to 2025-10-01 (UTC, end
exclusive), USD 1,000, 100 EUR units (grid: 100 per level, cap 500), 0.1 pip
slippage per leg, and each strategy's default parameters and timeframe. Spread
comes from the historical bid/ask. Commission and financing are **unmodeled**.
Execution is continuous, including Donchian, whose own default is the research
model on the study snapshot, and grid, which runs on the grid model. The window
lies outside the frozen Donchian holdout (2026-03-27 to 2026-11-01).

| Strategy | Timeframe | Trades | Gross P&L | Net P&L | Return | Max drawdown | Profit factor | Ending equity | Modeled costs |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| moving-average | 1m | 3,819 | 0.6730 | −26.5380 | −2.6538% | 26.8860 | 0.52 | 973.4620 | 27.2095 |
| sma | 1m | 1,663 | −0.1930 | −11.8060 | −1.1806% | 12.4680 | 0.66 | 988.1940 | 11.6115 |
| hma | 30m | 72 | −0.5085 | −1.1280 | −0.1128% | 2.0100 | 0.78 | 998.8720 | 0.6180 |
| ema-hma | 5m | 426 | 0.0360 | −2.9530 | −0.2953% | 4.0350 | 0.75 | 997.0470 | 2.9875 |
| multiple-hma | 30m + 4H | 61 | −0.3370 | −0.7420 | −0.0742% | 1.4460 | 0.82 | 999.2580 | 0.4050 |
| donchian | 1H | 22 | 1.5715 | 1.4380 | 0.1438% | 1.4450 | 1.80 | 1,001.4380 | 0.1320 |
| grid | 1H | 15 | −0.0790 | −0.1670 | −0.0167% | 1.2790 | 0.88 | 999.8330 | 0.0880 |

Amounts are USD. Modeled costs are the executed spread plus slippage; no cash
costs were configured. Trades are closed trades. Net P&L marks an open position
at its liquidation side, and one was open at the end for moving-average, sma,
hma, ema-hma and donchian.

The strategies trade different timeframes and position rules, so these figures
show coverage and costs, not a fair ranking. The one-minute strategies trade
thousands of times, and spread alone exceeds their gross result. These are
default parameters, not optimized ones; they do not indicate future
performance.

| Strategy | data_sha256 | configuration_sha256 |
| --- | --- | --- |
| moving-average | `0133e22249042c17d3005585064cc5c0f592a79f1c4e607c3127c50819e944f4` | `f380de7fd440f482a99e0232d923415b0f0e7df1f73ecb6749845089778bfd92` |
| sma | `1a877cc298772c04e00cc0e85621651cf6772c49714a528b31d4cadc9958bc78` | `59dc5fa17c9cafc15206e0ad702f67e6f6cabee3fb9ad9933986e23c11c38f3c` |
| hma | `63497a33561a413158898a73540f4b385717af74c17e42b229114bd7835799d9` | `360dc2845a785f329b5b6b4a462ecafc393490b17be11bca960a3ab41b1e4772` |
| ema-hma | `373e47533a1823d5e0c130ebd1af1cd1b6b5001ff1b882fd3aad4031c398550c` | `888f1fb4a435c4b71147b74560a0894ac5465d7880f1796bca5ed780c94627f9` |
| multiple-hma | `2a63640f62a4077d2ef4ca6c5652b40e927f335ce6bc14a3a4f41cd4ed57fc3d` | `c98dce197f3bcd33b392c4fa7c849ae2727ea0e7b67b5d9f07ce2753e38723b9` |
| donchian | `84dd463852fa186e0d08a8e986dc14eb44eaa455217dcd853748329cccdd5a76` | `611a1faf25c0d8b6f17fac1e803276afc356b7dc06ddbf9837c263683adad15c` |
| grid | `688b751ab450a48df1aa03f2d9366871d9868c539d5fe4550e55360a5eca3148` | `226352888cb6c3c8d2b9c58ea35d1c7f1c226a8dffcd71f7c91511f989007067` |

Reproduce a row with:

```bash
uv run tb-backtest --strategy sma --symbol EURUSD --data-source dukascopy \
  --start 2025-09-01 --end 2025-10-01 --initial-balance 1000 --size 100 --slippage-pips 0.1
# donchian: add --execution-model continuous; grid: omit --size
```

Rerunning the same command produces an identical report. HMA, Donchian and Grid
produced identical numbers, trades and hashes before and after the issue #7
changes. Reports of the five order-capable strategies now also contain the
explanatory `online_differences` section; it is not part of any hash.

## Limitations

- These are candle-level simulations with no intrabar path, latency or partial
  fills. One-minute results are very sensitive to spread and slippage.
- Long-term candles come from the signal timeframe. With Yahoo data, its weekend
  edges are checked against the Dukascopy FX calendar, so edge candles may be
  excluded.
- The study snapshot holds 30-minute data. One-minute and five-minute strategies
  need `--data-source dukascopy` (or `yfinance`, which keeps only about 7 days of
  one-minute history).
- The differences listed above (reversal semantics, startup artifacts,
  completed-candle timing) are modeling choices. Change them only together with
  their tests and the report warnings (`online_differences` on each adapter).
- #9 (shared online execution), #10 (confirmed online reversals) and #11
  (completed candles online) changed online behavior only, never a simulation.
  #11 moved the indicator windows into shared functions that both call; the
  backtest outputs are byte-identical.
