# Results

Capital.com **DEMO**, 2026-12-15 08:42 to 2026-12-16 10:12 UTC. Seven instruments, 35
instrument/timeframe series, 8,970 distinct candles, 78,157 successful candle reads. Definitions are
in [METHODOLOGY.md](METHODOLOGY.md), the conclusion in [RECOMMENDATION.md](RECOMMENDATION.md).

## In short

1. **A just-completed candle is listed at once but is often wrong.** At +5 s, today's timing, 33–73% of
   reads up to MINUTE_30 and 98% of HOUR and HOUR_4 reads differ from the settled candle.
2. **There are two separate faults.** Early reads lack the final ticks. Others carry **ask prices that
   belong to the neighbouring candle**, across the whole response, until about +20 s. This second
   fault was unknown before this study and causes most wrong signals on completed candles.
3. **HOUR and HOUR_4 settle about a minute after the boundary**, not seconds.
4. **Signals are affected:** 1.8% to 11.5% of decisions at +5 s, depending on the strategy.
5. **Waiting solves nearly all of it.** One read at +30 s (+60 s at HOUR and HOUR_4 boundaries) changed
   3 of 14,773 signals. Two matching reads are not a safe test of finality.

## Is the settled value really final?

As far as later readings can show, yes.

- Of 8,970 candles, **none** changed between readings made 120 s or more after completion.
- All 3,662 longer candles that could be rebuilt from MINUTE_5 candles matched **exactly**
  (`reference_consistency.csv`).

## How long is a completed candle wrong?

Share of reads that differ from the settled candle, all instruments pooled:

| Offset | MINUTE | MINUTE_5 | MINUTE_15 | MINUTE_30 | HOUR | HOUR_4 |
|---|---|---|---|---|---|---|
| distinct candles | 5,979 | 2,111 | 302 | 355 | 181 | 42 |
| +2 s | 77.3% | 60.0% | 59.5% | 60.9% | 98.3% | 97.6% |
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

Time until the candle stops reading differently. Each entry is the interval that contains the value:

| Timeframe | Median | P95 | P99 | Maximum |
|---|---|---|---|---|
| MINUTE | 5–11 s | 20–26 s | 20–27 s | over 30 s (3 candles still wrong at their last read) |
| MINUTE_5 | 3–10 s | 16–27 s | 20–39 s | 61–135 s |
| MINUTE_15 | 2–9 s | 15–35 s | 20–38 s | 21–38 s |
| MINUTE_30 | 2–11 s | 15–36 s | 26–38 s | 50–62 s |
| HOUR | 55–62 s | 56–63 s | 56–63 s | over 300 s (one candle) |
| HOUR_4 | 55–62 s | 56–62 s | n/a | 56–63 s |

- **GOLD HOUR** settles earlier, after about 30–37 s. Every other HOUR and HOUR_4 series needs about a
  minute. The last wrong HOUR read was requested at +56.7 s and the first right ones at about +61 s, so
  +60 s works here with only a few seconds to spare.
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
- The longest lasted about 53 s (EURJPY HOUR_4, 16 Dec 00:00). Nine misaligned reads came late: from
  +30 s on, or from +60 s on for HOUR and HOUR_4. Eight of them were AAPL, mostly in quiet hours.

**The direction follows a strict rule** (`response_associations.csv`):

| Ask prices | Responses | Next candle listed | Not listed |
|---|---|---|---|
| one candle ahead | 2,318 | **0** | 2,318 |
| one candle behind | 2,276 | 2,276 | **0** |

This is what would happen if the broker refreshed bid and ask series separately and joined them by
position: the side refreshed first is one candle ahead. The pattern has no exception, but the cause
remains an **inference**. Only Capital.com can confirm it.

## Effect on signals

Decisions on a read at +5 s, compared with the same decision on settled candles:

| Strategy | Decisions | Signal differs | 95% interval | Misaligned | Missing ticks | Next candle not listed |
|---|---|---|---|---|---|---|
| hma | 299 | 10 (3.3%) | 1.7–5.2% | 10 | 0 | n/a |
| ema-hma | 2,004 | 36 (1.8%) | 1.2–2.5% | 32 | 4 | n/a |
| multiple-hma | 299 | 7 (2.3%) | 1.0–4.0% | 7 | 0 | n/a |
| sma | 5,860 | 284 (4.8%) | 4.3–5.4% | 4 | 0 | 280 |
| moving-average | 5,860 | 674 (11.5%) | 10.7–12.4% | 14 | 0 | 660 |

Sequential positions at +5 s:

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
| H2: in 21 or more candles, the bid/ask check finds every shift | **Refuted.** It missed 133 of 2,912 shifts in 22-candle responses. It found all 374 in longer ones, with no false alarm in 72,670 correctly joined responses |
| H3: HOUR and HOUR_4 are still wrong at +30 s | **Holds.** 171 of 174, and 38 of 40 |
| H4: two matching reads do not prove finality | **Holds.** 15–22% of candles accepted by two matching reads from +5 s were wrong (hma, ema-hma, multiple-hma) |
| H5: next candle listed and bid/ask check accept no wrong candle | Holds for hma, ema-hma and multiple-hma. **Refuted** for sma and moving-average (21–22 candles) |
| H6: the same, judged on 201 candles | **Holds**, also on the fresh data. Partly reconstructed: most responses were shorter |
| H7: next candle listed and older candles unchanged | **Holds**, also on the fresh data |

## Mitigations compared

Evaluation half (from 2026-12-15 21:21 UTC), paired boundaries, the five strategies added together:
7,017 decisions. Per-strategy rows are in `mitigation_comparison.csv`.

| Method | Policy | Wrong inputs accepted | Signals that differ | Skipped | Mean wait |
|---|---|---|---|---|---|
| Baseline | +5 s | 5,984 (85%) | 494 (7.0%) | 0 | 6 s |
| A Fixed | +20 s | 1,262 (18%) | 71 (1.0%) | 2 | 21 s |
| A Fixed | +30 s | 43 (0.6%) | 3 (0.04%) | 0 | 31 s |
| **A Fixed** | **+30 s; +60 s at HOUR, HOUR_4** | **39 (0.6%)** | **2 (0.03%)** | **0** | **31 s** |
| B Adaptive | per timeframe: 20, 25 or 60 s | 69 (1.0%) | 3 (0.04%) | 0 | 26 s |
| B Adaptive | per instrument and timeframe | 91 (1.3%) | 4 (0.06%) | 0 | 26 s |
| C Verification | two matching reads, +5 to +30 s | 744 (10.7%) | 74 (1.1%) | 62 | 20 s |
| D Hybrid | +15 s, then two matching reads | 521 (7.4%) | 51 (0.7%) | 62 | 22 s |
| D Hybrid | +15 s, re-read until the 201-candle checks pass | **0** | **0** | 59 (0.8%) | 19 s |

The bold fixed row was chosen after seeing all results. It describes this data and is not an
independent confirmation. On all recorded boundaries it gives 3 differing signals in 14,773 decisions, against
1,011 in 14,322 at +5 s.

![Three designs by timeframe](results/charts/timeframe_designs.png)

- **A fixed delay is enough up to MINUTE_30** from +25–30 s, and a single number cannot cover HOUR and
  HOUR_4: +30 s is wrong there 95–98% of the time.
- **Verification by matching reads is the weakest method.** The broker repeats wrong values, and the two
  reads often agree on them.
- **Adaptive delays per instrument were worse than per timeframe.** Instruments differ too little, so the
  finer table mostly fitted noise.
- **The integrity checks are the only method that accepted nothing wrong**, and they decide about 12 s
  earlier than +30 s. Their price is skipped decisions, because in a quiet or closing market the
  next candle does not appear. Counted per
  series, in **58 of 62 skips the completed candle was already right**.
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
- **HOUR_4 is thin**: six boundaries, shared by all instruments. Only 8 of 42 multiple-hma decisions at
  4-hour boundaries could be replayed at +5 s, and all 42 at +60 s.
- Three differing signals in 14,773 are compatible with a true rate of up to about 0.06%, if the days
  measured are typical. A rare broker incident would not show up in one day.
