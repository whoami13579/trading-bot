# Methodology

Questions, definitions and limits of the issue #17 measurements. Results are in
[RESULTS.md](RESULTS.md), commands in [README.md](README.md).

## What was measured

At each candle boundary, the newest candles were requested from Capital.com **DEMO** at fixed
offsets (+2, +5, +10 … +300 s), and every response was recorded. Each just-completed candle is
compared with its **reference**: the newest later reading of the same candle.

| Run | Period (UTC) | Series | Use |
|---|---|---|---|
| trial | 2026-12-15 06:43–06:55 | 4 | Tests the harness. Not in any table |
| `pilot` | 2026-12-15 07:11–08:41 | 11 | Exploration. Suggested the hypotheses, so it cannot confirm them |
| `expanded` | 2026-12-15 08:42 – 2026-12-16 10:12 | 35 | **Every published number**, unless stated |

The expanded run covers EURUSD, GBPUSD, AUDUSD, EURJPY, GOLD, US500 and AAPL in MINUTE_5,
MINUTE_30, HOUR and HOUR_4. MINUTE covers EURUSD, AUDUSD, GOLD and US500; MINUTE_15 covers EURUSD,
GOLD and US500. The offsets per timeframe are in [config/expanded.json](config/expanded.json).

## Definitions

- **Boundary**: the moment a candle completes. One instrument, one timeframe and one boundary give
  *one* observation, however often the candle is read. Repeated reads are never counted as
  independent observations.
- **Offset**: the planned delay after the boundary. The exact request and response times are
  recorded and used for every latency. They come from the local clock, which was compared with the
  broker's every 10 minutes and steps back by 0.5 s about every three hours; `summary.json` gives the
  bounds. Latencies are therefore uncertain by roughly half a second.
- **Baseline**: the read at +5 s. Production wakes at +2 s and reads its history at about +4 to
  +5 s.

What a read can say about a completed candle:

| Class | Meaning |
|---|---|
| `final` | All eight bid/ask OHLC values equal the reference |
| `stale` | Correctly joined, but some values differ: final ticks are missing |
| `shifted` | The ask prices belong to the neighbouring candle (`ask_older`, `ask_newer`); bid prices are right |
| `absent` | The completed candle is not listed: late publication |

Kept apart from these: the **next (forming) candle** is not listed yet, which is normal shortly after
a boundary, and a **closed market**, where no candle exists at all. Closed periods are counted
(`boundaries_without_candle`) and are not failures. Failed and missed requests are counted too.

## The reference is checked, not assumed

"Settled" means *no later reading disagreed*, not that the broker guarantees it.

- Only readings made at least 28 s into the series' period qualify, and shifted responses are dropped.
- `candle_summary.csv` counts changes between readings made 120 s or more after completion.
- `reference_consistency.csv` rebuilds every longer candle from MINUTE_5 reference candles, which were
  read separately, and compares the two.

## Time to stabilization

The broker's value can only be seen when it is read, so each stabilization time is an **interval**:
after the start of the last wrong read, and by the end of the first read from which all are right.
A candle still wrong at its last read is right-censored (shown as `inf`). Quantiles are given as the
quantile of the lower and of the upper ends. Nothing is interpolated. P95 needs at least 20 candles
and P99 at least 100 to mean anything.

Proportions have 95% Wilson intervals. Signal disagreement has a bootstrap interval that resamples
whole boundaries, because instruments read at the same moment are not independent. Wilson intervals
of pooled instruments do not allow for that and are somewhat too narrow.

## Signal replay

The production functions are called unchanged: `completed_closes`, `completed_history`,
`newest_opens`, `hma_signal`, `two_ema_signal`, `multiple_signal`, the side and target rules, and the
moving-average startup wait. A signal from a recorded read is compared with the signal from settled
candles, and both are replayed as sequential positions.

Most recorded responses hold 6 to 61 candles, not the 48 to 211 that a strategy requests. The older
candles are filled in from the reference, and **shifted as the response was**. Full-depth recordings
support this: every shifted response with 61 or 201 candles was shifted throughout. Multi-timeframe
decisions use the long-timeframe read only when that candle completes at the boundary; otherwise
the settled long history is used.

No order, price, spread, slippage or profit is simulated. "Signal differs" is not a loss estimate.

## Mitigation comparison

Each policy receives recorded reads one at a time and can stop. It never receives a later read or the
reference, and a test enforces this. A policy that would have made a read that was not recorded is
**not evaluated** at that boundary, rather than guessed.

- `mitigation_comparison.csv`, sample `own`: every boundary at which that policy can be evaluated.
  Sample `common`: only boundaries at which all policies can. Compare policies in `common`; look
  at coverage in `own`.
- `timeframe_policies.csv`: the same policies judged on the candle alone, without a signal. It
  includes the 4-hour boundaries that the replay could not use.
- **Chronological split.** Adaptive delays are chosen on the first half and judged on the second
  (`evaluation`). No other policy has a fitted parameter, except
  `fixed_30s_hours_60s`, whose two constants were chosen after all results were seen.
- **`fresh` split.** Interim reports looked at the data up to 2026-12-16 02:32:30 UTC. Later data was
  unseen when the last two hypotheses were written ([HYPOTHESES.md](HYPOTHESES.md)).

Policy names: `fixed_20s` reads once at +20 s. `match2_5_10_15` reads at those offsets until two
consecutive reads agree, and skips after the last. `match1_…_complete` accepts the first read that passes
the checks. The checks use only the response:

| Suffix | A read is accepted when |
|---|---|
| `sides` | fewer than two candles have ask below bid |
| `forming` | the next candle is listed |
| `history` | the older candles equal those of a read made before the boundary |
| `complete` | `forming` and `sides` |
| `complete_wide`, `sides_wide` | `complete` or `sides`, judged on at least 201 candles (reconstructed where fewer were recorded) |
| `complete_history` | `forming` and `history` |

## Safety of the collection

- Only DEMO. Every HTTP exchange passes one guard, which permits the login (`POST /session`) and six
  listed reads on the DEMO host. Anything else is refused before it is sent, and the process
  then sends nothing more.
- One collector at a time (file lock, not process names), at most 7.5 requests/s against the
  documented 10/s, a request budget, and a fixed end time.
- A read that is too late for its offset is recorded as missed, never made late and relabelled.
- Raw data stays in the git-ignored `.cache/`. Only aggregates without account data are committed.

## Limits

- **25.5 hours of one Tuesday and Wednesday**, from one machine and one network. No weekend, weekly
  reopening or major news event was targeted.
- **DEMO only.** LIVE may publish differently. This was not tested.
- HOUR_4 has six boundaries per instrument, and instruments share those moments. Treat it as about
  six independent observations.
- Offsets are coarse. An event between two reads is only known to that interval.
- `moving-average` and `sma` use MINUTE series, which were not read after +30 s.
- The broker's internals are not visible. The explanation of the shift is an inference from its
  pattern.
