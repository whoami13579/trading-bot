# Methodology

Questions, definitions and limits of the issue #17 measurements. Results are in
[RESULTS.md](RESULTS.md), commands in [README.md](README.md). This describes version 2 of the analysis;
[REVIEW_CORRECTIONS.md](REVIEW_CORRECTIONS.md) says what changed and why.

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

## The reference, and how independent it is

"Settled" means *no later reading disagreed*, not that the broker guarantees it.

- Only readings made at least 28 s into the series' period qualify. Readings whose ask prices are one candle off
  are dropped first, and counted (`settled_reads_misaligned`).
- **No candle is judged against its own reading.** Every reference value comes from a later response
  (`reference_from_own_boundary` is 0 in every series).
- **It is not independent of the broker.** All readings come from the same API. `reference_consistency.csv`
  rebuilds longer candles from MINUTE_5 candles, which were requested separately, so it finds reading errors but
  not an error the broker makes in both.
- **Late revision** and **late misaligned response** are different things. A revision is a candle whose own
  settled value changes (`revised_after_120s`). A misaligned response shows a neighbour's ask prices while the
  candle itself is unchanged; those are listed in `late_anomalies.csv`.

## Time to stabilization

The broker's value can only be seen when it is read, so each stabilization time is an **interval**:
after the start of the last wrong read, and by the end of the first read from which all are right.
A candle still wrong at its last read is right-censored (shown as `inf`) and stays in the sample. Quantiles are
given as the quantile of the lower and of the upper ends. Nothing is interpolated.

## Uncertainty

Instruments read at the same moment can fail together. Intervals therefore use the number of **distinct boundaries**
as sample size (Wilson, 95%), however many instruments or decisions share each. For 42 HOUR_4 candles at six
boundaries without a failure the upper bound is 39%; counting candles, it would be 8%. `revision_summary.csv` shows
both. Version 1 used a bootstrap for signals, which gives 0–0% when nothing failed and is no longer used.

The intervals do not cover dependence between successive boundaries, or days unlike the one recorded.

## Five different questions about one decision

| Column | Does it differ from the settled data? |
|---|---|
| `latest_candle_…` | The newest candle the strategy needs: its eight prices, or the bid and ask open for sma and moving-average. Version 1 called this "wrong input" |
| `response_…` | Anything in the recorded response: a candle that is missing, unknown or has another price |
| `input_…` | The prices that reach the indicators, compared **by candle timestamp** |
| `signal_…` | The strategy's signal |
| `target_…` | The position after replaying all decisions in order |

The input is exactly what the production functions select: every completed ask close of the 48 requested (hma), 200
closes (ema-hma), 60 and 210 closes (multiple-hma, where either counts), 21 ask opens (sma) and 20 (moving-average).
A window that ends one candle early therefore differs, even if every price in it is right.

Each rate is a share of *accepted* decisions. `same_signal_rate_all_decisions` is the share of **all** decisions that
were made and have the settled signal, so that skipping cannot look like accuracy. A **skipped** decision is
one the method refused or whose request failed. An **unevaluable** one is missing a recording, and counts
for neither side.

## Signal replay, and what it rests on

The production functions are called unchanged, with a stand-in for the broker that returns the recorded candles.
No order, price, spread, slippage or profit is simulated. "Signal differs" is not a loss estimate.

**Evidence.** A strategy requests 21 to 211 candles. Most recorded responses hold 6 or 22.

| `evidence` | Meaning | Applies to |
|---|---|---|
| `observed` | Every response used held all candles that the strategy *and* the check need | sma, moving-average; ema-hma on EURUSD and GOLD; hma on EURUSD; multiple-hma on EURUSD when both candles complete |
| `reconstructed` | Older candles were filled in from the reference, with ask prices shifted as the response was, or a long history was assumed | The rest, and every 201-candle check on MINUTE |
| unevaluable | A read was not recorded, or too little history is known | |

`observed_decisions` and `reconstructed_decisions` are in every row. `mitigation_by_evidence.csv` evaluates the two
separately. A reconstructed 201-candle window is **not** a verified 201-candle response.

**Four kinds of information** are kept apart:

1. *Order of reads.* A policy receives recorded reads one at a time and cannot see a later one.
2. *Filled-in history.* It comes from the reference, which is later knowledge. This is why order alone did not make
   version 1 free of look-ahead.
3. *What production would know.* Only the response, and for the `history` check an earlier one. Observed
   decisions use nothing else; tests change the later data and require identical decisions.
4. *Judgement afterwards.* The reference decides whether a decision was right, and which boundaries had a candle.

`causal_reconstruction.csv` repeats every reconstruction from responses received **before** the read. All
71,742 came out identical. The reconstructions therefore do not depend on later knowledge, but they
remain an assumption about candles the broker was not asked for.

**Positions.** Both paths start flat and step through the same boundaries. Where a boundary was left out, neither
steps. `replay_gaps` counts those places. The result compares decisions; it is not a continuous trading history.

## Two inputs: multiple-hma

| `timing` | Meaning |
|---|---|
| `shared` | One delay for the decision: every input is read at the same offset, the longest that any completing input needs. This is the proposed design |
| `independent` | Each input has its own delay, as version 1 assumed |

- **Both candles complete:** evaluated at an offset only if both inputs were recorded there. MINUTE_30 has no +75 s
  read, so the +75 s design is unevaluable at these boundaries.
- **Only the short candle completes:** the long history was not requested then. The settled one is assumed and the
  decision is never called observed. `long_history` in `summary.json` counts how often earlier responses already
  contained it.

**Times.** `scheduled_delay` is the intended offset. `measured_latency` is when the last response arrived in the
research, where inputs were read concurrently. `sequential_latency` estimates production, which requests one
history after the other: the recorded durations are added up, and short recordings are charged the median extra
time of a full-size request. `multiple_hma_decisions.csv` also gives the arrival of each input.

## Mitigation comparison

A policy that would have made a read that was not recorded is **not evaluated** at that boundary, rather than
guessed.

- **Sample `common` is the basis for comparing policies:** only boundaries at which all policies can be evaluated
  (except the +75 s designs), so that all are judged on the same decisions. `primary_comparison.csv` is this sample
  for the main policies. Sample `own` has every boundary of one policy and is supplementary.
- **Missing reads are not random.** They cluster at hourly and 4-hour boundaries, where the collector's own rate
  cap delayed requests. `common` removes the resulting unfairness between policies, not the bias: it
  under-represents those busy boundaries for all of them.
- `timeframe_policies.csv`: the same policies judged on the candle and the response, without a signal.
- **Chronological split.** Adaptive delays are chosen on the first half and judged on the second
  (`evaluation`). The recommended delays were chosen after all results were seen. They describe this data and are
  not an independent confirmation.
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
| `complete_history` | `forming` and `history` |
| `guard` | the expected candle is listed, timestamps and OHLC are well-formed, and `sides` holds |
| `…_wide` | the same, judged on at least 201 candles (reconstructed where fewer were recorded) |

`integrity_classification.csv` treats each check as a detector, with true and false positives and negatives for
observed and reconstructed windows separately.

## Safety of the collection

- Only DEMO. Every HTTP exchange passes one guard, which permits the login (`POST /session`) and six
  listed reads on the DEMO host. Anything else is refused before it is sent, and the process
  then sends nothing more.
- One collector at a time (file lock, not process names), at most 7.5 requests/s against the
  documented 10/s, a request budget, and a fixed end time.
- A read that is too late for its offset is recorded as missed. The last offset of each series had a wider
  tolerance, and 21 reads were requested after the next boundary. The analysis leaves them out.
- Raw data stays in the git-ignored `.cache/`. Only aggregates without account data are committed.

## Limits

- **25.5 hours of one Tuesday and Wednesday**, from one machine and one network. No weekend, weekly
  reopening or major news event was targeted.
- **DEMO only.** LIVE may publish differently. This was not tested.
- HOUR_4 has six boundaries per instrument, and instruments share those moments. Treat it as about
  six independent observations.
- Offsets are coarse. An event between two reads is only known to that interval.
- `moving-average` and `sma` use MINUTE series, which were not read after +30 s.
- No MINUTE response holds more than 22 candles, so checks on 201 candles are unverified there.
- HOUR_4 was not requested at boundaries where only MINUTE_30 completes.
- The broker's internals are not visible. The explanation of the shift is an inference from its
  pattern.
