# Recommendation

## Fixed Delay remains the preferred design, as a candidate that needs a fresh run

Read the candles once per decision, but later:

| When this candle completes at the boundary | Start reading at | Today |
|---|---|---|
| none longer than MINUTE_30 | **+30 s** | about +4 to +5 s |
| HOUR or HOUR_4 | **+75 s, for every input of the decision** | about +4 to +5 s |

Both values are **candidate parameters taken from this dataset**. Few wrong candles were seen at +30 s and none at
+75 s, which does not make either safe in general. **Nothing is implemented**, and implementing it needs
explicit approval.

Version 2, after a review ([REVIEW_CORRECTIONS.md](REVIEW_CORRECTIONS.md)). The preferred method did not change.
The evidence for it did: it is now stronger for sma and moving-average, and openly weaker for multiple-hma.

## The comparison behind it

The same decisions for every method: the later half of the recording, five strategies, 7,017 paired
decisions. A decision is good only if it was made **and** has the settled signal.

| Method | Strategy input differs | Signal differs | Position differs | Skipped | Good decisions | Mean wait | Requests |
|---|---|---|---|---|---|---|---|
| Today, +5 s | 5,944 | 494 | 487 | 0 | 92.96% | 6 s | 1.02 |
| **A. Fixed Delay** | 39 | **2** | **2** | **0** | **99.97%** | 31 s | 1.02 |
| B. Fixed Delay + guard | 0 | 0 | 4 | 39 | 99.44% | 31 s | 1.02 |
| C. Hybrid, judged on the candles the strategy requests | 60 | 6 | 11 | 59 | 99.07% | 19 s | 1.50 |
| C. Hybrid, judged on 201 candles † | 0 | 0 | 5 | 59 | 99.16% | 19 s | 1.52 |
| C. Hybrid, older candles compared with an earlier read | 0 | 0 | 5 | 61 | 99.13% | 19 s | 1.52 |
| D. Two matching reads from +5 s | 767 | 74 | 78 | 62 | 98.06% | 20 s | 3.70 |

Evaluated at +60 s instead of +75 s at hourly boundaries, see below. 86% of these decisions (6,033) rest on
complete recorded responses; † only 274 do. Pooling counts some reads twice, because hma and
multiple-hma share candles, as do sma and moving-average. Per strategy:

| Strategy | Decisions (fully observed) | Signal differs: today → A | Upper 95% bound for A | B skips | C skips ‡ |
|---|---|---|---|---|---|
| hma | 149 (22) | 3 → 0 | 14% | 1 | 1 |
| ema-hma | 983 (274) | 14 → 0 | 2.6% | 3 | 23 |
| multiple-hma | 149 (1) | 4 → 0 | 14% | 1 | 1 |
| sma | 2,868 (all) | 135 → 1 | 0.6% | 17 | 18 |
| moving-average | 2,868 (all) | 338 → 1 | 0.6% | 17 | 18 |

‡ Compared with an earlier read. The bound counts each boundary once, because instruments fail together.

## Why Fixed Delay

1. **It gives the most good decisions with the least machinery.** The stricter methods avoid the last two wrong
   signals by skipping 39 to 61 decisions, nearly all of which had the right signal. A skip is not free: it
   holds the old position, so their positions differ from the settled ones slightly more often.
2. **Correcting the analysis weakened the main alternative.** The hybrid's earlier perfect score on one-minute
   strategies came from 201-candle windows that were never recorded there. Judged on the candles those strategies
   receive, it made more wrong signals than waiting. One variant is observed and made no error: it compares older
   candles with an earlier read. It decides 12 s sooner, but must keep responses between cycles, reads 1.5 times per
   decision and skipped 61 decisions.
3. **It adds no requests at the boundary**, where both observed HTTP 429s occurred.

The differences between A, B and C are a handful of decisions on one day. They do not prove a ranking. The
gap to today's behavior is large and does not depend on reconstructed data.

## Does the Lightweight Integrity Guard help?

The guard refuses a response when the expected candle is missing, timestamps or OHLC are malformed, or two or
more candles have ask below bid. It never asks again.

- **In its favor:** no false alarm in 72,676 correctly joined responses. At +30 s it refused exactly the five
  wrong inputs of hma, ema-hma and multiple-hma in this comparison, all from AAPL.
- **Against it:** none of those five changed a signal. For sma and moving-average, 16 of the 17 refusals mean only
  that the new minute had no tick yet, and 16 of 17 signals were right anyway.
- **Its limits:** it cannot see missing final ticks, so it cannot replace the delay. On 21 candles it missed 4% of
  the shifts (146 of 3,286). Timestamp and OHLC checks never fired at all. Ask at or above bid does not prove
  alignment.

**No meaningful advantage is shown here.** Its value would be against rare late faults, such as AAPL at +61 s and
+300 s, which a fixed delay cannot notice. The cheapest useful step is to **log** what it would refuse during
validation, and decide with that evidence.

## multiple-hma: what is and is not shown

- **The +75 s design could not be evaluated where it matters.** When MINUTE_30 and HOUR_4 complete together, both
  inputs wait for +75 s, but MINUTE_30 was not recorded then. All 42 such decisions are unevaluable.
- **At +60 s for both inputs** all 42 had the right input and signal. Six of them are fully observed. They are six
  moments in time, so a true failure rate of up to 39% is not excluded.
- **At the other 313 boundaries** the 4-hour history was assumed, not read. Earlier responses already contained
  exactly that history every time. Whether the broker would have served it correctly at that moment was not
  measured.

## What it costs

- **Later decisions:** about 25 s later than today, or 70 s at hourly boundaries. Between +5 and +30 s the price
  moves by 0.7 spreads on average for EURUSD and 2.4 for US500, in either direction. The effect on
  profit was not measured, and none is claimed.
- **Different sma and moving-average signals.** They would act on the current minute instead of the previous one.
  That is their documented rule, but live behavior would visibly change.

**The existing deadline still fits**, but tightly on MINUTE (`delay_budget.csv`):

| Decision | Deadline | Candles in by (95%) | Left for everything else |
|---|---|---|---|
| sma, moving-average (MINUTE) | 60 s | +30.8 s | **29 s** (19 s after the slowest request seen) |
| hma, ema-hma | 120 s | +31.2 s | 89 s |
| multiple-hma, both inputs | 120 s | +77.2 s | 43 s |

The rest must cover the indicators, the position check, the order, its confirmation and, for a reversal, a confirmed
close first. Other read requests took 0.7 s at the median and 10 s at worst. Order latency was not measured. A
normal entry should fit on MINUTE. A slow reversal or a network recovery may not, and is then skipped as stale,
as today.

## Requirements for an implementation

- **The boundary never moves.** The delay is spent inside the cycle, and `CycleGuard` keeps measuring age from the
  original boundary. The deadline is not weakened.
- **Refuse impossible settings at startup.** With `--max-signal-delay` at about 77 s or less, every hourly
  multi-timeframe decision would be stale; at about 31 s or less, every decision would be.
- **One wait per decision**, the longest any of its completing inputs needs. It stops on SIGINT/SIGTERM, keeps the
  session alive and never repeats.
- **Unavailable stays unavailable.** A missing or failed read skips the cycle and keeps the position. It is never
  treated as FLAT.
- **Positions are read after the wait**, so ownership checks act on current broker state.
- **Unchanged:** request pacing, network recovery, uncertain-order handling, the LIVE gate, strategy rules,
  parameters and every backtest result.

## Validation it needs first

A fresh, read-only DEMO run with limits fixed in advance. It has **not** been started and needs approval.

| Question | What to record |
|---|---|
| +30 s up to MINUTE_30 | The default strategies' full request sizes at +30 s, on at least three new weekdays |
| +75 s for HOUR and HOUR_4 | +60, +75 and +90 s. 73 clean boundaries would bound the failure rate at 5%: about 4 trading days for HOUR and 13 for HOUR_4 |
| multiple-hma's shared delay | MINUTE_30 (61) and HOUR_4 (211), **one after the other**, at +75 s when both complete and +30 s at every other half hour |
| Integrity checks at full size | Real 201-candle MINUTE responses at +5, +15, +20 and +30 s |
| Quiet and changing markets | AAPL before, at and after its session, the daily rollover, the Friday close and the Sunday reopening |

It reads far less than the first run, because few offsets are needed. Log what the guard would refuse.
**Reject +30 s** if more than 1% of inputs differ, and **reject +75 s** on any wrong HOUR or HOUR_4 candle. Only
after that, and only if approved, come an implementation with offline tests and then order-capable DEMO validation.
LIVE timing is unknown and needs its own evidence.

## Which statements rest on what

| | |
|---|---|
| **Observed** | The two faults and their timing; every result for sma and moving-average; ema-hma on EURUSD and GOLD; hma on EURUSD; the candles at +60, +75 and +90 s |
| **Reconstructed or assumed** | hma and ema-hma on the other instruments; nearly all of multiple-hma; every 201-candle check on MINUTE |
| **Needs independent validation** | Both delays; the shared +75 s decision; HOUR_4 in general; the guard on quiet markets |
