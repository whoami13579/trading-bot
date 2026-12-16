# Results

Capital.com **DEMO**, 2026-12-15 08:42 to 2026-12-16 10:12 UTC. Seven instruments, 35
instrument/timeframe series, 8,970 distinct candles, 78,157 successful candle reads. Definitions are
in [METHODOLOGY.md](METHODOLOGY.md), the conclusion in [RECOMMENDATION.md](RECOMMENDATION.md). Version 2, corrected
after a review: [REVIEW_CORRECTIONS.md](REVIEW_CORRECTIONS.md).

## In short

1. **A just-completed candle is listed at once but is often wrong.** At +5 s, today's timing, 33–73% of
   reads up to MINUTE_30 and 98% of HOUR and HOUR_4 reads differ from the settled candle.
2. **There are two separate faults.** Early reads lack the final ticks. Others carry **ask prices that
   belong to the neighbouring candle**, across the whole response, until about +20 s. This second
   fault was unknown before this study and causes most wrong signals on completed candles.
3. **HOUR and HOUR_4 settle about a minute after the boundary**, not seconds.
4. **Signals are affected:** 1.8% to 11.5% of decisions at +5 s, depending on the strategy.
5. **Waiting solves nearly all of it.** On the same 14,257 decisions, one read at +30 s (+60 s at HOUR and HOUR_4
   boundaries) changed 2 signals, and today's +5 s changed 1,005. Two matching reads are not a safe test of
   finality.

## Is the settled value really final?

As far as later readings of the same API can show, yes.

- Of 8,970 candles, **none** changed its own settled value between readings made 120 s or more after completion.
- 83 readings made 28 s or more after a boundary were **misaligned** (63 of them AAPL HOUR). They are a fault of
  the response, not a revision of the candle, and do not enter the reference.
- Every candle was judged against a **later** response, never against its own reading.
- All 3,662 longer candles that could be rebuilt from MINUTE_5 candles matched exactly. That rules out reading
  errors, not an error the broker makes in both.

## How long is a completed candle wrong?

Share of reads that differ from the settled candle, all instruments pooled:

| Offset | MINUTE | MINUTE_5 | MINUTE_15 | MINUTE_30 | HOUR | HOUR_4 |
|---|---|---|---|---|---|---|
| distinct candles | 5,979 | 2,111 | 302 | 355 | 181 | 42 |
| +2 s | 77.4% | 60.0% | 59.5% | 60.9% | 98.3% | 97.6% |
| **+5 s (today)** | **73.2%** | **39.8%** | **33.3%** | **38.1%** | **98.2%** | **97.6%** |
| +10 s | 16.9% | 18.0% | 22.6% | 21.1% | 98.1% | 94.3% |
| +15 s | 13.9% | 11.2% | 15.8% | 9.7% | 98.2% | 94.3% |
| +20 s | 11.8% | 3.3% | 1.4% | 0.9% | 98.3% | 94.6% |
| +25 s | 0.17% | 0.24% | 0 | 0.9% | 98.3% | 94.7% |
| **+30 s** | **0.02%** | **0.14%** | **0** | **0.3%** | 98.3% | 95.0% |
| +55 s | – | – | – | – | 84.5% | 90.5% |
| **+60 s** | – | 0.05% | 0 | 0 | **0** | **0** |
| +75 s, +90 s | – | – | – | – | 0 | 0 |

![Wrong reads against elapsed time](results/charts/revision_vs_elapsed.png)

Zero means that none was seen. How much that says depends on the number of separate moments:

| Read at | Candles | Wrong | Distinct boundaries | Upper 95% bound, per boundary | (per candle) |
|---|---|---|---|---|---|
| MINUTE, +30 s | 5,964 | 1 | 1,507 | 0.3% | 0.1% |
| MINUTE_5, +30 s | 2,097 | 3 | 302 | 1.5% | 0.4% |
| MINUTE_15, +30 s | 302 | 0 | 102 | 3.6% | 1.3% |
| MINUTE_30, +30 s | 355 | 1 | 51 | 7.5% | 1.6% |
| HOUR, +75 s | 181 | 0 | 26 | **13%** | 2.1% |
| HOUR_4, +75 s | 42 | 0 | **6** | **39%** | 8.4% |

Six moments on two days cannot support a general statement about HOUR_4.

Time until the candle stops reading differently. Each entry is the interval that contains the value:

| Timeframe | Median | P95 | P99 | Maximum |
|---|---|---|---|---|
| MINUTE | 5–11 s | 20–26 s | 20–27 s | not known: 3 candles were still wrong at their last read |
| MINUTE_5 | 3–10 s | 16–27 s | 20–39 s | 61–135 s |
| MINUTE_15 | 2–9 s | 15–35 s | 20–38 s | 21–38 s |
| MINUTE_30 | 2–11 s | 15–36 s | 26–38 s | 50–62 s |
| HOUR | 55–62 s | 56–63 s | 56–63 s | not known: one candle was wrong at +300 s, its last read |
| HOUR_4 | 55–62 s | 56–62 s | n/a | 56–63 s |

- **GOLD HOUR** settles earlier, after about 30–37 s. Every other HOUR and HOUR_4 series needs about a
  minute. The last wrong HOUR read was requested at +56.7 s and the first right ones at about +61 s, so
    +60 s worked here with only a few seconds to spare.
- The typical error is small and the worst is not: at +5 s the close ask is wrong by a median of 0.3 to
  1 spread, but by up to 1,360 price steps on a MINUTE_30 candle.
- The completed candle itself was missing from 6 of 78,157 responses. *Late publication* in the
  literal sense is not the problem. The **next** candle is what appears late: at +5 s it is
  missing from 94% of MINUTE and 71% of MINUTE_5 responses.
- Sessions differ little at +5 s (48% to 68% wrong). Misalignment at +20 s is more common in quiet
  hours: 15% of reads in the Asian session and 12% at rollover, against 4% in the US session.

## Ask prices one candle off

In 4,594 responses (5.9%), at 2,451 of 8,970 candles (27%), bid prices, volumes and timestamps were right
but every ask price belonged to the candle before or after.

- It affects **all seven instruments and all six timeframes**.
- It always covers the **whole response**, including all 374 such responses of 61 or 201 candles.
- It appears around the moment the broker refreshes the series. Of all candles, 841 changed and then
  changed back, so one right reading does not mean that the next is right.
- The longest uninterrupted one lasted about 53 s (EURJPY HOUR_4, 16 Dec 00:00).

**Late cases** (`late_anomalies.csv`): nine candles were wrong at +30 s or later, or at +60 s or later for HOUR
and HOUR_4. All nine had been right before. Eight were AAPL, mostly in quiet hours.

- *Latest with an observed recovery:* AAPL MINUTE_5, 16 Dec 07:15, wrong at +61 s and right at +121 s.
- *Recovery not observed:* AAPL HOUR, 15 Dec 10:00. Right from +35 to +180 s, misaligned at +300 s, its last read.
  The next reading, 55 minutes later, was right. How long it lasted is unknown. AUDUSD MINUTE at 23:43 was also
  wrong at its last read (+30 s) and right at the next boundary.

So **no fixed delay excludes this fault**. A quiet market can produce it minutes after the boundary.

**The direction follows a strict rule** (`response_associations.csv`):

| Ask prices | Responses | Next candle listed | Not listed |
|---|---|---|---|
| one candle ahead | 2,318 | **0** | 2,318 |
| one candle behind | 2,276 | 2,276 | **0** |

This is what would happen if the broker refreshed bid and ask series separately and joined them by
position: the side refreshed first is one candle ahead. The pattern has no exception, but the cause
remains an **inference**. Only Capital.com can confirm it.

## Effect on signals

Decisions on a read at +5 s, compared with the same decision on settled candles (every boundary with a +5 s read):

| Strategy | Decisions (fully observed) | Newest candle differs | Input differs | **Signal differs** | 95% interval | Misaligned | Missing ticks | Next candle not listed |
|---|---|---|---|---|---|---|---|---|
| hma | 299 (44) | 114 | 107 | **10 (3.3%)** | 0.8–12.9% | 10 | 0 | n/a |
| ema-hma | 2,004 (565) | 797 | 729 | **36 (1.8%)** | 0.8–4.1% | 32 | 4 | n/a |
| multiple-hma | 299 (2) | 121 | 113 | **7 (2.3%)** | 0.4–11.4% | 7 | 0 | n/a |
| sma | 5,860 (all) | 5,588 | 5,597 | **284 (4.9%)** | 3.9–6.1% | 4 | 0 | 280 |
| moving-average | 5,860 (all) | 5,588 | 5,597 | **674 (11.5%)** | 10.0–13.3% | 14 | 0 | 660 |

- Where the responses are complete, the effect is confirmed: 1 of 44 for hma and 8 of 565 for ema-hma.
- **Newest candle and strategy input are not the same thing.** For the completed-close strategies the input differs
  less often, because a wrong high or low does not reach them. For sma and moving-average it differs slightly more
  often, because an older open can be wrong behind a correct newest one.
- The whole response is wrong while the newest completed candle is right in only 7 of about 78,000 reads, because a
  misaligned response almost always gets its newest candle wrong too.

![Response, candle, input and signal](results/charts/discrepancy_layers.png)

Sequential positions at +5 s. Boundaries without a +5 s read are left out, so this is not a continuous history:

| Strategy | Entries missed / delayed / unintended (of) | Exits delayed / unintended (of) | Reversals that differ |
|---|---|---|---|
| hma | 0 / 4 / 4 (24) | 2 / 1 (22) | none occurred |
| ema-hma | 2 / 11 / 11 (133) | 11 / 5 (133) | none occurred |
| multiple-hma | 0 / 2 / 2 (25) | 2 / 2 (18) | none occurred |
| sma | 9 / 274 / 9 (313) | 283 / 9 (309) | 283 of 309 |
| moving-average | 188 / 472 / 179 (719) | 657 / 178 (715) | 669 of 715 |

- **hma, ema-hma, multiple-hma**: almost every difference comes from misaligned ask prices. Waiting from
  +5 to +15 s hardly helps ema-hma (1.8%, 1.9%, 1.7%), because misalignment is as common then.
- **sma, moving-average** decide on the newest candle's *opening* price. At +5 s that candle is usually not
  listed, so they use a window that ends one minute earlier. Their signals are mostly one minute late.
- The table counts decisions, not money. Whether a changed signal was better or worse was not measured.

![Signals that differ against read delay](results/charts/signal_disagreement.png)

## Hypotheses

Written down before the data that tests them was analyzed ([HYPOTHESES.md](HYPOTHESES.md)).

| | Result |
|---|---|
| H1: a correctly joined response that lists the next candle has all final ticks | **Holds.** 0 exceptions in 50,618 |
| H2: in 21 or more candles, the bid/ask check finds every shift | **Refuted.** On 21 recorded candles it missed 146 of 3,286 shifts. On 48 or more recorded candles it found all 374, but none of those is a MINUTE response |
| H3: HOUR and HOUR_4 are still wrong at +30 s | **Holds.** 171 of 174, and 38 of 40 |
| H4: two matching reads do not prove finality | **Holds.** 15–19% of paired decisions accepted from +5 s used a wrong newest candle (hma, ema-hma, multiple-hma) |
| H5: next candle listed and bid/ask check accept no wrong candle | **Refuted** for sma and moving-average, on fully observed windows. No exception for the others |
| H6: the same, judged on 201 candles | No exception, but **fully observed only for ema-hma** on EURUSD and GOLD (up to 577 decisions). Elsewhere a reconstruction |
| H7: next candle listed and older candles unchanged | **Holds.** Fully observed for sma and moving-average (up to 5,917 decisions each), partly for the others |

## The bid/ask check as a detector

Does "two or more candles with ask below bid" find misaligned responses?

| Judged on | Evidence | Responses | Found | Missed | Sensitivity | False alarms |
|---|---|---|---|---|---|---|
| 21 candles | observed | 48,834 | 3,140 | 146 | 95.6% | 0 of 45,548 |
| 48 candles | observed | 7,639 | 374 | 0 | 100% (at least 97.5%) | 0 of 7,265 |
| 48 candles | *reconstructed* | 69,627 | 4,158 | 58 | 98.6% | 0 of 65,411 |
| 201 candles | observed | 7,057 | 347 | 0 | 100% (at least 97.5%) | 0 of 6,710 |
| 201 candles | *reconstructed* | 70,209 | 4,243 | 0 | 100% | 0 of 65,966 |

The observed 201-candle responses are MINUTE_5 and HOUR_4 of EURUSD and MINUTE_5 of GOLD only. On MINUTE, where shifts are
hardest to see, the 201-candle result is **not verified**. The check does not look for missing final ticks and finds
none of them. Full counts per check and timeframe: `integrity_classification.csv`.

## Mitigations compared

Later half (from 2026-12-15 21:21 UTC), **paired**: the same 7,017 decisions for every method, five strategies
together. The last column is the share of all decisions that were made and have the settled signal.
Per strategy, with intervals and P95 latency: `primary_comparison.csv`.

| Policy | Observed / reconstructed | Newest candle | **Input** | **Signal** | Position | Skipped | Requests | Wait, mean | Made with settled signal |
|---|---|---|---|---|---|---|---|---|---|
| +5 s | 6,033 / 984 | 5,984 | 5,944 | 494 | 487 | 0 | 1.02 | 6 s | 92.96% |
| +20 s | 6,033 / 984 | 1,262 | 1,287 | 71 | 71 | 2 | 1.02 | 21 s | 98.96% |
| +30 s | 6,033 / 984 | 43 | 42 | 3 | 3 | 0 | 1.02 | 31 s | 99.96% |
| **+30 s; +60 s at HOUR, HOUR_4** | 6,033 / 984 | 39 | **39** | **2** | **2** | **0** | 1.02 | 31 s | **99.97%** |
| the same + guard | 6,033 / 984 | 0 | 0 | 0 | 4 | 39 | 1.02 | 31 s | 99.44% |
| the same + guard on 201 candles | 274 / 6,743 | 0 | 0 | 0 | 4 | 39 | 1.02 | 31 s | 99.44% |
| Adaptive, per timeframe | 6,033 / 984 | 69 | 75 | 3 | 3 | 0 | 1.02 | 26 s | 99.96% |
| Adaptive, per instrument | 6,033 / 984 | 91 | 97 | 4 | 4 | 0 | 1.02 | 26 s | 99.94% |
| Two matching reads, +5 to +30 s | 6,033 / 984 | 744 | 767 | 74 | 78 | 62 | 3.70 | 20 s | 98.06% |
| +15 s, then two matching reads | 6,033 / 984 | 521 | 546 | 51 | 55 | 62 | 2.28 | 22 s | 98.39% |
| +15 s, re-read until `complete` | 6,033 / 984 | 44 | 60 | 6 | 11 | 59 | 1.50 | 19 s | 99.07% |
| +15 s, re-read until `complete_wide` | 274 / 6,743 | 0 | 0 | 0 | 5 | 59 | 1.52 | 19 s | 99.16% |
| +15 s, re-read until `complete_history` | 6,057 / 960 | 0 | 0 | 0 | 5 | 61 | 1.52 | 19 s | 99.13% |

- **Fixed delay gives the most decisions with the settled signal.** At 2 wrong signals against 0, and 0 skips
  against 39 to 61, the differences among the better methods are a few decisions and prove no ranking.
- **The +75 s design itself** differs from the bold row only where MINUTE_30 and HOUR_4 complete together. Four of the
  7,017 decisions are of that kind, and none can be evaluated.
- **The hybrid's perfect score on 201 candles is a reconstruction** for sma and moving-average. On the 21 candles they
  really received it made 2 and 4 wrong signals, with 17 skips each.
- **The hybrid that compares older candles with an earlier read** is observed and made no error. It must store a
  response between cycles, reads 1.5 times per decision and skips more. In this replay the stored response was often
  a later read of the previous cycle than the policy itself would have made.
- **Verification by matching reads is the weakest method.** The broker repeats wrong values.
- **Adaptive delays per instrument were worse than per timeframe.** Instruments differ too little.

### Every boundary of each policy

| | Eligible | Unevaluable | Decisions | Input differs | Signal differs | Skipped |
|---|---|---|---|---|---|---|
| +5 s | 14,852 | 530 | 14,322 | 12,143 | 1,011 | 24 |
| +30 s; +60 s at HOUR, HOUR_4 | 14,852 | 101 | 14,751 | 39 | 2 | 16 |
| +30 s; +75 s at HOUR, HOUR_4 | 14,852 | 143 | 14,709 | 39 | 2 | 16 |
| +60 s version + guard | 14,852 | 101 | 14,751 | 0 | 0 | 55 |
| +15 s, until `complete_wide` | 14,852 | 330 | 14,522 | 0 | 0 | 73 |

These samples differ and should not be compared with each other. Early reads are missing most often at hourly and
4-hour boundaries, the busiest moments. All 16 skips of the fixed delay are requests that failed while DNS was down
on the local machine.

![Four designs by timeframe](results/charts/timeframe_designs.png)

## multiple-hma at shared boundaries

MINUTE_30 and HOUR_4 complete together at 42 recorded decisions: six moments, seven instruments.

| Both inputs read at | Evaluable (fully observed) | Short input differs | Long input differs | Signal differs | Upper 95% bound | Ready, measured | Ready, sequential estimate |
|---|---|---|---|---|---|---|---|
| +5 s | 8 (2) | 1 | 7 | 1 | 60% | +9.7 s | +7.2 s |
| +30 s | 40 (5) | 0 | 36 | 1 | 42% | +34.5 s | +32.1 s |
| +50 s | 42 (6) | 0 | 36 | 1 | 42% | +53.1 s | +52.2 s |
| **+60 s** | 42 (6) | 0 | 0 | 0 | 39% | +63.2 s | +62.2 s |
| **+75 s** | **0** | – | – | – | – | – | about +77.1 s |

- **A shared delay is not the same as separate delays.** With MINUTE_30 at +30 s and HOUR_4 at +60 s, as version 1
  assumed, the decision would be ready at +61.4 s instead of +63.2 s. Neither made an error here.
- On the 40 shared decisions recorded at every offset from +30 to +60 s, the picture is the same: 36 wrong inputs and 1
  wrong signal at +30 s, none at +60 s (`paired_late` in `multiple_hma_decisions.csv`).
- The measured time is longer than the estimate because the collector queued requests at these busy moments.
- A wrong 4-hour input rarely changed the signal, because the vote over 210 candles is slow to move. One day cannot
  show how often it would.

At the other 313 boundaries only MINUTE_30 completes. At +30 s the short input differed once and no signal did. The
long history was assumed there. Earlier responses contained exactly that history in all 313 cases, but the broker's
answer at those moments was not recorded, so these decisions are conditional.

- **Cost of waiting:** between +5 and +30 s the mid price moved by 0.7 spreads on average for EURUSD, 1.3
  for GOLD and 2.4 for US500, in either direction (`quote_moves.csv`). This is variability of the
  fill price, not a measured loss.

## Collection quality

- **81,082 requests** (78,449 for candles): 18 logins, no order or account change. Average 0.9/s, peak 9
  candle requests in one second. With the trial and pilot runs the study made 82,602, plus a few hundred
  early probes.
- **82 candle reads failed:** 80 because DNS on the local machine failed (16 Dec 03:26–03:41 and 06:17–06:30
  UTC), and 2 with HTTP 429. Both 429s came at busy boundaries, 2 to 4 s after the boundary. At the first,
  the collector had sent 8 requests in two seconds. A bot running on the same account may have
  shared the limit; that is not proven.
- **2,070 planned reads (2.6%) were missed:** 1,056 waited too long behind the collector's own rate cap,
  mostly at hourly and 4-hour boundaries, and 1,014 fell into the recoveries above. They are therefore **not
  random**: early offsets at 4-hour boundaries are under-represented.

## What this cannot show

- One and a bit weekdays, one network, DEMO only. LIVE, weekends, the weekly reopening and major news are
  untested.
- **The long timeframes rest on few moments:** 26 for HOUR and 6 for HOUR_4. The bounds above also assume that
  successive boundaries are independent and the days typical. A rare broker incident would not show up in one day.
- **No real 201-candle MINUTE response was recorded**, and no HOUR_4 response between its own boundaries.
