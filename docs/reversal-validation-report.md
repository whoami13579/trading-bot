# Validation report: confirmed stop-and-reverse (issue #10)

Issue #10 · builds on PR #14 (issue #9) ·
design: [shared execution, stop-and-reverse](shared-execution.md#stop-and-reverse-issue-10)

This report records the offline, backtest and controlled DEMO validation of the
confirmed stop-and-reverse for moving-average and sma. It validates execution
correctness and safety, not profitability. **DEMO validation is not evidence of
LIVE readiness.** No LIVE authentication, request or order occurred.

A later review correction (LIVE reversal closes now require the same
`FULLY_CLOSED` confirmation as DEMO) was validated **offline only**; see
[review correction](#review-correction-live-closure-confirmation). The DEMO
evidence below predates it and was not repeated.

Statuses: **PASS**, **FAIL**, **NOT TESTED**. Evidence sources:

- **DEMO**: observed on the real Capital.com DEMO API
  (`demo-api-capital.backend-capital.com`).
- **Offline**: deterministic tests with mocked brokers
  (`uv run --locked scripts/check_offline.py`). Offline evidence is never counted
  as a DEMO observation.

## Executive summary

- **Both strategies completed natural reversals in both directions on DEMO.**
  - sma: 2 reversals (SELL→BUY, BUY→SELL).
  - moving-average: 4 reversals (BUY→SELL, SELL→BUY, BUY→SELL, SELL→BUY).
- Every reversal used the same request sequence:
  1. `DELETE /positions/{owned dealId}`;
  2. a confirmation `ACCEPTED` with `affectedDeals=[that deal, FULLY_CLOSED]`;
  3. a position list without the deal;
  4. session and account revalidation;
  5. **one** opposite `POST /positions`, confirmed `OPENED` and listed before
     ownership was recorded.
- No opposite order was sent over an open position. At most one EURUSD position
  existed at any time. No request was duplicated or retried, and none returned
  anything but HTTP 200.
- After each completed transition, the confirmed net position matched the
  backtest's direction (±100). The close-to-entry gap was 5–6 s.
- The account is **netting**, the only DEMO account available. Hedging behavior
  is covered offline only.
- Offline: 806 tests before the change, **847** after. Backtests of all seven
  strategies are unchanged against `origin/master`. Only the moving-average and
  sma warning text changed.
- No defect was found during DEMO validation. One observation about `--cycles`
  is recorded below (existing behavior, unchanged).

## Tested commit and environment

| Item | Value |
| --- | --- |
| Tested commit | `5088c0e` (branch `feature/confirmed-reversal`, base `0a4ae77` = `origin/master`). The code under test is in `cf1166d`; `5088c0e` changes only the backtest warning text. `dbf0294` and `882b386` change documentation only; the later review correction changes the LIVE gate path and was not run on DEMO (see [review correction](#review-correction-live-closure-confirmation)) |
| Validation window | 2026-12-01 13:02–14:37 UTC (Tuesday, FX market open) |
| Host | WSL2 (Linux 6.18); uv 0.12.11; Python 3.12.10; `uv run --locked` environment |
| Broker | Capital.com **DEMO** only. Account `****0654`, USD, `hedgingMode=false` (**netting**) |
| Instrument and size | EURUSD, 100 (strategy defaults); one-minute boundaries (fixed for both strategies) |
| Account state before | no positions, no working orders (the US500 position recorded in the PR #14 report was no longer open) |
| LIVE | **None.** `--REAL`/`--real` was never passed. The harness refuses those flags and kills the process on any request to a non-DEMO host. It never fired |

## Method

Each strategy ran through the unchanged `tb-trade` entry point with default
options, inside a validation harness kept outside the repository (session
scratch directory). The harness changes nothing in the code under test. It:

1. refuses LIVE flags and exits on any request to a host other than the DEMO host;
2. writes one audit line per HTTP request: UTC time, method, path, status, plus,
   for orders, the deal reference; for `GET /positions`, the listed deals; and for
   `GET /confirms`, the confirmation summary. Headers, credentials and tokens
   are never recorded.

A separate read-only observer (its own DEMO session, mutations refused by the
client) snapshotted the environment, account mode, positions and working
orders before, between and after the runs. A cleanup tool closed only deals
whose `OPENED` confirmation is in the validation ledger, after re-checking that
they were open. Raw identifiers stayed in the private scratch ledger. Deal IDs
are masked below by their distinguishing middle groups (`…b98d-049d…`). On this
account, close references are `p_` followed by the closed deal ID, and open
references are masked the same way (`o_…4d90-bea8…`).

```bash
uv run --locked scripts/check_offline.py
uv run --locked tb-check-environment
tb-trade --strategy sma --read-only --cycles 2
tb-trade --strategy moving-average --read-only --cycles 2
tb-trade --strategy sma --cycles 45
tb-trade --strategy moving-average --cycles 45
git diff --check
```

## Results by strategy

| Strategy | Read-only preflight | Entry confirmed | BUY→SELL | SELL→BUY | Repeated | No opposite order over a position | Overall |
| --- | --- | --- | --- | --- | --- | --- | --- |
| sma | PASS (21 MINUTE prices, 2 cycles) | PASS | PASS | PASS | 2 reversals | PASS | **PASS** |
| moving-average | PASS (20 MINUTE prices, 2 cycles) | PASS (after the unchanged startup wait) | PASS ×2 | PASS ×2 | 4 reversals | PASS | **PASS** |

### sma (`--cycles 45`, 13:06:16–13:51:05 UTC, exit 0)

| UTC | Request | Reference | Broker result | Position list afterwards | Net |
| --- | --- | --- | --- | --- | ---: |
| 13:07:06 | open SELL 100 | `o_…4d90-bea8…` | ACCEPTED, `…b98d-049d…` OPENED | SELL `…b98d-049d…` | −100 |
| 13:20:06 | close `…b98d-049d…` | `p_…b98d-049d…` | ACCEPTED, `…b98d-049d…` FULLY_CLOSED (13:20:07) | empty | 0 |
| 13:20:11 | open BUY 100 | `o_…4a49-9c27…` | ACCEPTED, `…d033-049d…` OPENED | BUY `…d033-049d…` | **+100** |
| 13:28:06 | close `…d033-049d…` | `p_…d033-049d…` | ACCEPTED, `…d033-049d…` FULLY_CLOSED (13:28:06) | empty | 0 |
| 13:28:11 | open SELL 100 | `o_…4a55-95ea…` | ACCEPTED, `…dd3e-049d…` OPENED | SELL `…dd3e-049d…` | **−100** |

Between each close confirmation and the entry, the audit shows:

1. the reconciling `GET /positions` (empty);
2. the engine's own `GET /positions` (empty);
3. `GET /ping`, `GET /session` and `GET /accounts` (session and account
   revalidation);
4. exactly one `POST /positions`.

The log shows `Reversal requested` → `Order confirmed operation=close` →
`Reversal entry submitted` → `Order confirmed operation=open` →
`Position ownership recorded`. The run ended at `--cycles` holding one owned
SELL. It was not closed by the strategy, as designed (`strategy_owned_positions=1
pending_orders=0`).

### moving-average (`--cycles 45`, 13:51:41–14:36:11 UTC, exit 0)

No order was sent during the startup wait. The first entry came at the eighth
boundary (13:59).

| UTC | Request | Reference | Broker result | Position list afterwards | Net |
| --- | --- | --- | --- | --- | ---: |
| 13:59:06 | open BUY 100 | `o_…435d-9e88…` | ACCEPTED, `…196f-049d…` OPENED | BUY `…196f-049d…` | +100 |
| 14:01:06 | close `…196f-049d…` | `p_…196f-049d…` | ACCEPTED, FULLY_CLOSED (14:01:07) | empty | 0 |
| 14:01:12 | open SELL 100 | `o_…46bb-b951…` | ACCEPTED, `…2017-049d…` OPENED | SELL `…2017-049d…` | **−100** |
| 14:23:06 | close `…2017-049d…` | `p_…2017-049d…` | ACCEPTED, FULLY_CLOSED (14:23:07) | empty | 0 |
| 14:23:11 | open BUY 100 | `o_…4c52-9a1b…` | ACCEPTED, `…48f2-049d…` OPENED | BUY `…48f2-049d…` | **+100** |
| 14:33:06 | close `…48f2-049d…` | `p_…48f2-049d…` | ACCEPTED, FULLY_CLOSED (14:33:07) | empty | 0 |
| 14:33:11 | open SELL 100 | `o_…4914-a926…` | ACCEPTED, `…6861-049d…` OPENED | SELL `…6861-049d…` | **−100** |
| 14:36:06 | close `…6861-049d…` | `p_…6861-049d…` | ACCEPTED, FULLY_CLOSED (14:36:07) | empty | 0 |
| 14:36:11 | open BUY 100 | `o_…40ab-8e85…` | ACCEPTED, `…74f8-049d…` OPENED (read-only reconciliation, 14:36:35) | BUY `…74f8-049d…` (observer, 14:36:39) | **+100** |

The last reversal happened on the 45th and final boundary. The process
therefore exited right after the entry's HTTP 200, before its scheduled
confirmation poll. It reported `pending_orders=1` and the existing critical
warning `1 acknowledged order(s) are not yet confirmed by the broker`. The order
was reconciled read-only: `ACCEPTED`, `OPENED`, the only listed position. This is
the existing `--cycles` exit behavior, not a reversal defect (see
[observations](#findings-and-observations)).

### Net position after each completed transition

| Signal | Expected (backtest) | sma (DEMO) | moving-average (DEMO) |
| --- | ---: | ---: | ---: |
| 1st | entry side ±100 | −100 (SELL) | +100 (BUY) |
| 2nd | opposite | +100 | −100 |
| 3rd | opposite | −100 | +100 |
| 4th | opposite | — | −100 |
| 5th | opposite | — | +100 |

The exact BUY, SELL, BUY, SELL → +100, −100, +100, −100 sequence for a fixed size
of 100 is verified offline on netting and hedging accounts
(`TransitionTests`, `ReversalExecutionTests`), including the broker request
sequence.

## Requirement coverage

| Requirement | Status | Evidence |
| --- | --- | --- |
| Current position verified from the broker before the close | PASS | DEMO: `GET /positions` immediately before every `DELETE` showed exactly the owned deal |
| Only the owned deal is closed, by its deal ID | PASS | DEMO: every `DELETE /positions/{id}` targeted the deal named by the previous `OPENED` confirmation. Offline: unowned positions are never closed (`OwnershipAndStalenessTests`) |
| Complete closure confirmed before the opposite entry | PASS | DEMO: 6/6 `FULLY_CLOSED` confirmations, then an empty list, before each entry. Offline: call order (`test_the_closure_is_confirmed_and_reconciled_before_the_opposite_entry`) |
| Confirmation reconciled with the position list | PASS | DEMO: reconciling `GET /positions` after each confirmation. Offline: accepted-but-still-listed stays pending and stops at the deadline |
| Revalidation (freshness, account, ownership, shutdown, budget) | PASS | DEMO: positions re-read; `ping`/`session`/`accounts` before each entry. Offline: stale, shutdown, unowned and LIVE-budget tests |
| One opening order per reversal; ownership recorded after confirmation | PASS | DEMO: one `POST` per reversal, confirmed `OPENED` and listed before `Position ownership recorded` |
| Never an opposite order over an open position | PASS | DEMO: every `POST` followed an empty position list. Offline: netting and hedging accounts receive identical requests |
| No duplicate or retried order | PASS | DEMO: 14 strategy order requests, each sent once, all HTTP 200. Offline: every failure test asserts the exact request list |
| Netting account | PASS | DEMO (`hedgingMode=false`) and offline |
| Hedging account | NOT TESTED on DEMO | Only a netting DEMO account is available. Offline: `TransitionTests` (hedging mode), `ReversalExecutionTests` |
| Delayed, missing, rejected, partial or inconsistent close confirmations | NOT TESTED on DEMO (by design; not reproducible on demand) | Offline: `ConfirmationTimingTests`, `RejectedAndPartialClosureTests` |
| Network failure during the close, the confirmation or the entry | NOT TESTED on DEMO | Offline: `NetworkTests` (DEMO resume without a duplicate; uncertain mutations and LIVE never resume) |
| Shutdown at every reversal stage | NOT TESTED on DEMO | Offline: `ShutdownTests` (during the close request, while confirming, while revalidating) |
| Unrelated position appearing during a reversal | NOT TESTED on DEMO | Offline: `test_an_unrelated_position_appearing_during_the_reversal_blocks_the_entry`. The PR #14 DEMO report covers unowned positions blocking entries |
| LIVE `--max-orders`, charges, broker stop | NOT TESTED on DEMO (no LIVE authorized) | Offline with the real LIVE gate: `ReversalExecutionTests` (`--max-orders 1` and `2`, cumulative charges), `LiveReversalTests`, moving-average LIVE migration tests |
| LIVE reversal close confirmed `FULLY_CLOSED` (review correction) | NOT TESTED against the LIVE API (not authorized) | Offline with the real sma strategy, engine, LIVE client and gate, mocked broker: `LiveGateClosureTests` (17 tests with `ReversalCloseRequestTests`) |
| `--read-only` | PASS | DEMO: both preflights only read. Offline: `test_read_only_never_reverses_or_orders` |
| Other strategies unchanged | PASS (offline and backtests) | `test_each_strategy_declares_its_policy` (hma, ema-hma, multiple-hma keep `REFUSE_REVERSAL`); full suite; byte-identical backtests |

## DEMO orders and reconciliation

| # | Run | Strategy orders | Cleanup closes |
| --- | --- | --- | --- |
| 1 | sma | 3 opens, 2 reversal closes | 1: `…dd3e-049d…` at 13:51:22, ACCEPTED, FULLY_CLOSED |
| 2 | moving-average | 5 opens, 4 reversal closes | 1: `…74f8-049d…` at 14:36:50, ACCEPTED, FULLY_CLOSED |

- 14 strategy-generated order requests and 2 cleanup closes, run sequentially;
  no two runs overlapped.
- 8 EURUSD deals, each opened once and closed once. At most one position was
  open at any time.
- Request totals: sma 251 and moving-average 262, all HTTP 200 and all on the
  DEMO host.
- **Final reconciliation (observer, 14:36:57 UTC):** no positions, no working
  orders, `hedgingMode=false`, the same account `****0654`. Nothing outside this
  validation existed or was touched.

## Offline tests

| Run | Result |
| --- | --- |
| Baseline `origin/master` (`0a4ae77`), `uv run --locked scripts/check_offline.py` | 806 tests, OK |
| `cf1166d` (implementation and tests) | 847 tests, OK in the checkout. Run from a detached scratch worktree, 845 passed and two `test_package_layout` tests failed. Those two fail identically for unmodified `origin/master` run the same way, because they check the installed package location |
| Final tree, `uv run --locked scripts/check_offline.py` | 847 tests, OK |
| `uv run --locked tb-check-environment` | passed ("no accounts contacted or trades performed") |
| `git diff --check` | clean |

New: `tests/test_confirmed_reversal.py` (38 tests). Changed to the new behavior,
with the same intent:

- `ReversalExecutionTests`: netting and hedging accounts reach the simulated
  ±100 sequence with identical requests; LIVE with `--max-orders 2` and `1`;
  the cumulative charge limit after the close;
- the moving-average LIVE migration test, now split into a completed reversal
  and a stop at the default limit;
- the sma and moving-average `OnlineEquivalenceTests`, which run to the end of
  the series and check every decision plus one close per reversal.

No test was skipped or deleted.

## Backtesting regression

`tb-backtest` was run from `origin/master` (`0a4ae77`, separate worktree) and from
this branch with sockets blocked and the same cached data. Configurations as in
PR #14: moving-average and sma `--start 2026-10-13 --end 2026-10-31`; hma, ema-hma
and multiple-hma `--start 2026-10-13 --end 2026-11-10`; donchian defaults; grid
`--data-source snapshot --start 2024-01-02 --end 2024-04-01`.

| Strategy | Trades | trades.csv | trade_details.csv | equity.csv | grid_orders.csv | report.json | equity.html |
| --- | ---: | --- | --- | --- | --- | --- | --- |
| moving-average | 2,426 | identical | identical | identical | — | `online_differences` text only | warning text only |
| sma | 1,032 | identical | identical | identical | — | `online_differences` text only | warning text only |
| hma | 59 | identical | identical | identical | — | identical | identical |
| ema-hma | 382 | identical | identical | identical | — | identical | identical |
| multiple-hma | 56 | identical | identical | identical | — | identical | identical |
| donchian | 845 | identical | identical | identical | — | identical | identical |
| grid | — | identical | identical | identical | identical | identical | identical |

For moving-average and sma, `report.json` with `online_differences` removed is
identical to the baseline. No unexpected regression was found, and no
backtesting logic changed.

## Findings and observations

1. **No defect found** in the reversal implementation during DEMO validation.
2. **Real close confirmations match the strict check.** Every DEMO close
   confirmation carried `affectedDeals=[{closed dealId, FULLY_CLOSED}]`, so the
   new `require_full_close` rule never stopped a valid reversal. The
   confirmation's `direction` is the closing side (opposite to the position),
   and `epic` is present.
3. **Reversal latency.** The close request to the opposite entry took 5–6 s.
   About 1 s was the close confirmation and position list. About 3 s was the
   session and account revalidation (`ping`, `session`, `accounts`). The 60 s
   signal window was never at risk. The simulation fills both legs at one
   price, so this delay is one source of fill differences.
4. **Existing `--cycles` behavior (unchanged; documented).** An order
   acknowledged on the final boundary is not confirmed by the process before it
   exits. The exit reports it and requires reconciliation. This is the same for
   every strategy and entry, and it occurred here because a reversal fell on
   boundary 45. A possible follow-up, outside #10, is to let a bounded
   `--cycles` run poll pending confirmations once before exiting.

## Not verified on DEMO (and why)

- A **hedging** DEMO account: none is available. The account mode was not
  changed. The offline tests cover hedging, and the requests are identical by
  construction.
- Delayed, missing, rejected, partial and inconsistent confirmations, network
  failures, shutdowns and unrelated positions **during** a reversal: these cannot
  be produced on demand without fault injection. They are covered offline.
- Anything LIVE, including `--max-orders`, charge limits and broker stops on the
  opposite entry: not authorized. These are covered offline with the real LIVE
  gate.

## Review correction: LIVE closure confirmation

**Finding (confirmed).** In DEMO a reversal close is accepted only when its
confirmation is `ACCEPTED` for the submitted reference, `affectedDeals` is
exactly the owned deal with status `FULLY_CLOSED`, and the position list no
longer shows the deal (`PendingOrders`, `require_full_close`). The LIVE gate
(`risk/live_execution.py`) checked the status, the reference and the position
list, but never read `affectedDeals` for a close, and the engine had no way to
tell the gate that a close was a reversal. A LIVE reversal could therefore open
the opposite side after a `PARTIALLY_CLOSED`, other-deal or empty confirmation,
provided the deal had left the list. The existing real-gate LIVE reversal tests
did not catch it: their close confirmation had no `affectedDeals` at all.

**Correction.** The engine's reversal close calls
`closePosition(dealId, require_full_close=True)`. The LIVE client passes this to
`LiveExecution.execute()`, which, after the existing accepted/reference check
and before the position-list check, requires
`network_recovery.fully_closed(confirmation, dealId)`. That is the predicate DEMO
uses, now shared. Failure raises `live_close_not_fully_closed` inside the gate:
`LiveSafetyStop`, the gate disarmed, the journal still `pending` and still
owning the deal, so the opposite entry is never sent and a restart is refused
until manual reconciliation. Ordinary closes call `closePosition(dealId)`
exactly as before, so FLAT closes and every other strategy are unchanged in DEMO
and LIVE. No CLI option, default or LIVE limit changed.

| Requirement before the opposite entry | DEMO (before and after) | LIVE before | LIVE after |
| --- | --- | --- | --- |
| Confirmation `ACCEPTED` | yes | yes | yes |
| Confirmation for the submitted reference | yes | yes | yes |
| `affectedDeals` exactly the owned deal | yes | **no** | yes |
| That deal `FULLY_CLOSED` | yes | **no** | yes |
| Deal absent from the position list | yes (pending until it is) | yes (stop otherwise) | yes (stop otherwise) |
| LIVE gate limits, journal, ownership, no retry | — | yes | yes (unchanged) |

### Evidence, by source

- **Real DEMO (previous validation, not repeated).** The six reversal closes and
  two cleanup closes above were all confirmed `ACCEPTED` with
  `affectedDeals=[{closed deal, FULLY_CLOSED}]`. That is the shape the corrected
  LIVE gate requires. The DEMO path's code did not change; only its check moved
  into a shared function.
- **Offline LIVE (new).** `tests/test_confirmed_reversal.py::LiveGateClosureTests`
  runs the real sma strategy, the shared engine, the real LIVE `TradingApi` and
  the armed `LiveExecution` gate, with only the broker mocked (the HTTP transport
  and read endpoints). Each test asserts the HTTP mutation sequence, the gate's
  inputs, the confirmation reads, the gate and journal state, refusals of later
  requests before the transport, and the refused restart. Covered: a valid
  `FULLY_CLOSED` reversal (`POST`, `DELETE`, `POST`, `DELETE` with
  `--max-orders 2`); `--max-orders 1` (close, then stop flat); `PARTIALLY_CLOSED`;
  missing `affectedDeals` and 17 empty or malformed shapes (wrong types, missing
  or null fields, `OPENED`/`DELETED`/`AMENDED`, wrong case); another deal; several
  deals; `REJECTED`; another reference; `FULLY_CLOSED` while still listed;
  inconsistent confirmations with the deal already gone; a failure with opening
  budget left (no extra opening is counted); ordinary LIVE closes unchanged
  (no `affectedDeals` accepted, list still required). Every failure ends after
  exactly `POST /positions` and `DELETE /positions/owned`. There is no opposite
  entry and no second close or retry. `ReversalCloseRequestTests` pins that only
  reversal closes ask for the full closure (DEMO and LIVE), and that the DEMO
  client sends the same request either way. With the gate check disabled, 27 of
  these cases fail.
- **Backtests (re-run).** All seven strategies with the configurations above, run
  from the previous head (`dbf0294`) and from the corrected tree, with sockets
  blocked and the same cache. Every output file is byte-identical. Backtesting
  imports none of the changed code.
- **Offline suite.** 847 tests before the correction and **864** after, OK with
  `scripts/check_offline.py` and `TZ=UTC tb-check-offline`.
  `tb-check-environment` passed and `git diff --check` is clean. Existing tests
  changed only in their fakes: the DEMO brokers accept the new keyword, and the
  real-gate fixture of `ReversalExecutionTests` now answers a close as DEMO did
  (`FULLY_CLOSED`). The ordinary-close fixture is unchanged.

### Not verified against a real broker

- The corrected LIVE path has not run against the LIVE API. No LIVE
  authentication, request or order was made, and `--REAL` was never used.
- Capital.com's public API reference documents `affectedDeals[].status` only
  through an `OPENED` example. `FULLY_CLOSED` and `PARTIALLY_CLOSED` are taken
  from real DEMO confirmations, not from the documentation. If LIVE reports a
  full close differently, the gate stops after the close and before any
  opposite entry. That fails closed, but it would need manual reconciliation.
- The new check was not run on DEMO: the DEMO path is unchanged, and the DEMO
  confirmation shape it relies on is already recorded above.
