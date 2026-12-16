# Recommendation

## Fixed Delay, with one value for short and one for long timeframes

Read the candles once per decision, but later:

| Longest input candle that completes at the boundary | Start reading at | Today |
|---|---|---|
| up to MINUTE_30 | **+30 s** | about +4 to +5 s |
| HOUR and HOUR_4 | **+75 s** | about +4 to +5 s |

multiple-hma with its default timeframes would read at +30 s normally, and at +75 s at the six 4-hour
boundaries of a day.

**Nothing is implemented.** This needs review and explicit approval first. The evidence is in
[RESULTS.md](RESULTS.md).

## Why

| All five strategies, all recorded boundaries | Today, +5 s | Recommended* | Best hybrid |
|---|---|---|---|
| Wrong input accepted | 85% | 0.3% | 0 |
| Signals that differ from settled candles | 1,011 of 14,322 (7.1%) | **3 of 14,773 (0.02%)** | 0 of 14,522 |
| Decisions skipped | 24† | **22†** | 73 (0.5%) |
| Requests per decision, hma / multiple-hma | 1 / 2 | **1 / 2** | 1.4 / 2.7 |
| Mean wait | 6 s | 32 s | 18 s |

\* Replayed at +30 and +60 s, because the MINUTE_30 series was not read at +75 s. On the candle alone, +60, +75 and +90 s
all gave 0 wrong of 181 HOUR and 0 of 42 HOUR_4 candles. +75 s is chosen over +60 s for margin: the
last wrong reads were requested only 3 to 4 s before +60 s. "Best hybrid" waits 15 s and re-reads until
the next candle is listed and the bid/ask check passes on 201 candles.

† All from failed requests while DNS was down on the local machine. The method itself skipped nothing.

1. **It removes nearly all of the problem with the least machinery**: one constant per timeframe class, one
   read, no new state and no new reason to skip.
2. **The hybrid's advantage is small where it counts.** 0 against 3 differing signals is not a statistically
   meaningful difference, and it skips decisions that were fine: counted per series, in 58 of 62 skips the
   completed candle was already right and the market was merely quiet or closed.
3. **It asks for less at the worst moment.** A later single read moves load away from the boundary. Re-reading
   adds load exactly when both observed HTTP 429s occurred.

## Why not the others

- **Retain current behavior:** 33–98% of reads are wrong at +5 s.
- **Adaptive Delay:** a delay per instrument was worse than one per timeframe. The only clear
  exception, GOLD HOUR at about +37 s, saves less than a minute on one series. Two constants keep the useful part.
- **Bounded Stability Verification:** matching reads accepted 7–22% wrong inputs, because the broker repeats wrong
  values.
- **Hybrid:** the right choice if 13 s of waiting matters more than simplicity. It is the runner-up.
- **Collect more evidence:** not needed for this decision up to MINUTE_30. It is needed before relying on
  the HOUR_4 figure, which rests on six boundaries.

## What it costs

- **Later decisions.** Orders would be sent about 25 s later than today, or 70 s at hourly boundaries. From +5 to
  +30 s the price moves by 0.7 spreads on average for EURUSD and 2.4 for US500, in either direction. The
  effect on profit was not measured.
- **Different sma and moving-average signals.** At +30 s the new candle is listed, so they would act on the
  current minute instead of the previous one. That is their documented rule, but live behavior would
  visibly change.
- **Little room on MINUTE.** A MINUTE cycle is stale after 60 s, so +30 s leaves 30 s for everything else.
- **No alarm.** A fixed delay cannot notice a late or misaligned response, such as AAPL at +61 s and, for HOUR,
  +300 s. If that matters, the bid/ask check is the cheapest addition: refuse a response with two
  or more candles whose ask is below bid. It had no false alarm in 72,670 responses. It needs about
  200 candles to be reliable, so it should be a separate decision.

## Requirements for an implementation

- **The boundary never moves.** The delay is spent inside the cycle. `CycleGuard` keeps measuring age from
  the original boundary, so `--max-signal-delay` (default 120 s, capped at the interval) still applies.
- **Refuse impossible settings at startup**, when the delay does not fit inside the allowed signal age with
  time left for the orders. This concerns MINUTE and small `--max-signal-delay` values.
- **One bounded wait.** It stops on SIGINT/SIGTERM, keeps the session alive and never repeats.
- **Unavailable stays unavailable.** A missing or failed read skips the cycle and keeps the position. It is
  never treated as FLAT.
- **Positions are read after the wait**, so ownership checks act on current broker state.
- **Unchanged:** request pacing, network recovery, uncertain-order handling, the LIVE gate and its
  limits, strategy rules, parameters and every backtest result.
- **One place.** The delay belongs in the shared execution path, not in five strategies.

## Before it is trusted

1. Offline tests with a broker double that serves changing candles, including stale cycles, shutdown during the wait
   and a boundary shared by two timeframes.
2. A read-only DEMO run that compares the delayed reads with settled candles. The two constants were chosen from
   this data, so they need a fresh day, including quiet hours and at least one more HOUR_4 day.
3. Only then, and only if approved, order-capable DEMO validation. LIVE timing is unknown and would
   need its own evidence.

Reconsider if a fresh run shows more than about 1% wrong candles at +30 s, or any wrong HOUR or HOUR_4
candle at +75 s.
