# Completed-candle online signals: validation report (issue #11)

EMA-HMA and Multiple-HMA online signals now use completed candles only, as HMA and
the backtests do. This report records the root cause, the change, the offline
evidence and the controlled Capital.com **DEMO** validation.

**No LIVE authentication, request or order occurred.** Every broker request went to
`demo-api-capital.backend-capital.com` through an external harness that refuses any
other host and any `--real`/`--REAL` flag (it never fired). DEMO results are not
evidence of LIVE readiness.

DEMO account: `****0654`, netting (`hedgingMode=false`), USD. Validated commits:
`b4b59bc` (read-only, Phase A) and `7ef34b4` (order-capable, Phase B; it differs
from `b4b59bc` only in local names, comments and docstrings).

Sections 1–11 record the validation of the implementation as first reviewed
(`9f5ff02`). Section 12 records the code review corrections made afterwards and
the checks run **after** them; the earlier evidence is kept unchanged.

## 1. Root cause

At each boundary (plus about 2 s), the online strategies called
`getHistoricalPricesList`, which returns the **newest** broker candles:

| Strategy | Old reads | What they contained |
| --- | --- | --- |
| ema-hma | `calculate_two_ema_result` (200 candles) and `calculate_hma_result` without a boundary (48 candles): two separate reads | the newest candles, ending with the candle that had just started forming whenever the broker had already published it |
| multiple-hma | `calculate_multiple` (210 HOUR_4 candles) and `calculate_hma_result` without a boundary (60 MINUTE_30 candles) | the 4H vote always included the **4H candle in progress**; the 30-minute trigger ended with the forming candle when published |

Capital.com semantics, verified read-only on DEMO on 2026-12-11 (section 8.2):

- `snapshotTimeUTC` is the **interval start** in UTC (`snapshotTime` is account-local
  time and is never used);
- a response read just after a boundary normally ends with the candle that has
  just started: at 03:31:42 the MINUTE_5, MINUTE_30, HOUR and HOUR_4 responses ended
  with the 03:30, 03:30, 03:00 and 00:00 candles, all still in progress. Whether the
  new candle is already published a few seconds after the boundary varies (at
  03:55:07 the MINUTE_5 history still ended with 03:50; PR #14 saw 13 of 15 such
  cases);
- MINUTE_5 … DAY candles are UTC epoch-aligned; HOUR_4 starts at 00, 04, …, 20 UTC.

So the old online windows depended on publication timing and could end with an
unfinished close (the first quote of the new candle), and the 4H vote used a 4H
candle before it had closed. The backtests (PR #8) use completed candles only and
never a long-term candle before it has closed, so identical parameters could decide
differently. HMA was not affected: since the network-recovery work it already used
`utils.candles.completed_closes()` bound to the cycle boundary.

## 2. Previous and corrected behavior

| | Before | After |
| --- | --- | --- |
| ema-hma reads per boundary | two: newest 200 and newest 48 MINUTE_5 candles | one: 201 candles; the newest 200 **completed** by the boundary are used (EMA over 200, HMA over the newest 48 of them) |
| multiple-hma reads per boundary | newest 210 HOUR_4 (in-progress included) and newest 60 MINUTE_30 | 211 HOUR_4 and 61 MINUTE_30; the newest 210 and 60 **completed** by the boundary are used |
| forming / in-progress candle | used when present | never used |
| inputs depend on publication timing | yes | no: a response with or without the forming candle gives the same inputs |
| expected completed candle missing (delayed publication, closed market, gap) | used whatever was returned | cycle skipped (`expected_candle_missing`): no decision, no order |
| fewer completed candles than the window | ema-hma: indicator error caught by the loop; multiple-hma: error | cycle skipped (`insufficient_completed_history`), never a shorter window |
| malformed, duplicated or unordered candles | could raise or be used | cycle skipped (`invalid_candle_data`) |
| open position when the signal is unavailable | — | kept: no position read, no close, no order |
| `--long_term` | any string (e.g. `HOUR_2` synthesized from HOUR) | a candle timeframe up to `DAY` that is a whole multiple of `--short_term`, checked before login |
| report warning | forming candles (both), long-term candle in progress (multiple-hma) | ema-hma: LIVE limits only (as hma); multiple-hma: broker long-term candles and weekend reopening (section 9) |

Unchanged: signal rules, indicator formulas, periods, default timeframes
(`MINUTE_5`; `MINUTE_30`/`HOUR_4`), voting thresholds, position sizing, the
agreement rule, the reversal policy (`REFUSE_REVERSAL`), scheduling, stale-cycle
protection, confirmations, ownership, recovery, shutdown, the LIVE gate and every
risk limit, HMA, and every backtest result.

## 3. Implementation

All selection goes through the existing `utils/candles.completed_closes()`; there
is no new execution engine and no strategy-specific candle code.

- `utils/candles.completed_closes(payload, timeframe, boundary, *, count=None)`:
  the existing rule (UTC interval starts; a candle completes at start + timeframe;
  candles not completed by the boundary are discarded; the newest completed candle
  must have ended after `boundary − timeframe`; malformed, non-finite, duplicate or
  unordered data skips). New: with `count`, exactly the newest `count` completed
  closes, or a skip when fewer have completed. Each selection logs
  `Completed candles selected` with the boundary, the latest received, latest
  completed and expected candle, the forming candles excluded and the candles
  used. HMA calls it without `count`, exactly as before.
- `strategies/indicators.completed_history(api, symbol, timeframe, count, boundary)`:
  reads `count + 1` candles (the newest is usually forming) and applies the
  selection.
- `strategies/signals.ema_hma_signals()` and `multiple_hma_signals()`: the indicator
  windows (EMA over the newest `long_period`, HMA over the newest `3 × hma_period`,
  the vote over the newest 210). The backtest strategy classes now call the same
  functions (a pure refactor; outputs byte-identical, section 7).
- `strategies/ema_hma.py`, `strategies/multiple_hma.py`: `signal(api, boundary)`
  returns None when any selection is unavailable; the shared engine then makes no
  decision (`execution/single_position.py`, unchanged). Read-only probes mirror the
  new reads.
- `backtesting/adapters.py`: report warnings updated (section 9).

The boundary passed to the selection is the one `CycleGuard` accepted, so a slow
response cannot bring a candle that completed after the boundary into that
decision, and a cycle that became stale during the read sends no order (the guard
is rechecked before every order).

## 4. Candle boundary examples

Short term (MINUTE_30): at boundary `b`, the newest eligible candle starts at
`b − 30 min` (10:30 → 10:00–10:30).

Long term (HOUR_4, verified boundaries 00, 04, 08, 12, 16, 20 UTC):

| Boundary (UTC) | Newest eligible HOUR_4 candle | Notes |
| --- | --- | --- |
| 08:30 … 11:30 | 04:00–08:00 | reused at every 30-minute boundary; 08:00–12:00 is in progress and excluded |
| 12:00 | 08:00–12:00 | eligible from its completion boundary, once the response contains it |
| 12:00, 08:00 candle not yet in the response | — | `expected_candle_missing`: skipped |
| 12:30 … 15:30 | 08:00–12:00 | |
| Sunday 22:30, 23:00, 23:30 (winter) | — | expected 16:00–20:00 Sunday candle does not exist: skipped |
| Monday 00:00 | Sunday 20:00–24:00 (holds 22:00–24:00) | first decision of the week |

Other combinations are covered offline: MINUTE_5/HOUR, MINUTE_15/HOUR_4,
MINUTE_30/DAY, MINUTE/MINUTE_15 and MINUTE_30/MINUTE_30.

## 5. Offline regression tests

| Run | Result |
| --- | --- |
| Baseline `origin/master` `6a60b89`, `uv run --locked tb-check-offline` | 864 passed |
| This branch, `uv run --locked scripts/check_offline.py` (local TZ, `TZ=UTC`, `TZ=America/New_York`) | **892 passed** each |
| `uv run --locked tb-check-offline`, `tb-check-environment`, `git diff --check` | see the pull request |

New: `tests/test_completed_candle_signals.py` (27 tests, all with Capital-shaped
responses whose newest candle is forming unless stated):

| Area | Tests |
| --- | --- |
| Selection (`completed_closes(count=)`) | exact newest-N window with and without a forming candle; evidence log line; too few completed candles skip; HMA's call without `count` unchanged; a delayed response containing candles completed after the boundary selects exactly the on-time inputs; boundary examples; naive and offset timestamps are UTC |
| EMA-HMA (defaults) | forming candle excluded from the EMA input and from the HMA input; both from one read of 201 and aligned to one boundary; completed-only response gives identical inputs; missing expected candle (not yet published, gap before the forming candle) skips; delayed publication decides at the next boundary; insufficient history (200 rows with one forming, 150) skips; online signals equal the indicator rules and the backtest targets at about 170 boundaries of a random walk, where the forming-candle inputs would differ |
| Multiple-HMA (defaults) | forming 30-minute and in-progress 4H candles excluded; 4H candle reused from 08:30 to 11:30 and switched at 12:00 (with and without forming candles); delayed 4H publication at 12:00 skips without reading further; missing short- or long-term candle skips; 209 completed 4H candles skip; weekend reopening (DEMO-observed shapes) skips at 22:30–23:30 and decides at 00:00 with the Sunday 20:00 candle; six timeframe combinations; online signals equal the backtest on aggregated 4H candles |
| Execution safety (real modules, shared engine) | eight kinds of invalid input (malformed, duplicate, unordered, non-finite, missing, insufficient, empty, error body) between an entry and an exit: no decision, no order, no reversal, the owned position kept, and the next valid boundary acts; unavailable data never closes an owned position; stale cycles read and send nothing; a signal that becomes stale during a slow read sends no order |
| Recovery (real client, scheduler and supervisor) | Multiple-HMA DEMO outage: paused, recovered, the boundaries inside the outage never replayed, exactly one entry, each cycle's 4H selection logged |
| HMA | reads, selection call and probes unchanged |

Updated with the same intent (none skipped or weakened):

- `test_execution_assumptions.FormingCandleTests`: PR #8 pinned online decisions to
  the forming-candle window. The tests now assert that online decisions equal the
  completed-candle backtest decisions on the same broker responses, and still
  assert that the forming candle would have changed real decisions.
- `test_strategy_backtests.OnlineEquivalenceTests`: EMA-HMA and Multiple-HMA are
  driven at real UTC boundaries, with brokers that do and do not return the forming
  candle; every decision equals the backtest's (Multiple-HMA: except the
  weekend-reopening boundaries, which must not change the position).
- `test_strategy_migrations`, `test_scheduled_sessions`, `test_strategy_environments`,
  `test_shared_execution_safety`: the new reads and probes (201; 211 and 61) and
  patch points; an insufficient 4H history now skips cleanly instead of raising;
  `--long_term` validation before login.
- `ReportWarningTests`: the new warnings.

Existing order-confirmation, ownership, uncertain-outcome, reversal, LIVE-gate and
risk-limit tests are unchanged and pass.

## 6. Before/after signal comparison on identical data

Real Capital.com DEMO EURUSD ask candles, read once (read-only) on 2026-12-11 and
replayed offline (`MINUTE_5` × 1,000, `MINUTE_30` from 2026-10-01, `HOUR_4` × 801).
At every boundary the broker response was shaped as observed on DEMO just after a
boundary: ending with the forming candle, whose close is its first quote (the next
candle's open), and for HOUR_4 the candle in progress with the latest quote as its
close. Three variants decided on the same data, each with its own position fed back:

- **new online**: the real `strategy.signal(api, boundary)` of this branch;
- **old online**: the pre-#11 reads on the same response;
- **backtest**: the unchanged `EmaHmaStrategy`/`MultipleHmaStrategy` on the
  completed candles.

| | ema-hma (defaults) | multiple-hma (defaults) |
| --- | --- | --- |
| Boundaries | 799 (2026-12-08 09:05 → 12-11 03:50) | 757 (2026-11-19 09:00 → 12-11 03:00) |
| New online = backtest (signal and target) | **799 / 799** | **748 / 748** decided boundaries |
| New online, same result with a completed-only response | 799 / 799 | 748 / 748 |
| Cycles skipped by new online | 0 | 9, all Sunday 22:30, 23:00, 23:30 (reopening) |
| Old online signal ≠ new | 76 (trend 8, trigger 70) | 141 (vote 78, trigger 64) |
| Old target ≠ new (from flat) | 75 | 101 |
| Entries / exits: new · backtest · old | 58/57 · 58/57 · 68/68 | 40/40 · 40/40 · 62/62 |
| Broker HOUR_4 = aggregated 30-minute candles (open, close) | — | 316 / 316 buckets |

The old online inputs changed about one decision in ten. With the change, online and
backtest decide identically on the same completed candles; for multiple-hma the only
exceptions are the Sunday reopening boundaries, where online makes no decision (at
one of the 9 the backtest changed position; online followed at Monday 00:00).
This is signal equivalence only: fills, spreads, latency, financing and P&L are not
compared and are not claimed to match.

## 7. Historical backtesting regression

`tb-backtest` from an `origin/master` worktree (`6a60b89`) and from this branch,
with sockets blocked and the same cached data, in the configurations of PR #14 and
#15:

| Strategy | Configuration | Trades | trades.csv | trade_details.csv | equity.csv | report.json | equity.html |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| moving-average | 2026-10-13..10-31 | 2,426 | identical | identical | identical | identical | identical |
| sma | 2026-10-13..10-31 | 1,032 | identical | identical | identical | identical | identical |
| hma | 2026-10-13..11-10 | 59 | identical | identical | identical | identical | identical |
| ema-hma | 2026-10-13..11-10 | 382 | identical | identical | identical | `online_differences` only | warning text only |
| multiple-hma | 2026-10-13..11-10 | 56 | identical | identical | identical | `online_differences` only | warning text only |
| donchian | defaults (study) | 845 | identical | identical | identical | identical | identical |
| grid | snapshot 2024-01-02..04-01 | — | identical | identical | identical | identical | identical (and `grid_orders.csv`) |

The comparison was repeated on the final source (unchanged since `7ef34b4`) on
2026-12-11 against a fresh `origin/master` worktree, with the same results.
With `online_differences` removed, both `report.json` files equal the baseline; the
terminal reports differ only in the warning lines. The archived Donchian research
audit (`research/donchian/verify_results.py`, sockets blocked) passes: 201 runs,
20,798 trades. No research file changed.

## 8. DEMO validation

### 8.1 Method and safeguards

- **Harness** (kept outside the repository, in session scratch space). It is
  imported before the bot. It patches `requests.sessions.Session.send` so that any
  host other than `demo-api-capital.backend-capital.com` kills the process before
  transport, refuses `--real`/`--REAL`, and writes one credential-free audit line
  per request (method, path, resolution/max/from/to, status). It also checks that
  the connected client is the DEMO client before the first cycle. Self-test: a
  request to a non-DEMO host exited 97 before sending, and `--REAL` and `--real=1`
  exited 95.
- **Runs**: `tb-trade` itself, in-process (`trading_bot.tools.trade.main`), with
  the strategy defaults unless stated. Accelerated runs change only the CLI
  timeframe options and run the same signal and execution code.
- **Read-only (Phase A)**: `--read-only`. The client refuses every mutation
  (`forbid_mutations`). The harness also evaluates the strategy's own
  `signal(api, boundary)` on that read-only client after each probe, so the
  candle selection is observable without any order path. `--read-only` itself is
  unchanged (it never calculates signals).
- **Order-capable (Phase B)**: minimal size 100 (the DEMO minimum for EURUSD,
  GBPUSD and AUDUSD), one strategy per instrument, natural signals only. The harness keeps a
  private ledger of order requests and broker confirmations. Cleanup closes only
  deals whose `OPENED` confirmation is in that ledger and that are still listed,
  with one request each and no retry. Orders acknowledged on a run's last boundary
  are reconciled read-only first.
- **Starting state**: 0 positions and 0 working orders on the account
  (read-only check before Phase B).
- **Masking**: account `****0654`; deal IDs by their middle groups. No credential,
  token, account detail or raw log is committed. Raw logs, the ledger, the audit
  trail and the market data stay in scratch space.

### 8.2 Broker candle semantics (read-only probe, 2026-12-11 03:31 UTC)

| Read at 03:31:42 UTC | Newest `snapshotTimeUTC` | State |
| --- | --- | --- |
| EURUSD MINUTE_5 ×4 | 03:30 | forming (started 1 min 42 s earlier) |
| EURUSD MINUTE_30 ×4 | 03:30 | forming |
| EURUSD HOUR ×4 | 03:00 | in progress |
| EURUSD HOUR_4 ×8 | 00:00 (previous: 20:00, 16:00, 12:00, …) | in progress until 04:00 |
| EURUSD DAY ×4 | 2026-12-11 00:00 | in progress |

Historical windows (`from`/`to`) showed HOUR_4 candles starting at 00, 04, …, 20
UTC, a Sunday 2026-12-06 20:00 candle holding 22:00–23:30 (reopening at 22:00
UTC), and a Friday 2026-12-04 20:00 candle holding 20:00–21:30 (close at 22:00).
Every HOUR_4 candle whose window was covered equalled the aggregation of its
MINUTE_30 ask candles (open of the first, close of the last). The wider check
in section 6 found 316 of 316 equal.

### 8.3 Phase A: read-only, default timeframes (commit `b4b59bc`)

`tb-trade --strategy ema-hma --read-only --cycles 3` and
`tb-trade --strategy multiple-hma --read-only --cycles 4` (EURUSD). Audit: only
`POST /session` (login), `GET /session`, `/accounts`, `/ping` and
`/prices/EURUSD`; no other request. The EMA-HMA login first got HTTP 429 (two
logins in the same second). The existing startup recovery waited 67 s and
continued; no cycle was affected.

EMA-HMA (MINUTE_5; reads of 201 candles):

| Boundary (UTC) | Read at | Latest received | Latest completed = expected | Forming excluded | Used | Signal (trend, trigger) → target when flat |
| --- | --- | --- | --- | ---: | ---: | --- |
| 03:55 | 03:55:07 | 03:50 | 03:50 | 0 | 200 | (SELL, BUY) → FLAT |
| 04:00 | 04:00:06 | 04:00 | 03:55 | 1 | 200 | (SELL, BUY) → FLAT |
| 04:05 | 04:05:06 | 04:05 | 04:00 | 1 | 200 | (SELL, BUY) → FLAT |

Both response shapes occurred (the new candle not yet published at 03:55:07, and
published at 04:00:06). In both, the input was exactly the 200 candles completed
by the boundary.

Multiple-HMA (MINUTE_30 trigger, HOUR_4 vote; reads of 211 and 61 candles):

| Boundary (UTC) | HOUR_4 latest received | HOUR_4 used (newest) | HOUR_4 forming excluded | MINUTE_30 latest received → used | Signal (vote, trigger) → target when flat |
| --- | --- | --- | ---: | --- | --- |
| 04:00 (**4H completion boundary**) | 00:00 (04:00 not yet published) | **00:00–04:00**, eligible from 04:00 | 0 | 04:00 → 03:30 (1 excluded) | (SELL, BUY) → FLAT |
| 04:30 (**between 4H boundaries**) | 04:00 (in progress) | **00:00–04:00** reused | 1 | 04:30 → 04:00 (1 excluded) | (SELL, SELL) → SELL |
| 05:00 | 04:00 (in progress) | 00:00–04:00 reused | 1 | 05:00 → 04:30 (1 excluded) | (SELL, SELL) → SELL |
| 05:30 | 04:00 (in progress) | 00:00–04:00 reused | 1 | 05:00 → 05:00 (new candle not yet published) | (SELL, BUY) → FLAT |

At every boundary from 04:30 to 05:30, the 04:00–08:00 HOUR_4 candle was in the
response and was excluded, and the vote reused the same 210 completed candles. The
same EURUSD read-only selection was recomputed afterwards from a later read
(section 8.6) and gave the same signal at all 7 Phase A boundaries.

### 8.4 Phase B: order-capable runs with natural signals (commit `7ef34b4`)

Size 100, one run per instrument, no forced or synthetic signal. Deal IDs are
masked; levels are DEMO fills.

| Run | Command (`tb-trade --strategy …`) | Boundaries (UTC) | Decided / skipped | Orders (all confirmed) | End |
| --- | --- | --- | --- | --- | --- |
| B1 | `ema-hma --cycles 36` (EURUSD, defaults) | 04:10 → 07:05 | 36 / 0 | 3 entries, 3 exits | scheduled end, flat |
| B2 | `multiple-hma --symbol GBPUSD --cycles 16` (defaults) | 05:00 → 06:30 | 4 / 0 | 1 entry, 1 exit | SIGTERM after 06:30, flat, exit 143 |
| B3 | `multiple-hma --symbol AUDUSD --short_term MINUTE_5 --long_term HOUR --cycles 30` (accelerated) | 05:05 → 07:30 | 30 / 0 | 1 entry, 1 exit | scheduled end, flat |
| B4 | `ema-hma --cycles 4` (EURUSD) after the Friday close | planned 22:05 → 22:20 | **NOT TESTED** (section 8.5) | none | cancelled before start |

Broker confirmations (from the runs' own confirmation reads):

| Run | Boundary | Action | Signal at that boundary | Confirmation | Deal |
| --- | --- | --- | --- | --- | --- |
| B1 | 04:10 | open SELL | (SELL, SELL) | ACCEPTED, OPENED 1.07672 | `…7a62-9ad7…` |
| B1 | 04:45 | close | (SELL, BUY) | ACCEPTED, FULLY_CLOSED 1.07694 | `…7a62-9ad7…` |
| B1 | 05:35 | open SELL | (SELL, SELL) | ACCEPTED, OPENED 1.07733 | `…7a62-f939…` |
| B1 | 06:15 | close | (SELL, BUY) | ACCEPTED, FULLY_CLOSED 1.07767 | `…7a62-f939…` |
| B1 | 06:40 | open SELL | (SELL, SELL) | ACCEPTED, OPENED 1.0775 | `…7a63-5433…` |
| B1 | 06:55 | close | (SELL, BUY) | ACCEPTED, FULLY_CLOSED 1.0778 | `…7a63-5433…` |
| B2 | 05:00 | open SELL | (SELL, SELL) | ACCEPTED, OPENED 1.29045 | `…7a62-c959…` |
| B2 | 06:30 | close | (SELL, BUY)\* | ACCEPTED, FULLY_CLOSED 1.29123 | `…7a62-c959…` |
| B3 | 05:15 | open SELL | (SELL, SELL) | ACCEPTED, OPENED 0.64898 | `…7a62-e344…` |
| B3 | 05:55 | close | (SELL, BUY) | ACCEPTED, FULLY_CLOSED 0.64919 | `…7a62-e344…` |

\* B2 started before the harness logged signal values; its four values were
recomputed afterwards (section 8.6): (SELL, SELL) at 05:00, 05:30 and 06:00, and
(SELL, BUY) at 06:30, consistent with its entry, holds and exit.

Every order was acknowledged, then confirmed by the broker and reflected in the
positions before the run continued; ownership was recorded on each entry, and
every exit closed the run's own deal. No order was retried, no reversal was
requested (`REFUSE_REVERSAL`, never reached), and no run touched another
instrument.

Candle selection seen in the runs:

- **B1 (MINUTE_5)**: at 35 of 36 boundaries, the read 5–7 s after the boundary
  did not yet contain the new candle (`forming_excluded=0`); at one it did
  (`forming_excluded=1`). Both shapes gave the 200 candles completed by the
  boundary. The old code would have shifted its window at the one boundary.
- **B2 (defaults)**: HOUR_4 00:00–04:00 was the newest candle used at all four
  boundaries (05:00–06:30), with the 04:00 candle in progress excluded each
  time. The MINUTE_30 trigger used the candle that had just completed at each
  boundary, with or without the forming candle in the response.
- **B3 (accelerated)**: the HOUR selection had an identical fingerprint at the 11
  boundaries 05:05–05:55 (newest 04:00–05:00, the 05:00 candle in progress
  excluded) and switched at 06:00, exactly when 05:00–06:00 completed.
  At 07:00 it switched again (06:00–07:00), and so on. Each HOUR boundary also showed
  the late publication described in section 9.

**Shutdown.** B2 received SIGTERM after its 06:30 close: `Shutdown complete: no
further signals or orders. Open positions are not closed
(strategy_owned_positions=0 pending_orders=0)`, exit 143, no request after the
signal. B1 and B3 ended by `--cycles`: `Scheduled cycles complete … (strategy_owned_positions=0 pending_orders=0)`.

### 8.5 Skipped cycles on DEMO and end state

No cycle skipped naturally in B1–B3 (FX was open, and every expected candle was
present). The skip path is covered offline only (section 5: eight kinds of
invalid data between an entry and an exit, with no order, no close and no
reversal; a missing expected candle; delayed publication; insufficient history;
the weekend reopening, using candle shapes observed on DEMO).

**B4: NOT TESTED.** B4 was planned as an order-capable ema-hma run on EURUSD
after the Friday FX close (2026-12-11 22:05–22:20 UTC), to observe natural skipped
cycles with no orders against the real DEMO API. With the repository owner's
approval it was cancelled before it started (no request was made), because the
behavior is already covered by the offline regression tests. **Skipped cycles
and the market-closure behavior have therefore not been verified against the
real Capital.com DEMO API.** The multiple-hma weekend-reopening skip (Sunday
22:30–23:30 UTC) was not run on DEMO either.

**End state.** The cleanup reconciliation over the B1–B3 ledgers reported
`opened=5 confirmed_closed=5; listed=0 eligible=0 not_ours=0`, so cleanup sent
nothing. The account showed 0 positions and 0 working orders, as at the start,
and again in a final read-only check on 2026-12-11 at 11:08 UTC, after B4 was
cancelled.

### 8.6 Post-run verification against later candles

After the runs, the same markets were read again (read-only). For every
boundary, the selection was recomputed with the same boundary and count, and
the signal with the shared rules:

| Run | Boundaries | Online signal = recomputed | Online inputs = later inputs |
| --- | ---: | --- | --- |
| Phase A ema-hma | 3 | 3 / 3 | not fingerprinted |
| Phase A multiple-hma | 4 | 4 / 4 | not fingerprinted |
| B1 ema-hma | 36 | 36 / 36 | not fingerprinted |
| B2 multiple-hma | 4 | values not logged; recomputed values match its entry, holds and exit | not fingerprinted |
| B3 multiple-hma (accelerated) | 30 | 30 / 30 | 53 / 60 (section 9) |

## 9. Remaining online/backtest differences

Signal equivalence (same completed candles, same decision) now holds for both
strategies. What still differs:

- **Execution (both, unchanged by #11).** The simulation fills at the next candle's
  open; online sends a market order a few seconds after the boundary and acts only
  once the broker confirms it. Fills, spreads, slippage, latency, financing and
  P&L differ and are not claimed to match. LIVE limits (`--max-orders`, risk
  limits, broker stop) are not simulated (report warning `LIVE limits`).
- **Long-term candle source (multiple-hma).** Online uses the broker's HOUR_4
  candles, the simulation aggregates completed 30-minute candles and drops a bucket
  with a missing constituent. On DEMO the two matched in 316 of 316 buckets, but a
  broker candle cannot reveal a missing constituent.
- **Weekend reopening (multiple-hma).** Until the first 4H candle of the new
  session completes (Sunday 22:30–23:30 UTC in winter, from 21:30 in summer, with
  the defaults), the expected 4H candle does not exist, so online makes no
  decision; the simulation decides from Friday's last 4H candle. In the
  comparison this changed one position at one of nine such boundaries, and online
  followed at Monday 00:00.
- **Late publication of a completed candle (data latency, all strategies).** A
  candle is selected once its interval has ended, but its values are the
  broker's at the time of the read (5–8 s after the boundary). On DEMO, a
  just-completed candle sometimes did not yet contain its final ticks. In B3, 7 of
  60 selections differed from the same candles read later: 5 of 30 MINUTE_5 reads,
  and both HOUR reads at an hour boundary (06:00: close 0.6492 at the boundary,
  0.649 later; 07:00: 0.64977, then 0.64964). No signal changed in these runs, but
  one can, so online inputs can differ from the final historical candles the
  backtest uses. This was there before #11, applies equally to hma, and is not a
  forming-candle problem (the candle had ended). Reducing it would change when or
  how often a cycle reads (for example a short settle delay, or a re-read when the
  newest completed candle is not yet final), which belongs to the shared
  execution, outside this issue. Follow-up: issue #17.

The backtest report warnings (`online_differences`) state the execution, LIVE-limit,
long-term-candle and weekend differences; the data-latency difference is
documented here only, because it concerns every strategy and is not changed by #11.

## 10. Known limitations and unresolved issues

- **Hedging account**: only a netting DEMO account exists. #11 does not touch
  order execution; hedging stays covered offline (PR #14, #15).
- **Data latency**: a just-completed candle may lack its final ticks at the read
  (section 9). Not addressed here; follow-up for all strategies in issue #17.
- **Weekend reopening (multiple-hma)**: online makes no decision from the
  reopening until the first 4H candle of the session completes (Sunday
  22:30–23:30 UTC in winter); the backtest decides there from Friday's last 4H
  candle (section 9). This difference is intended, because the expected candle
  does not exist. It is verified offline, not on DEMO.
- **Not tested on DEMO**: natural skipped cycles (B4, cancelled with approval) and
  the weekend-reopening skip. Both are covered offline only (section 8.5).
- **Quiet or closed markets**: a period without a published candle (market
  closed, holiday, feed outage) skips the cycle, as for hma. EMA-HMA with the
  default `--days 7` skips every boundary while the market is closed. This is
  safe, and an open position is kept.
- **Publication timing**: a few seconds after the boundary the broker often does
  not yet list the new forming candle (observed in 35 of 36 B1 boundaries). This no longer
  matters, because the just-completed candle is the expected one either way. If
  the just-completed candle itself is missing, the cycle is skipped and is not
  retried later within the boundary (existing behavior, as for hma).
- **History size**: one Capital.com request returns at most 1,000 candles and one
  extra candle is read, so at most 999 completed candles are supported online
  (ema-hma max(`--long_period`, 3 × `--hma_period`) ≤ 999, multiple-hma
  `--hma_period` ≤ 333). Resolved by the review corrections: larger values are now
  refused before login (section 12). Before #11, `--long_period 1000` worked; it is
  now refused. No pagination is implemented.
- **multiple-hma equal timeframes**: online accepts `--long_term` equal to
  `--short_term`, the backtester does not (section 12, finding 3), so such
  configurations have no backtest and no equivalence claim.
- **`--long_term HOUR_2`/`WEEK`** are now refused before login. `HOUR_2` used to
  be synthesized from every second HOUR candle (`getHistoricalPricesList`), which
  is not a completed two-hour candle.
- Legacy `indicators.calculate_two_ema_result`/`calculate_multiple` (newest
  candles, forming included) are kept for compatibility and are documented as no
  longer used online.
- Unrelated observation, unchanged: `--read-only` never evaluates signals (by
  design), so this validation evaluated them in the harness.

## 11. Safety confirmation

- No LIVE authentication, LIVE request or LIVE order. No `--real`/`--REAL`. The
  harness blocked nothing because nothing tried.
- No change to order confirmation, ownership, uncertain-outcome handling,
  reversal policy, network recovery, stale-cycle protection, shutdown, the LIVE
  gate or any risk limit; their tests pass unchanged.
- An unavailable signal never becomes a FLAT decision: the engine receives None,
  reads no positions and sends nothing.
- Strategy defaults are unchanged. Historical backtest results are byte-identical
  (only the warning text changed). The Donchian research audit passes.
- Nothing sensitive is committed: no credentials, tokens, account details beyond
  the masked `****0654`, unmasked deal IDs, raw logs, ledgers or market-data
  caches.

## 12. Code review corrections (after `9f5ff02`)

Three review findings were fixed with minimal changes. Strategy defaults, rules,
formulas, thresholds, the execution engine, order handling, network recovery,
LIVE controls, hma and every backtest result are unchanged. Issue #17 (candle
publication latency) is not implemented, and no delay or repeated read was added.

### 12.1 Finding 1: strict candle timestamp alignment (P2)

**Problem.** `completed_closes()` accepted any completed candle that ended within
the last period, so at a 10:30 MINUTE_30 boundary a misaligned 09:45–10:15 candle
was accepted as the newest. `expected_start()` was diagnostic only.

**Resolution.** `completed_closes(..., aligned=True)` is an explicit strict policy,
which `indicators.completed_history()` (ema-hma and multiple-hma) always uses:

- the newest completed candle must start exactly at `expected_start(timeframe,
  boundary)`;
- every candle in the selected window must start on the UTC grid of its timeframe
  (whole seconds, epoch-aligned);
- otherwise the cycle is skipped (`misaligned_candle_data`, or
  `expected_candle_missing` for an aligned but stale candle).

The selection code is shared, not duplicated. Duplicate, unordered, malformed,
non-finite, stale, forming and insufficient data are handled as before. Gaps
between aligned candles (weekends, holidays, session breaks) are allowed. Only
starts are checked, never continuity. No look-ahead was added: only candles
completed by the boundary are considered. hma calls `completed_closes` without the
policy and keeps its previous behavior.

| At 10:30 UTC, MINUTE_30 | Before the correction | After |
| --- | --- | --- |
| newest completed 09:30–10:00 | skipped (stale) | skipped (`expected_candle_missing`) |
| newest completed 09:45–10:15 | **accepted** | skipped (`misaligned_candle_data`) |
| newest completed 10:00–10:30 | accepted | accepted |
| 10:30–11:00 in the response | excluded (forming) | excluded (forming) |

### 12.2 Finding 2: historical price request limit (P2)

**Problem.** The completed history is read with one extra candle, so 1,000
completed candles meant a request of 1,001. Capital.com allows at most 1,000
(`GET /prices/{epic}`: "max … Default = 10, max = 1000", `docs/api-coverage.md`;
already enforced by `MarketsAPI.getHistoricalPrices`). Such configurations
started, then failed at every cycle after login.

**Resolution.**

- The limit is named once, `api.markets.MAX_HISTORICAL_PRICES = 1000`, and the
  client uses it.
- `indicators.completed_history_request(count)` (= count + 1) is the single place
  for the extra candle. The reads and the read-only probes use it.
- `indicators.check_completed_history(count, …)` raises a clear error when the
  request would exceed the limit. ema-hma checks max(`--long_period`,
  3 × `--hma_period`); multiple-hma checks 3 × `--hma_period` and its fixed
  210-candle vote.
- Periods are checked with the backtest's own rules, now shared as
  `signals.check_period`/`check_ema_hma_periods`: ema-hma long ≥ 2, short ≥ 1 and
  below long, HMA ≥ 2; multiple-hma HMA ≥ 2. An explicit `0` no longer silently
  means the default.
- All checks run in `main()` before `network_policies()` and before any
  credential, connection or order, so they apply equally to read-only, DEMO and
  LIVE. They exit with an actionable CLI error (exit 2).
- No truncation, pagination or period change. Defaults are unchanged and valid
  (reads of 201, 211 and 61). `tb-backtest` is not limited.

Example: `tb-trade --strategy ema-hma --long_period 1000` →
`error: ema-hma max(--long_period, 3 x --hma_period) needs 1000 completed candles,
read as 1001 (the newest candle is usually still forming); Capital.com returns at
most 1000 candles per request, so at most 999 completed candles are supported
online; use a smaller --long_period or --hma_period`.

Backward compatibility: only ema-hma `--long_period 1000` worked before #11 and is
now refused. Also newly refused, all already broken or meaningless online: an
explicit `0`, negative periods, `--hma_period` ≥ 334 (already over the limit
before #11), and an ema-hma short period not below the long one. Documented in
`docs/cli.md` and `CHANGELOG.md`.

### 12.3 Finding 3: multiple-hma timeframe compatibility (P3)

Online behavior is kept (backward compatible): `--long_term` may equal
`--short_term` (e.g. `MINUTE_30`/`MINUTE_30`). The backtester requires the
long-term timeframe to be at least twice the signal timeframe, so such
configurations cannot be evaluated with the existing multiple-hma backtester.
Online/backtest signal equivalence applies only to configurations both support.

| Short term | Long term | Online | Backtest |
| --- | --- | --- | --- |
| MINUTE_5 | HOUR | supported | supported |
| MINUTE_30 | HOUR_4 | supported | supported |
| MINUTE_15 | MINUTE_30 | supported | supported |
| MINUTE_30 | MINUTE_30 | supported | not supported |

Rejecting equal timeframes online was not chosen. Nothing in the online code
needs a ratio of 2 (both reads use completed candles of their own timeframe), and
rejecting it would break existing command lines. The backtest's minimum ratio and
its results are unchanged. Documented in the `--long_term` help, `docs/cli.md`,
`docs/strategy-backtesting.md` and the module docstring.

### 12.4 Regression tests added (`tests/test_completed_candle_signals.py`)

| Class | Covers |
| --- | --- |
| `StrictAlignmentTests` | the review's 10:30 example (stale, misaligned, accepted, forming); a misaligned latest candle is accepted only without the policy; a misaligned candle inside the window skips, outside it does not matter; sub-second, offset (`+08:00`) and malformed timestamps; exact HOUR_4 completion at 12:00, the 08:00 candle not yet published, a misaligned 06:00 HOUR_4 candle, DAY alignment; weekend gaps for MINUTE_5, MINUTE_30 and HOUR; both strategies skip a misaligned candle in each of their timeframes and accept aligned data; hma keeps its rule |
| `HistoryLimitTests` | the client limit (1,000 allowed, 1,001 refused); requests of 501, 999, 1,000 (exactly the limit) and above; defaults and the largest valid values (`--long_period 999`, `--hma_period 333` → reads of 1,000); excessive EMA long and HMA periods for both strategies, with and without `--read-only`; invalid periods (0, negative, 1, short ≥ long); `--REAL` refused by the same check; in every case exit 2, no connection and no engine start |
| `TimeframeCompatibilityTests` | supported combinations online and in the backtest, including equal timeframes (online only); an equal-timeframe online decision on completed candles |
| `ExecutionSafetyTests` (extended) | two more invalid inputs between an entry and an exit, a misaligned newest candle and a misaligned candle inside the window: no decision, no order, no close, no reversal, with reason `misaligned_candle_data` |

The existing `HmaUnchangedTests` still asserts that hma calls the selection with no
keyword argument (so no strict policy), the same reads and the same probes.

### 12.5 Validation after the corrections

| Check | Result |
| --- | --- |
| Offline suite (`uv run --locked tb-check-offline`) | **907 passed**, 0 failed, 0 skipped (892 before the corrections) |
| `uv sync --locked`, `tb-check-environment`, `git diff --check` | pass |
| Seven-strategy backtest regression (fresh `origin/master` worktree against this branch, same cached data) | all `trades.csv`, `trade_details.csv` and `equity.csv` byte-identical to master (moving-average 2,426 trades, sma 1,032, hma 59, ema-hma 382, multiple-hma 56, donchian 845, grid 0); ema-hma and multiple-hma `report.json` and `equity.html` byte-identical to the run before the corrections (only the #11 warning differs from master) |
| Donchian research audit (`verify_results.py`, network blocked) | PASS, 201 runs, 20,798 trades |
| Offline replay of the DEMO candles captured on 2026-12-11 (section 6 data) | 0 misaligned of 4,255 candle starts; 39 market-closure gaps; at all 13,028 replayed boundaries (MINUTE_5 × 200, MINUTE_30 × 60, HOUR_4 × 210) the strict policy returned exactly what the previous policy returned |
| Read-only DEMO check (2026-12-11 11:3x UTC, audited harness, only login and `GET` requests) | EURUSD, GBPUSD, AUDUSD × ema-hma defaults, multiple-hma defaults and multiple-hma MINUTE_5/HOUR: every read (201, 211, 61) returned HTTP 200, 0 misaligned rows of 2,235, every newest completed candle equal to `expected_start`, and a signal at the 11:30 boundary in all 9 configurations |
| CLI (`tb-trade`, network blocked) | invalid and oversized configurations exit 2 with the messages above, before any connection |

The order-capable DEMO runs (B1–B3) were not repeated. The corrections do not
change execution or the decisions on well-formed broker data: the replay and the
read-only check show that the strict policy accepts every real candle the earlier
runs used. B4 remains NOT TESTED (section 8.5).

### 12.6 Remaining limitations

Unchanged from section 10: completed-candle publication latency (issue #17), the
multiple-hma weekend-reopening difference, the DEMO gaps (B4, weekend reopening),
the netting-only DEMO account, and execution differences. New, by design:
configurations needing more than 999 completed candles are refused online, and
equal multiple-hma timeframes cannot be backtested.
