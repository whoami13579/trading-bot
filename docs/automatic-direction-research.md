# Automatic long/short direction research

Phase 1 of [Issue #24](https://github.com/whoami13579/trading-bot/issues/24). The [research package](../research/auto-direction/README.md) contains the registered plan, source fingerprints, commands, validation ranking, and full comparison tables.

## Existing strategies

Each online strategy defaults to EURUSD and 100 units. All five use the shared single-position engine and resolve a target for positions owned by the current strategy process. Existing historical adapters use a shared continuous simulator with a next-observed-open fill and mark any residual position. The study uses the same ledger with the flat-to-flat research window described below.

| Strategy | Inputs and defaults | Entry, exit and reversal | Supported timeframes and backtest parity |
|---|---|---|---|
| `moving-average` | Latest ask open vs the mean of 20 ask opens | Above targets BUY, below targets SELL, equality holds. Online starts one cycle after the initial mean crossing. An opposite target uses confirmed stop-and-reverse. | Online MINUTE. Backtest defaults to MINUTE and permits alternate analysis intervals and window sizes. It uses completed-candle opens and omits the initial startup crossing. The online poll can include the newest forming candle's open. |
| `sma` | SMA(9) vs SMA(21) of ask opens | Higher fast SMA targets BUY, lower targets SELL, equality holds. Opposite target uses confirmed stop-and-reverse. | Online MINUTE with fixed periods. Backtest exposes both periods and other analysis intervals. Identical opens produce identical directions. The newest online candle's open and next-open simulation can differ in timing. |
| `hma` | HMA(16) slope on completed ask closes, 48-bar request, configured BUY, seven-day online horizon | Upwards slope is BUY. Downward or equal slope is SELL. Matching the configured side opens or holds it, opposite signal closes it. Each configuration can hold only one side. | Online MINUTE, MINUTE_5, MINUTE_15, MINUTE_30. HOUR, HOUR_4 and DAY can be read with a supported explicit schedule override. Backtest accepts all seven candle timeframes and executes at their next observed open. Indicator and configured-side target are shared. |
| `ema-hma` | EMA(20) vs EMA(200) of 200 completed ask closes, ties BUY. HMA(16) slope on 48 closes. Seven-day online horizon. | Matching trend and trigger enter in either side from flat. Disagreement exits. Agreement holds an existing position even when both signals point opposite that position. | Online MINUTE through MINUTE_30 on the same schedule. Backtest accepts all seven timeframes and uses the same completed-close equations. |
| `multiple-hma` | 210 completed HOUR_4 ask closes for the vote, six SMAs and six EMAs at 10/20/30/50/100/200 plus HMA(27) slope. Vote totals above +1 or below −1 are directional. HMA(20) MINUTE_30 trigger uses 60 closes. Five-day online horizon. | Same shared agreement rule as EMA-HMA. Neutral vote disagrees with either directional HMA trigger and closes the position. | Online primary MINUTE through MINUTE_30, with a whole-multiple trend timeframe up through DAY including equal frames. Backtest requires a trend interval at least twice the primary and assembles closed UTC aggregates with complete expected primary slots. Online consumes native broker trend candles. |

For HMA, a WMA weights recent observations linearly. The shared Hull calculation smooths twice the half-period WMA minus the full-period WMA with a square-root-period WMA. The vote gives upward price/average ties a positive vote and a flat HMA slope a negative vote. The EMA initializes from an SMA and uses smoothing factor `2/(period+1)`. Online/backtest signal parity is conditional on equivalent inputs. The backtester also omits online account limits, broker stops, and confirmation latency. See [backtesting adapters](../src/trading_bot/backtesting/strategy.py), [signal rules](../src/trading_bot/strategies/signals.py), [online execution](shared-execution.md), and [completed-candle validation](completed-candle-validation-report.md).

`agreement_target()` holds an existing long on simultaneous SELL/SELL and an existing short on simultaneous BUY/BUY. The research compares the original rules against an explicit reverse-on-opposite-agreement option for EMA-HMA and Multiple-HMA. Multiple-HMA already has a higher-timeframe vote, so it receives no additional gate.

## Hypothesis and research policy

A higher timeframe could reduce countertrend exposure, transaction costs, and drawdown. It could also suppress profitable reversals or leave an old position exposed while conditions change. We compare policies with both manual baselines and direct HMA reversals.

| Condition | Strict agreement | Entry-only |
|---|---|---|
| Flat, primary and trend agree on BUY or SELL | Enter the agreed side | Enter the agreed side |
| Trend goes opposite or neutral while primary still agrees with the held side | Close and stay flat | Keep the existing position |
| Primary reverses while trend still favors the held side, or trends disagree | Close and stay flat | Close and stay flat |
| Both reverse and now agree | Close and take the opposite side at the next eligible open | Close and take the opposite side at the next eligible open |
| Primary neutral with a valid trend | Close and stay flat | Close and stay flat |
| Required inputs missing, stale, or invalid | Skip the decision and preserve the position | Skip the decision and preserve the position |

Entry-only exits a long on a valid SELL trigger and a short on a valid BUY trigger. A valid neutral trigger also exits either side. HMA's existing primary rule maps a flat slope to SELL. In the experimental HMA trend, a flat slope is genuinely neutral. Multiple higher timeframes require both to agree. A valid disagreement is neutral, while a missing input blocks the decision. Polling strategies' gate uses the original target, including a hold at equality. The EMA-HMA gate can restrict an existing target and requires the newest five-minute bucket to be complete.

## Data and evaluation

Both studies use the public [Dukascopy historical export](https://www.dukascopy.com/swiss/english/marketwatch/historical/) with ask prices for signals and matched bid/ask prices for simulation. The checked-in fixtures are suitable for regressions. The Yahoo adapter can retrieve shorter intraday samples with indicative prices and no observed bid/ask spread. The archived Dukascopy data supply the longer common sample and paired quotes. For scoring we reused the prior Donchian public 30-minute snapshot and EURUSD daily bid/ask minute packets. The live Dukascopy API returned HTTP 403 in this environment. Reproduction can reuse the archives, verify the same candle hashes and run without further requests. The main holdout overlaps the earlier Donchian dataset. The rules and ranking for Issue #24 were frozen before these HMA holdout results were computed. This is a chronological HMA holdout on a known market dataset.

| Dataset | Warm-up begins UTC | Training | Validation | Holdout |
|---|---|---|---|---|
| Main 30m archive | 2023-10-12 | [2023-11-01, 2025-01-01) | [2025-01-01, 2025-07-01), [2025-07-01, 2026-01-01) | [2026-01-01, 2026-11-01) |
| Fine 1m packet archive | 2025-09-17 | [2025-10-01, 2025-11-15) | [2025-11-15, 2026-01-01) | [2026-01-01, 2026-03-01) |

Main training for the exploratory HOUR and HOUR_4 primaries starts on 2024-11-19, when the first 48-complete-candle DAY history is available. Alternative indicators and native Multiple-HMA use 2024-02-01 for additional warm-up. Fine data provide exploratory comparisons. The fine holdout overlaps the main holdout, so it provides no independent confirmation. All windows start with USD 1,000 cash, fixed 100 EUR size and simulated 1x leverage. Each window starts flat and ends with an explicitly marked costed liquidation at its last observed close.

| Data | Canonical candle SHA-256 | Source observations and range |
|---|---|---|
| Main | `f7ad8f615eb2dacd9a79417934f99f09a18da32f3c291f37ed605c4db1eda72a` | 38,020 source bars, 2023-10-12 00:00 through 2026-10-30 21:00 UTC, last candle end |
| Fine | `ffb6508626006934c8edaf3aaa62a0cded7dc4c132c77b7a969b5471c79a6014` | 166,459 source bars, 2025-09-17 00:00 through 2026-02-27 22:00 UTC, last candle end |

Base costs use observed bid/ask spread, 0.1 pip adverse slippage per fill, zero assumed commission, and a modeled 5% annualized financing charge for both sides at weekday 17:00 New York rollover. Wednesday counts triple. Stress costs use twice the observed spread, 0.5 pip slippage per fill, and 8% financing. The financing estimate uses entry midpoint notional on a 360-day basis. Exact Capital.com historical CFD spreads, commissions, financing rates, credits, and rollover adjustments are unavailable. Gross P&L uses midpoints, and net deducts spread, slippage, financing, and assumed commission. Win rate and profit factor use net trade P&L. Sharpe uses successive UTC daily equity marks, zero risk-free rate and annualization by √252. Reported max drawdown uses open and close marks. Daily drawdown files use daily marks. Calendar-time exposure includes positions held across closures.

### Causal timing and quality

- The primary signal is calculated at the completed candle boundary. The first available later quote is the next observed bar open. Adjacent candle boundaries can share a timestamp. The causal sequence is close, decision, then next bar open. The terminal valuation is explicitly synthetic.
- HOUR and HOUR_4 use UTC-aligned aggregate closes. At 14:30 UTC the latest standard buckets are 13:00–14:00 and 08:00–12:00. The 12:00–16:00 candle is still forming. A trend stays fixed until a new expected completed bucket becomes available. The 60-second and 30-minute experiments shift higher-timeframe availability only.
- The New York Sunday 17:00–Friday 17:00 calendar accounts for DST and scheduled weekends. Closed-hour slots need no constituent. Missing expected constituents invalidate the aggregate. Unexpected active gaps discard pending decisions in these research windows and keep held positions until a new valid decision. The shared CSV field `cancelled_gap_entries` counts those discarded decisions under this policy, including pending exits and reversals. A scheduled weekend can carry a pending decision to its next observed open. Holidays lacking a verified calendar are treated as gaps. Missing prices are never filled.
- Raw archives and decoded rows are validated before use. Incomplete observed primary candles can supply actual opening quotes but cannot produce an experimental HMA signal. Only complete trend buckets enter indicator history. The latest expected bucket must be valid. Using the last N valid historical candles can extend the wall-clock lookback after gaps. Native Multiple-HMA retains its existing completeness check at 30-minute source granularity. EMA-HMA's native baseline retains observed five-minute candles.
- The main source contained 2,392 sparse 30-minute candles. The study retained 35,628 complete 30-minute, 17,161 complete hourly, 3,843 complete four-hour and 168 complete daily buckets for experimental signals. The [manifest](../research/auto-direction/results/study.json) records the measured coverage. Daily results are especially sensitive to unavailable signals. Exact tick-level order and intrabar drawdown are unobserved.

Issue [#17](https://github.com/whoami13579/trading-bot/issues/17) observed revisions to already-completed Capital.com candles. These finalized Dukascopy candles provide no evidence of the values available when Capital.com originally published a bar. The delay scenarios test a deterministic publication-age assumption on finalized input. They cannot model revisions, broker publication behavior, or delayed primary execution.

## Results

The predefined rank combined validation net P&L, Sharpe, worst drawdown, modeled costs and the worse stressed half. Strict HOUR/HOUR_4 agreement (G-strict) ranked first with an ordinal score of 13. The default BUY baseline ranked second at 14 and lost less in validation, while G-strict ranked better on cost and stress. All nine had at least 30 closed trades in both halves. The selection was recorded in [freeze.json](../research/auto-direction/results/freeze.json) and [ranking.csv](../research/auto-direction/results/ranking.csv) before the holdout.

### Primary holdout

USD figures at 100 EUR per trade, rounded for display. Long and short cells show net P&L and trade count. A dash indicates zero trades.

| ID | Configuration | Val. rank | Gross | Costs | Net | Return % | Max DD | PF | Sharpe | Win % | Trades | Net/trade | Exposure % | Long | Short |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A-B | Default BUY / fixed long | 2 | -8.08 | 6.54 | -14.62 | -1.462 | 16.78 | 0.68 | -3.31 | 28.48 | 632 | -0.023 | 48.43 | -14.62 (632) | — |
| C | Fixed short | 8 | -2.18 | 6.82 | -9.00 | -0.900 | 10.57 | 0.78 | -2.08 | 34.55 | 631 | -0.014 | 50.88 | — | -9.00 (631) |
| D | Direct HMA | 9 | -10.26 | 13.36 | -23.62 | -2.362 | 25.74 | 0.73 | -3.84 | 31.51 | 1263 | -0.019 | 99.31 | -14.62 (632) | -9.00 (631) |
| E-strict | HOUR strict | 6 | -2.99 | 8.37 | -11.36 | -1.136 | 14.61 | 0.79 | -2.29 | 33.37 | 899 | -0.013 | 63.84 | -7.08 (447) | -4.28 (452) |
| E-entry | HOUR entry-only | 7 | -3.44 | 8.38 | -11.82 | -1.182 | 14.99 | 0.79 | -2.38 | 33.52 | 895 | -0.013 | 64.16 | -7.18 (446) | -4.64 (449) |
| F-strict | HOUR_4 strict | 4 | -9.22 | 7.00 | -16.23 | -1.623 | 18.09 | 0.65 | -3.25 | 31.50 | 619 | -0.026 | 54.34 | -10.38 (286) | -5.85 (333) |
| F-entry | HOUR_4 entry-only | 5 | -9.09 | 7.08 | -16.17 | -1.617 | 18.59 | 0.65 | -3.15 | 30.84 | 616 | -0.026 | 55.01 | -10.30 (285) | -5.87 (331) |
| G-strict | HOUR + HOUR_4 strict | 1 | +0.26 | 4.60 | -4.33 | -0.433 | 7.47 | 0.84 | -1.13 | 33.41 | 434 | -0.010 | 37.90 | -2.97 (201) | -1.37 (233) |
| G-entry | HOUR + HOUR_4 entry-only | 3 | -0.04 | 4.61 | -4.65 | -0.465 | 8.21 | 0.83 | -1.17 | 33.41 | 431 | -0.011 | 38.34 | -2.91 (200) | -1.74 (231) |

![Holdout daily equity and drawdown for the three baselines and the frozen selection](../research/auto-direction/results/holdout-equity-drawdown.svg)

G-strict led the primary holdout on net P&L, Sharpe, and drawdown. It improved on the best manual side by $4.66 net and reduced direct HMA drawdown by $18.27. Its $0.26 midpoint gain was smaller than its $4.60 modeled costs. Both sides lost money. HOUR did better than HOUR_4 alone on net P&L, while fixed SELL did better than either single-timeframe filter. A/B share one baseline.

### Publication delay and cost stress

| ID | Base net USD | 60 s delay | 30 min delay | Stressed net USD |
|---|---:|---:|---:|---:|
| A-B | -14.62 | — | — | -24.05 |
| C | -9.00 | — | — | -18.56 |
| D | -23.62 | — | — | -42.61 |
| E-strict | -11.36 | -10.91 | -10.91 | -23.97 |
| E-entry | -11.82 | -11.16 | -11.16 | -24.42 |
| F-strict | -16.23 | -15.93 | -15.93 | -25.76 |
| F-entry | -16.17 | -16.21 | -16.21 | -25.74 |
| G-strict | -4.33 | -4.29 | -4.29 | -10.71 |
| G-entry | -4.65 | -3.97 | -3.97 | -11.01 |

Both delay lengths produce identical results here because primary decisions occur only every 30 minutes and the tested trend boundaries fall on that grid. Any delay above zero and up to one primary cycle defers the next refresh by exactly one decision. The frozen selection skips 2,948 of 10,368 primary decisions at immediate availability and 3,072 under either delay. Its drawdown and net P&L meet the relative comparisons, while the negative stress and delay results fail the advancement rule.

### Parameter, timeframe and strategy exploration

Each row is held-out only. Main rows use the January–October window, and fine rows use January–February. The full metrics, periods and side-level breakdowns are in [holdout.csv](../research/auto-direction/results/holdout.csv), [holdout-sides.csv](../research/auto-direction/results/holdout-sides.csv), [development.csv](../research/auto-direction/results/development.csv) and [development-sides.csv](../research/auto-direction/results/development-sides.csv).

#### HMA periods and alternative trend indicators

| Configuration | Sample | Net USD | Max DD USD | Sharpe | Trades | Long net (trades) | Short net (trades) |
|---|---|---:|---:|---:|---:|---:|---:|
| E-strict-primary-12 | main | -11.83 | 14.30 | -2.43 | 1078 | -6.52 (528) | -5.31 (550) |
| E-strict-trend-12 | main | -11.28 | 14.15 | -2.21 | 986 | -8.19 (499) | -3.10 (487) |
| E-strict-primary-20 | main | -6.92 | 10.17 | -1.34 | 816 | -5.76 (412) | -1.16 (404) |
| E-strict-trend-20 | main | -11.85 | 14.41 | -2.46 | 866 | -6.25 (428) | -5.60 (438) |
| F-strict-primary-12 | main | -15.24 | 16.65 | -3.02 | 762 | -9.20 (343) | -6.04 (419) |
| F-strict-trend-12 | main | -13.87 | 15.98 | -2.92 | 629 | -9.34 (291) | -4.54 (338) |
| F-strict-primary-20 | main | -11.39 | 13.33 | -2.23 | 550 | -8.09 (248) | -3.29 (302) |
| F-strict-trend-20 | main | -16.99 | 19.27 | -3.43 | 609 | -10.54 (283) | -6.46 (326) |
| F-strict-ema | main | -12.93 | 16.06 | -2.66 | 589 | -7.10 (255) | -5.84 (334) |
| F-strict-sma | main | -12.70 | 15.49 | -2.61 | 592 | -7.40 (255) | -5.30 (337) |
| F-strict-price_sma | main | -17.22 | 19.45 | -3.54 | 627 | -7.69 (279) | -9.53 (348) |
| F-strict-vote | main | -12.60 | 15.28 | -2.84 | 552 | -4.67 (230) | -7.94 (322) |

#### Other HMA timeframe combinations

| Configuration | Sample | Net USD | Max DD USD | Sharpe | Trades | Long net (trades) | Short net (trades) |
|---|---|---:|---:|---:|---:|---:|---:|
| MINUTE-BUY | fine | -27.03 | 27.17 | -18.67 | 3771 | -27.03 (3771) | — |
| MINUTE-SELL | fine | -27.38 | 27.51 | -28.34 | 3770 | — | -27.38 (3770) |
| MINUTE-direct | fine | -54.41 | 54.53 | -26.56 | 7541 | -27.03 (3771) | -27.38 (3770) |
| MINUTE-MINUTE_5 | fine | -34.20 | 34.31 | -24.29 | 4439 | -18.01 (2254) | -16.19 (2185) |
| MINUTE-MINUTE_15 | fine | -26.36 | 26.39 | -19.25 | 3872 | -11.69 (1878) | -14.67 (1994) |
| MINUTE_5-BUY | fine | -8.00 | 8.27 | -6.96 | 759 | -8.00 (759) | — |
| MINUTE_5-SELL | fine | -8.57 | 8.99 | -11.35 | 759 | — | -8.57 (759) |
| MINUTE_5-direct | fine | -16.58 | 16.86 | -12.07 | 1518 | -8.00 (759) | -8.57 (759) |
| MINUTE_5-MINUTE_15 | fine | -9.52 | 9.69 | -9.63 | 974 | -4.19 (475) | -5.33 (499) |
| MINUTE_5-MINUTE_30 | fine | -9.44 | 9.87 | -9.39 | 844 | -4.53 (418) | -4.92 (426) |
| MINUTE_5-HOUR | fine | -8.05 | 8.29 | -7.85 | 758 | -3.44 (358) | -4.61 (400) |
| MINUTE_15-BUY | fine | -1.32 | 2.83 | -1.19 | 232 | -1.32 (232) | — |
| MINUTE_15-SELL | fine | -1.85 | 2.69 | -2.40 | 232 | — | -1.85 (232) |
| MINUTE_15-direct | fine | -3.16 | 4.00 | -2.40 | 464 | -1.32 (232) | -1.85 (232) |
| MINUTE_15-MINUTE_30 | fine | -3.15 | 4.31 | -3.00 | 358 | -0.49 (173) | -2.65 (185) |
| MINUTE_15-HOUR | fine | -1.72 | 2.85 | -1.65 | 275 | +0.63 (129) | -2.36 (146) |
| MINUTE_15-HOUR_4 | fine | -0.21 | 2.17 | -0.19 | 202 | +0.09 (83) | -0.30 (119) |
| HOUR-BUY | main | -5.05 | 7.88 | -1.07 | 285 | -5.05 (285) | — |
| HOUR-SELL | main | +0.19 | 3.77 | 0.05 | 285 | — | +0.19 (285) |
| HOUR-direct | main | -4.87 | 10.11 | -0.80 | 570 | -5.05 (285) | +0.19 (285) |
| HOUR-HOUR_4 | main | -4.77 | 7.27 | -0.97 | 324 | -3.96 (154) | -0.81 (170) |
| HOUR-DAY | main | -7.18 | 9.38 | -1.49 | 29 | -5.25 (10) | -1.92 (19) |
| HOUR_4-BUY | main | -7.53 | 9.89 | -1.75 | 70 | -7.53 (70) | — |
| HOUR_4-SELL | main | -2.18 | 6.08 | -0.46 | 70 | — | -2.18 (70) |
| HOUR_4-direct | main | -9.71 | 13.92 | -1.45 | 140 | -7.53 (70) | -2.18 (70) |
| HOUR_4-DAY | main | -7.04 | 8.95 | -1.61 | 17 | -4.70 (8) | -2.33 (9) |

#### Other strategies and reversal variants

| Configuration | Sample | Net USD | Max DD USD | Sharpe | Trades | Long net (trades) | Short net (trades) |
|---|---|---:|---:|---:|---:|---:|---:|
| moving-average-original | fine | -60.08 | 60.08 | -29.53 | 7673 | -29.78 (3837) | -30.30 (3836) |
| moving-average-gate | fine | -28.76 | 28.76 | -23.66 | 3932 | -12.54 (1881) | -16.23 (2051) |
| sma-original | fine | -31.57 | 31.89 | -17.59 | 3288 | -15.44 (1644) | -16.13 (1644) |
| sma-gate | fine | -15.66 | 15.98 | -15.82 | 1825 | -7.26 (885) | -8.40 (940) |
| ema-hma-original | fine | -7.97 | 8.28 | -7.37 | 792 | -3.47 (347) | -4.50 (445) |
| ema-hma-gate | fine | -6.57 | 6.83 | -7.18 | 610 | -2.48 (273) | -4.09 (337) |
| ema-hma-reverse | fine | -8.58 | 8.89 | -7.76 | 797 | -3.77 (348) | -4.81 (449) |
| multiple-hma-original | main | -8.20 | 8.53 | -1.97 | 502 | -5.50 (214) | -2.70 (288) |
| multiple-hma-reverse | main | -8.20 | 8.53 | -1.97 | 502 | -5.50 (214) | -2.70 (288) |

HOUR strict with primary HMA(20) lost $6.92 versus $11.36 with HMA(16). HOUR_4 strict lost $11.39 versus $16.23 on the same change. The period effect is material and all neighbors were negative. EMA, SMA and vote trends improved over the single HOUR_4 HMA filter but also lost after costs. The MINUTE_15/HOUR_4 pair came close to break-even in the two-month exploratory window. HOUR fixed SELL gained $0.19 on 285 trades with Sharpe 0.05. The DAY gates had only 17 or 29 trades and skipped over 90% of attempted signal decisions.

The MINUTE_15 gate reduced the costs and losses of moving-average and SMA, with substantial losses remaining. The original EMA-HMA HOUR comparison combined trend filtering with a stricter latest-primary-candle requirement. The review supplement below controls for that requirement. Explicit reversal worsened EMA-HMA on holdout, and Multiple-HMA's holdout trades and metrics were the same with either rule. Its validation results were slightly worse with explicit reversal. Preserve the existing agreement behavior and avoid a redundant Multiple-HMA filter.

### Market conditions and robustness

| Period | EURUSD return | Annualized daily volatility | Market | Default BUY net | Direct HMA net | G-strict net |
|---|---:|---:|---|---:|---:|---:|
| Training, Nov 2023–Dec 2024 | −2.20% | 5.69% | Bearish, high | −9.64 | −16.92 | −3.42 |
| Validation 1, Jan–Jun 2025 | +13.87% | 8.70% | Bullish, high | +2.96 | −8.42 | −1.43 |
| Validation 2, Jul–Dec 2025 | −0.50% | 5.48% | Sideways, high | −3.11 | −5.67 | −1.89 |
| Holdout Jan–Mar 2026 | −1.51% | 6.79% | Sideways, high | −4.28 | −6.49 | +0.23 |
| Holdout Apr–Jun 2026 | −1.53% | 5.06% | Sideways, low | −5.45 | −9.99 | −1.60 |
| Holdout Jul–Sep 2026 | −0.44% | 3.96% | Sideways, low | −2.77 | −4.85 | −1.42 |
| Holdout Oct 2026 | −0.77% | 3.87% | Sideways, low | −2.12 | −2.28 | −1.54 |

Regime labels use observed EURUSD ask closes, ±2% price thresholds, and a 5.08% training-quarter median volatility threshold. Holdout P&L is assigned to the exit quarter, including financing and any earlier entry costs. The holdout covers high and low volatility within sideways price regimes. Bullish and bearish performance remains development-period evidence. The single instrument, the differing cost and volatility regimes, the missing higher-timeframe observations, and the narrow validation ranking margin limit generalization. Testing more configurations increases the chance of a favorable exploratory result. Treat the observed differences as descriptive.

## Implementation decision

Keep Phase 2 on hold. Strict HOUR/HOUR_4 agreement is the candidate to retain for an independent offline check. A new EURUSD period or another FX instrument with verified minute coverage, plus observed or better calibrated spread, financing and candle availability, would test whether its turnover reduction produces positive net returns. The HMA(20) and MINUTE_15/HOUR_4 observations can be registered in a new study before results are viewed. Keep manual BUY and SELL available as current choices.

If subsequent evidence supports an opt-in implementation, propose the same direction and trend arguments for `tb-backtest` and `tb-trade`. The latter would be a future change.

```bash
uv run tb-trade --strategy hma --time-frame MINUTE_30 \
  --direction AUTO --trend-time-frame HOUR_4
```

Manual `--direction BUY` and `--direction SELL` retain configured-side semantics. AUTO would validate an allowed higher timeframe and request sufficient warm-up history within native limits. A single `--trend-time-frame` is enough to start an interface. A separately validated multi-timeframe configuration could support repeated occurrences and require agreement. Run only compatible schedules and keep candle resolution separate from the scheduler. HOUR_2 is unsupported by this branch and belongs to [Issue #25](https://github.com/whoami13579/trading-bot/issues/25). Its future implementation would supply validated UTC aggregates and availability timestamps through the same interface.

- Share signal and target logic between historical and online adapters. Use completed-candle timestamps and validated cached trend state. Map missing, malformed, revised or stale data to a skip, and genuine disagreement to the policy's flat or hold result. Coordinate the publication-age and revision contract with [Issue #17](https://github.com/whoami13579/trading-bot/issues/17) before choosing a fetch or freshness policy.
- Use the existing position ownership and confirmed stop-and-reverse flow. Require full close confirmation and verified absence of the old deal. Revalidate signal freshness and direction before opening the opposite side. The engine rechecks account identity, positions, pending outcomes and LIVE opening limits. Use the existing stale-cycle, network recovery and uncertain-order protections. Keep LIVE risk gates and account-limit checks in their present path.
- Follow [PR #23](https://github.com/whoami13579/trading-bot/pull/23). Concise output can show trend timeframe and direction, primary signal and next run. Verbose output can show completed candle timestamps, indicator values, freshness, held side, target and decision reason, using existing redaction.
- Treat moving-average and SMA as separate timing work because online uses polled opens. Evaluate EMA-HMA's external filter only if the result improves after fees under equivalent feeds. Preserve Multiple-HMA's existing vote and `agreement_target()` unless a separately validated mode justifies an explicit reversal.

The experimental runner lives under `research/auto-direction` and exercises the existing historical engine only. No production CLI, scheduler or trading defaults were changed, and no brokerage account or order was used.

## PR #26 review supplement

These post-hoc diagnostics reuse the original periods and public data. The original plan, configuration list, ranking, holdout tables, hashes, and selection of G-strict remain in the frozen study. The two controls answer specific questions raised after the holdout was already known. See the [review methodology and reproduction commands](../research/auto-direction/REVIEW.md) and [supplementary results](../research/auto-direction/review-results/).

### EMA-HMA matched control

The former baseline could decide on a sparse latest five-minute candle. The HOUR-filtered run required that candle to be complete. The new matched control applies the same latest-candle check as the HOUR-filtered run and then uses the native target. Both strict arms use the same 200 observed candles for EMA(20/200) and HMA(16), the same existing warm-up and gap rules, and the native agreement rule. Older sparse candles in that trailing input are treated identically. The HOUR filter adds its own availability requirement and agreement with the native target. A missing HOUR value retains the held position.

| Fine-data window | Native net USD | Matched net USD | HOUR-filtered net USD |
|---|---:|---:|---:|
| Training, Oct 1–Nov 15 2025 | −8.99 | −9.02 | −6.96 |
| Validation, Nov 15 2025–Jan 1 2026 | −8.49 | −8.18 | −5.88 |
| Holdout, Jan 1–Mar 1 2026 | −7.97 | −7.99 | −6.57 |

| Holdout configuration | Trades | Costs USD | Exposure | Skipped / 11,609 | Max DD USD | PF | Sharpe | Long net (trades) | Short net (trades) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Native EMA-HMA | 792 | 5.18 | 44.98% | 0 | 8.28 | 0.655 | −7.37 | −3.47 (347) | −4.50 (445) |
| Matched strict primary | 792 | 5.14 | 44.98% | 135 | 8.33 | 0.654 | −7.35 | −3.45 (347) | −4.54 (445) |
| Strict primary + HOUR filter | 610 | 3.77 | 37.52% | 974 | 6.83 | 0.641 | −7.18 | −2.48 (273) | −4.09 (337) |

The HOUR filter still reduced the matched holdout loss by **$1.42**. Modeled costs fell by **$1.38** and midpoint P&L improved by about **$0.04**. The stricter primary rule alone left the trade count and exposure virtually unchanged and increased the loss by about $0.02. The filtered arm's lower profit factor and negative P&L limit the conclusion to a smaller modeled loss. The moving-average and SMA pairs already share their primary signal input and execution stream. The EMA-HMA and Multiple-HMA reversal comparisons change the target rule using the same inputs as their respective original arms.

### Primary HMA availability controls

The two new controls require the same valid primary and available HOUR/HOUR_4 signals as G-strict. On eligible decisions they use their existing fixed-BUY or direct-reversal rules regardless of higher-timeframe direction. The same next-open fill and cost model applies to each row. The main holdout remains January 1 through November 1, 2026 (end exclusive).

| Holdout configuration | Net USD | Max DD USD | PF | Sharpe | Trades | Costs USD | Exposure | Skipped / 10,368 | Long net (trades) | Short net (trades) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Original fixed LONG | −14.62 | 16.78 | 0.676 | −3.31 | 632 | 6.54 | 48.43% | 629 (6.07%) | −14.62 (632) | — |
| Original direct LONG/SHORT | −23.62 | 25.74 | 0.725 | −3.84 | 1,263 | 13.36 | 99.31% | 629 (6.07%) | −14.62 (632) | −9.00 (631) |
| Availability-matched fixed LONG | −15.11 | 17.99 | 0.651 | −3.38 | 545 | 5.67 | 47.21% | 2,948 (28.43%) | −15.11 (545) | — |
| Availability-matched direct LONG/SHORT | −24.49 | 27.68 | 0.699 | −4.06 | 1,089 | 11.66 | 99.25% | 2,948 (28.43%) | −15.11 (545) | −9.37 (544) |
| G-strict HOUR/HOUR_4 | −4.33 | 7.47 | 0.839 | −1.13 | 434 | 4.60 | 37.90% | 2,948 (28.43%) | −2.97 (201) | −1.37 (233) |

Availability matching cut the fixed LONG and direct trade counts by 87 and 174 and lowered their costs by $0.87 and $1.70, respectively. Net results nevertheless worsened by $0.49 and $0.87. A skip holds existing positions, so the direct strategy remained exposed almost continuously. The G-strict decision rule improved on both controls under the same data mask. Its improvement combined better realized midpoint P&L and lower costs, along with lower exposure and turnover. These controls isolate the availability requirement. They leave the effects of directional information and the agreement rule's decision to stay flat intertwined, so the relative improvement is insufficient evidence of predictive value or profitability.

| Skip reason | G-strict immediate and both matched controls | G-strict with 60-second or 30-minute delay |
|---|---:|---:|
| Incomplete primary | 629 | 629 |
| Primary or trend indicator warm-up | 0 | 0 |
| HOUR only unavailable | 359 | 335 |
| HOUR_4 only unavailable | 1,776 | 1,539 |
| Both higher timeframes unavailable | 184 | 246 |
| Blocked only under the publication delay | 0 | 323 |
| **Total** | **2,948** | **3,072** |

The mutually exclusive skip counts are computed at each decision's availability cutoff. In the delayed runs, 323 decisions were blocked that would have been eligible immediately, and 199 previously blocked decisions could use an earlier eligible candle. These are finalized data simulations rather than observations of live broker revisions.

### Artifact validation and conclusion

Previously a missing compressed trade file could be interpreted as zero trades. The runner now writes a valid header for a completed zero-trade run. It validates record and summary schemas, timestamps, trade counts, costs, and net P&L. The regime report aborts when a required summary or ledger is absent or invalid, and publishing validates required holdout ledgers. An exit exactly at the holdout end is attributed to the last regime window.

All nine original primary rows reproduced exactly, as did their per-side results, both selected publication-delay rows, and the original and filtered EMA-HMA rows across their evaluated windows. G-strict's exact base net P&L remains approximately −$4.334998. The matched diagnostics do not change the frozen selection or the recommendation to **keep Phase 2 on hold**.
