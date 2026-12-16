# Corrections after the review of version 1

A review of commit `a77faf8` found five problems. All are corrected in version 2. The raw data, the
configurations and the original hypotheses are unchanged, and no new data was collected.

**The recommendation is still Fixed Delay**, +30 s and +75 s, but now as candidate parameters. Its support is
stronger for sma and moving-average and weaker for multiple-hma than version 1 suggested.

| | Finding | Priority | Outcome |
|---|---|---|---|
| 1 | multiple-hma replay was not the recommended design | P2 | Corrected. The +75 s shared read **cannot be evaluated** with this data |
| 2 | Reconstructed history counted as evidence | P2 | Separated. One headline result turned out to be a reconstruction |
| 3 | "Wrong input" looked at one candle only | P2 | Five separate metrics. Totals change little |
| 4 | Headline compared different samples | P3 | Paired sample is now primary |
| 5 | Zero failures read as safety | P3 | Intervals per distinct boundary. HOUR_4: up to 39% |

## 1. multiple-hma timing

**Cause.** Each input had its own delay: at a shared boundary MINUTE_30 was taken at +30 s and HOUR_4 at +60 s. The
proposed design waits once and reads both. When HOUR_4 did not complete, its settled history was used silently.

**Correction.** `timing` distinguishes `shared` from `independent`. A shared delay is evaluated only where every input
was recorded at that offset. Decisions with an assumed long history are always `reconstructed`. Measured
(concurrent) and estimated (sequential) times are separate columns.

| multiple-hma, +30 s / +60 s design | Version 1 | Version 2 |
|---|---|---|
| Shared boundaries: inputs read at | +30 and +60 s | both at +60 s |
| Decisions there / fully observed | 42 / not stated | 42 / 6 |
| Ready after (measured, estimated sequential) | 61.4 s, not stated | 63.2 s, 62.2 s |
| Signals that differ | 0 | 0, upper bound 39% |
| +75 s at shared boundaries | "0 wrong candles" | **42 of 42 unevaluable** |
| Other boundaries with an assumed long history | not stated | 313, equal to earlier responses in all 313 |

**Tests.** `SharedDelayTests` (9).
**Remains.** The +75 s shared read, and HOUR_4 responses between their own boundaries, need new recordings.

## 2. Reconstructed history

**Cause.** Shorter responses were completed from the reference, shifted as the response was later found to be. Both are
later knowledge, so reading in order did not by itself exclude look-ahead. Results did not say which decisions relied
on it.

**Correction.** Every decision is `observed`, `reconstructed` or unevaluable. Observed decisions use the recorded
response only, including for the integrity checks. Statistics are published separately. Every reconstruction was also
repeated from responses received before the read.

| | Version 1 | Version 2 |
|---|---|---|
| Fully observed share of the paired decisions | not stated | 6,033 of 7,017 (274 for 201-candle checks) |
| Reconstructions that change without later knowledge | not checked | **0 of 71,742** |
| Best hybrid, sma and moving-average | "0 wrong" | 0 wrong **reconstructed**; 2 and 4 wrong signals **observed** |
| Bid/ask check, 21 candles recorded | 133 of 2,912 shifts missed (22-candle responses) | 146 of 3,286 missed (newest 21 of all longer responses) |
| Bid/ask check, 48 candles | not stated | observed 0 of 374 missed; reconstructed 58 of 4,216 |

**Tests.** `EvidenceTests` (8). Two change the later reference and the later shift classification, and require every
fully observed decision to stay the same.
**Remains.** No MINUTE response with more than 22 candles exists. The claim for 201 candles is narrowed accordingly.

## 3. Full input window

**Cause.** `_wrong()` compared only the newest required candle.

**Correction.** Five metrics: newest candle, whole response, consumed input, signal, position. The input is what the
production functions select, compared by timestamp. The old metric is kept as `latest_candle_…`.

| Old column | New column |
|---|---|
| `candle_wrong_rate`, `wrong_accepted` | `latest_candle_discrepancy_rate`, `latest_candle_discrepancies` (same definition) |
| – | `response_…`, `input_…` |
| `signal_disagreement_rate`, per usable decision | the same name, now per **accepted** decision |
| `latency_…` | `measured_latency_…`, plus `sequential_latency_…` |

| Paired evaluation decisions | Newest candle differs (version 1's metric) | Strategy input differs |
|---|---|---|
| +5 s | 5,984 | 5,944 |
| +20 s | 1,262 | 1,287 |
| +30 s, hours +60 s | 39 | 39 |
| Two matching reads | 744 | 767 |

The reviewer's case is real: a correct newest candle with wrong older ones. It is rare, 7 of about 78,000 responses. The
opposite is more common: a wrong high or low that no strategy reads.

**Tests.** `InputWindowTests` (11).

## 4. Paired comparison

**Cause.** The headline compared 14,322, 14,773 and 14,522 decisions. Boundaries without any read were not counted.

**Correction.** One record exists for every boundary at which the market produced the candles. Missing reads are
`unevaluable`. The primary table uses the paired evaluation sample. The share of **all** decisions made with the
settled signal is reported beside the error rate.

| | Version 1 headline | Version 2 headline (paired) |
|---|---|---|
| Decisions: today / fixed / hybrid | 14,322 / 14,773 / 14,522 | 7,017 for each |
| Signals that differ | 1,011 / 3 / 0 | 494 / 2 / 0 |
| Skipped | 24 / 22 / 73 | 0 / 0 / 59 |
| Made with the settled signal | not stated | 92.96% / 99.97% / 99.16% |
| Eligible decisions in the whole recording | not stated | 14,852 (530 unevaluable at +5 s) |

The paired sample is again 7,017. Nothing was adjusted to reproduce it. The decisions added by the new counting are all
unevaluable for some policy and so never enter the pairs.

Position replays now count the places where boundaries were left out (`replay_gaps`) and are described as a comparison of
decisions, not a trading history.

**Tests.** `PairedComparisonTests` (5). One checks that denominators and evidence counts in the published tables add up.
**Remains.** Pairing removes unfairness between policies, not the under-representation of busy boundaries.

## 5. Statistical uncertainty

**Cause.** Pooled intervals treated instruments as independent. The bootstrap returned 0–0% without failures. The text
described delays as if zero failures were a property of the broker.

**Correction.** Intervals use the number of distinct boundaries.

| No wrong candle at +75 s | Per candle | Per distinct boundary |
|---|---|---|
| HOUR, 181 candles, 26 boundaries | up to 2.1% | up to 12.9% |
| HOUR_4, 42 candles, 6 boundaries | up to 8.4% | **up to 39.0%** |

- `late_anomalies.csv` separates faults that were seen to recover (latest: wrong at +61 s) from those that were not (AAPL
  HOUR, wrong at its last read at +300 s).
- "No late revisions" now says what it covers. 83 late *misaligned* readings are counted beside it.
- References were checked: none comes from the read being judged. All come from the same broker API.

**Tests.** `UncertaintyTests` (4).
**Remains.** Dependence between successive boundaries and atypical days are not covered by any interval.

## Found while correcting

- **21 late reads carried the wrong label.** The last offset of each series tolerated up to 60 s of delay. After the
  network outages, 11 reads labelled +30 s on MINUTE were requested after the *next* boundary. The new input metric exposed
  them. They are now left out. This removes one of version 1's three wrong signals at +30 s and 6 of its 22 skips.
- **Reconstructed windows had one candle too many** for the integrity checks. They now have the requested size.
- The reported times of version 1 were right, but called "decision latency" although inputs were read concurrently.

## Added

The Lightweight Integrity Guard was evaluated as an additional candidate (`GuardTests`), and the time left before the
existing deadline (`delay_budget.csv`, `BudgetTests`). `results/manifest.json` identifies the raw data by checksum
(`ManifestTests`).
