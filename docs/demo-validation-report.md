# Controlled DEMO validation report: shared single-position execution

Issue #9 · PR #14 · plan: [demo-validation-plan.md](demo-validation-plan.md)

This report records the execution of the controlled DEMO validation of the shared
single-position execution (`src/trading_bot/execution/single_position.py`) for the
five order-capable strategies. It validates execution correctness and safety, not
profitability. **Successful DEMO validation is not evidence of LIVE readiness.**
LIVE still requires the existing LIVE preflight, verified fee evidence and the
account holder's explicit authorization.

Statuses: **PASS**, **FAIL**, **BLOCKED**, **NOT TESTED**. Every row says where the
evidence comes from:

- **DEMO**: observed on the real Capital.com DEMO API (`demo-api-capital.backend-capital.com`).
- **DEMO + injected fault**: the real DEMO API, with a process-local fault injected by
  the validation harness (see [Method](#method)). The broker state is real; the fault is
  synthetic.
- **Offline**: deterministic tests with mocked brokers (`uv run --locked scripts/check_offline.py`).
  Offline evidence supplements DEMO evidence and is never counted as a DEMO observation.

## Executive summary

- **All five strategies ran on the shared engine against the real Capital.com DEMO
  API, and every DEMO scenario that was run passed.** Natural signals drove
  entries for all five. Natural, strategy-driven closes were confirmed for hma,
  ema-hma and multiple-hma. sma and moving-average stopped safely at their first
  natural reversal (`reversal_requires_confirmed_close`), with no second order.
- Every strategy order was confirmed through `/confirms/{dealReference}`. The
  confirmed `affectedDeals[0].dealId` always matched the deal in the next position
  list. Ownership was recorded only after that, and only owned deals were closed.
- Unowned positions (an earlier run's leftover and a deliberate external fixture)
  blocked BUY and SELL entries and were never closed or adopted. The pre-existing
  US500 position never blocked an EURUSD entry. A restarted process adopted
  nothing.
- Recovery was observed on DEMO with process-local fault injection:
  - a 185 s outage: pause, re-authentication, reconciliation and resumption, with
    the missed boundary skipped and ownership kept;
  - a synthetic 401: one re-login;
  - a transient read failure: retried;
  - a confirmation held "not yet published" across a boundary: skipped, no
    duplicate.

  Stale boundaries were rejected before any read. SIGINT and SIGTERM stopped
  safely without closing anything.
- **No defect in the shared execution was found; no code behavior was changed.**
  One documentation inaccuracy was corrected: ema-hma and multiple-hma inputs end
  with the just-completed *or* the just-started candle, depending on broker
  timing (#11). One pre-existing tool side effect is recommended for a follow-up
  issue.
- Offline: 806/806 before and after. The seven-strategy backtests are unchanged
  against `origin/master`.
- **Not verified on DEMO:**
  - a hedging account (only a netting account exists);
  - the default `MINUTE_30` timeframes of hma and multiple-hma for order
    execution (read-only only);
  - per-strategy repetition of the outage test (run once, on hma);
  - uncertain or rejected order outcomes and the confirmation deadline (offline
    only, by design);
  - anything LIVE.
- 11 strategy-generated order submissions, 1 fixture order and 6 recorded
  cleanup closes; the DEMO account ended with no EURUSD position or working
  order.

## Tested commit and environment

| Item | Value |
| --- | --- |
| Tested commit | `9a5bd56ca91d7c8c1295f8b1478eaed38014487a` (PR #14 head at the start of validation; base `cc65b1d` = `origin/master`) |
| Branch | `refactor/shared-online-execution` |
| Validation window | 2026-12-01 06:14 UTC – 10:00 UTC (Tuesday, FX market open) |
| Host | WSL2 (Linux 6.18), local time zone Asia/Taipei (UTC+8, whole-hour offset) |
| Toolchain | uv 0.12.11, Python 3.12.10, `uv run --locked` |
| Broker | Capital.com **DEMO** only. Account `****0654`, USD, `hedgingMode=false` (**netting**) |
| Instrument and size | EURUSD, 100 (strategy default) |
| Pre-existing account state | One US500 BUY 0.01 position (`…74b7-d126…`, opened 2026-11-19, not created by this validation) and no working orders. No EURUSD position. It was never modified, and it served as the "position on an unrelated instrument" case |
| LIVE | **No LIVE authentication, request or order occurred.** `--REAL`/`--real` was never passed; the harness refuses those flags and hard-stops on any request to a host other than the DEMO host (none occurred) |

## Method

All strategy runs used the unchanged `tb-trade` entry point, run in-process by a
validation harness kept outside the repository (session scratch directory). The
harness changes nothing in the code under test. It:

1. refuses `--REAL`/`--real` and exits the process on any request to a non-DEMO host;
2. writes an audit line for every HTTP request: UTC time, method, path, status. For
   order requests it records the `dealReference`; for `GET /positions` the listed deal
   IDs; for `GET /confirms` the confirmation summary. It never records headers,
   credentials, passwords or session tokens;
3. optionally injects **process-local** faults, with no system network or DNS change:
   - an outage: every request raises `ConnectionError` before it is sent;
   - transient read failures on chosen GETs;
   - a synthetic HTTP 401 on `/ping`;
   - synthetic HTTP 404s on `/confirms/{ref}` (the broker's "not yet published" answer).

   Order-changing requests are never faulted by the read faults.

Independently of the strategy process, a read-only observer (its own DEMO session,
mutations refused) snapshotted positions, working orders, account mode and account
activity before and after each run. A separate fixture/cleanup tool opened the one
deliberate unowned fixture and closed only deals recorded in the validation ledger,
after re-verifying them on the broker. Every such close is recorded under
[Cleanup](#demo-orders-and-reconciliation), separately from strategy orders.

Deal IDs on this account share their last 12 characters, so evidence masks them by
their distinguishing middle groups (`…77ce-a050…`). Deal references are shown as
`o_…7705`. Raw identifiers stayed in the private scratch ledger and are not part of
this report.

Commands (each strategy command was run as `run_audited.py --audit FILE [--faults FILE] -- <args>`,
which calls `trading_bot.tools.trade.main()` with exactly these arguments):

```bash
uv run --locked scripts/check_offline.py            # baseline and final
uv run --locked tb-check-offline
uv run --locked tb-check-environment
uv run --locked tb-demo-readonly                    # account preflight
tb-trade --strategy KEY --read-only --cycles 2 [strategy options]   # per strategy, below
tb-trade --strategy KEY [strategy options] --cycles N               # per run, below
git diff --check
```

### Accelerated configuration

Following the supplementary instruction, the order-capable runs used shorter
timeframes than some defaults, through existing CLI options only. No default,
signal rule or parameter changed. The accelerated configurations run the same
signal code on different candles; they validate execution, not the default
timeframe's signal behavior.

| Strategy | Strategy default | Configuration used for order-capable DEMO runs | Schedule |
| --- | --- | --- | --- |
| hma | `MINUTE_30`, HMA16, BUY | `--time-frame MINUTE_5` (one earlier run used `MINUTE`, per the original plan) | :00, :05, … (+2 s) |
| ema-hma | `MINUTE_5` | `--time_frame MINUTE_5` (**= default**) | :00, :05, … |
| multiple-hma | `MINUTE_30` / `HOUR_4` | `--short_term MINUTE_5 --long_term MINUTE_15` | :00, :05, … |
| sma | `MINUTE` (fixed) | default | every minute |
| moving-average | `MINUTE` (fixed) | default | every minute |

Read-only preflights ran both the default and the accelerated configurations.

## Results by strategy

| Strategy | Configuration (order runs) | Read-only preflight | Entry + confirmation | Strategy-driven close | Reversal stop | Unowned / restart | Network, session, shutdown | Overall |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| hma | `MINUTE` (13 cycles), then `MINUTE_5` (4 boundaries + 1 skipped) | PASS: `MINUTE`, `MINUTE_5`, default `MINUTE_30` | PASS (DEMO, 2 entries) | PASS (DEMO, natural, 07:10) | n/a | PASS (DEMO: restart, no adoption, BUY blocked 3×) | PASS (DEMO + injected: outage, 401, read retry; SIGINT ×2) | **PASS** |
| ema-hma | `MINUTE_5` = default (15 cycles) | PASS | PASS (DEMO) | PASS (DEMO, natural, 08:25) | n/a | not run per strategy (shared engine; see hma, sma) | SIGTERM PASS (DEMO); outage not repeated | **PASS** (accelerated = default) |
| multiple-hma | `MINUTE_5` / `MINUTE_15` (5 cycles) | PASS: accelerated and `MINUTE_30`/`HOUR_4` | PASS (DEMO) | PASS (DEMO, natural, 08:50) | n/a | not run per strategy | SIGINT PASS (DEMO) | **PASS** (accelerated configuration) |
| sma | default `MINUTE` | PASS | PASS (DEMO, incl. confirmation held pending across a boundary) | n/a by design (#10) | PASS (DEMO, natural, 09:07) | PASS (DEMO: external fixture blocked BUY and SELL 5×) | broker-side close PASS (DEMO); stale rejection PASS (DEMO) | **PASS** |
| moving-average | default `MINUTE` | PASS | PASS (DEMO, after a 12-boundary startup wait) | n/a by design (#10) | PASS (DEMO, natural, 09:29) | not run per strategy | — | **PASS** |

"n/a by design": sma and moving-average never target flat. Their only position change is a reversal, which the engine refuses until #10.

## Read-only preflight (A)

`tb-demo-readonly`: every check PASS (authentication, server time, ping, session,
accounts, EURUSD market, MINUTE/MINUTE_5/MINUTE_30/HOUR_4 prices, `.env`
unchanged).

| Run (DEMO) | Command options | Cycles | Probes per cycle (HTTP 200) | Requests other than login/session/account/ping/prices | Exit |
| --- | --- | --- | --- | --- | --- |
| hma | `--time-frame MINUTE --read-only --cycles 2` | 2 | MINUTE ×48 | none | 0 |
| hma | `--time-frame MINUTE_5 --read-only --cycles 2` | 2 | MINUTE_5 ×48 | none | 0 |
| hma (default) | `--read-only --cycles 1` | 1 | MINUTE_30 ×48 | none | 0 (startup login HTTP 429, see below) |
| ema-hma | `--time_frame MINUTE_5 --read-only --cycles 2` | 2 | MINUTE_5 ×200, ×48 | none | 0 |
| multiple-hma (plan) | `--short_term MINUTE_30 --long_term HOUR_4 --days 7 --read-only --cycles 2` | 2 | HOUR_4 ×210, MINUTE_30 ×60 | none | 0 |
| multiple-hma | `--short_term MINUTE_5 --long_term MINUTE_15 --read-only --cycles 2` | 2 | MINUTE_15 ×210, MINUTE_5 ×60 | none | 0 |
| sma | `--read-only --cycles 2` | 2 | MINUTE ×21 | none | 0 |
| moving-average | `--read-only --cycles 2` | 2 | MINUTE ×20 | none | 0 |

The audits show no `/positions`, `/confirms` or `/workingorders` request and no
order request in any read-only run. Each cycle ran at the UTC boundary + about
2 s (for example `06:19:05`, `06:20:05`). `--cycles` ended every run at exactly N
cycles, with `Scheduled cycles complete ... strategy_owned_positions=0`.

**Unplanned real broker event (DEMO, not injected).** The default hma preflight
started in the same second as another run. Capital.com answered its login with
**HTTP 429**. The startup outage handling logged `Trading paused reason=http_429
phase=startup` and probed again after 60 s. It authenticated, logged
`Connectivity recovered outage_seconds=66` and waited for the 10:00 boundary.
During that 25-minute wait the session keepalive pinged every 5 minutes (5 pings).
No position was read and no order was possible (read-only client).

## Strategy runs (B, C, F)

Times are UTC on 2026-12-01. "Replay" means the decisions were recomputed offline
from the exact price payloads the run received, with the repository's own signal
functions. The replays reproduced every logged decision.

### hma

**Run `hma_s2`**: `--time-frame MINUTE --cycles 30` (original plan), 06:20:29–06:33:21.

- 06:21:06: BUY submitted, HTTP 200, `o_…9514`. 06:21:06.7: confirmation `ACCEPTED`/`OPEN`,
  BUY 100, `affectedDeals=[…77ce-7dca… OPENED]`. 06:21:07: the position list
  shows `…77ce-7dca…` on EURUSD. `Order confirmed`, then `Position ownership recorded`.
- 06:22–06:33: 12 boundaries, signal BUY each time (replay from broker history
  agrees); no order.
- The run was stopped by SIGINT at 06:33:21, mid-minute and after the supplementary
  instruction: exit 130, `Shutdown complete ... strategy_owned_positions=1
  pending_orders=0`; the position stayed open. **No natural exit occurred in this run.**
- Requests: 1 order (POST), 1 confirmation, 14 position reads, 1 login.

**Run `hma_restart`**: `--time-frame MINUTE_5 --cycles 3`, 06:34:13–06:45:06, with the
`hma_s2` position still open (a restart without closing), plus two injected faults.

- 06:35:01: injected HTTP 401 on `/ping`. Exactly one `POST /session` followed
  (06:35:02), the account identity was re-verified and the cycle continued.
- 06:35:05: injected transport failure on `GET /prices`:
  `API read retry scheduled ... retry=1`, then success.
- 06:35:08: `Positions not owned by this process positions=1`, then
  `Entry blocked reason=unowned_position_on_instrument side=BUY`, at 06:35, 06:40 and
  06:45. **Never adopted, never closed. 0 order requests.** Exit 0.
- Cleanup (not a strategy exit): `…77ce-7dca…` closed by the ledgered cleanup tool at
  06:45:22, `ACCEPTED`, `FULLY_CLOSED`.

**Run `hma_m5`**: `--time-frame MINUTE_5 --cycles 24`, 06:45:53–07:10:25.

- 06:50:06: BUY `o_…7705`, confirmed `ACCEPTED`/`OPEN`, `…77ce-a050…`, listed, ownership recorded.
- 06:53:50–06:57:20: injected outage (below). 06:55 boundary missed; not replayed.
- 07:00, 07:05: the same owned deal is listed; no "not owned" warning; HOLD.
- 07:10:09: natural exit (replay: HMA slope SELL, target FLAT). `DELETE
  /positions/…77ce-a050…` (the owned deal), `p_…311e`. Confirmation `ACCEPTED`/`CLOSED`,
  SELL 100, `affectedDeals=[…77ce-a050… FULLY_CLOSED]`; it is no longer listed. `Order
  confirmed operation=close`.
- Stopped by SIGINT at 07:10:25 after its 2 orders (flat), so a later re-entry
  could not exceed the per-run limit: exit 130, `strategy_owned_positions=0`.

### ema-hma

**Run `ema_hma_m5`**: `--time_frame MINUTE_5 --cycles 24` (the default timeframe), 07:11:08–08:25:15.

- 07:15 and 07:20: trend BUY, trigger SELL (disagreement), target FLAT, no position, no order.
- 07:25:07: agreement BUY/BUY. BUY `o_…b348`, confirmed `…77ce-cb66…` `OPENED`, listed,
  ownership recorded.
- 07:30–08:20: 11 boundaries of agreement, HOLD.
- 08:25:07: natural disagreement (trigger SELL). Owned deal closed, `ACCEPTED`/`CLOSED`,
  `FULLY_CLOSED`, no longer listed.
- 08:25:15: **SIGTERM** after the 2 orders: exit **143**, `Shutdown complete ...
  strategy_owned_positions=0 pending_orders=0`.

Candle selection is unchanged (#11 not implemented). The replay of the recorded
payloads shows the newest 5-minute candle in the window was the just-completed
one in 13 of 15 cycles. In the other 2 (07:15, 08:25) it was the candle that had
just started at the boundary. See [Findings](#findings).

### multiple-hma

**Run `multiple_hma_m5`**: `--short_term MINUTE_5 --long_term MINUTE_15 --cycles 24`
(accelerated; default `MINUTE_30`/`HOUR_4`), 08:26:15–08:50:15.

- 08:30:07: vote BUY, trigger BUY. BUY `o_…7510`, confirmed `…77fc-107b…` `OPENED`, listed,
  ownership recorded.
- 08:35–08:45: HOLD. The long-term window included the 15-minute candle in progress
  (newest 08:30 at 08:35 and 08:40, 08:45 at 08:45), the documented behavior (#11).
- 08:50:07: natural disagreement (trigger SELL). Owned deal closed, `FULLY_CLOSED`.
  Stopped by SIGINT after 2 orders: exit 130, flat.

### sma

**Run `sma_fixture`**: `--cycles 5`, 08:50:49–08:55:05, with an external fixture.

- Before the run, the fixture tool opened one EURUSD BUY 100 (`…77fc-2b44…`, 1.09152),
  the stand-in for a manual position.
- 08:51: `Positions not owned ... positions=1`, `Entry blocked ... side=BUY`.
  08:52–08:55: `Entry blocked ... side=SELL` ×4. On this netting account a SELL
  would have reduced or closed the fixture. **0 order requests; fixture unchanged.**
- Cleanup: fixture closed at 08:55:26, `ACCEPTED`.

**Run `sma_main`**: `--cycles 120`, 08:55:51–09:07:05, with `confirm_404=8` injected.

- 08:56:05: SELL `o_…485c`, HTTP 200. The real confirmation was answered with a synthetic
  404 eight times, from 08:56:06 to 08:57:04 (polled every 10 s).
- 08:57:04: `Scheduled cycle skipped reason=order_confirmation_pending pending_orders=1
  age_seconds=58`: **no signal, no position-based decision, no second order** at that
  boundary.
- 08:57:14: real confirmation `ACCEPTED`/`OPEN`, `…77fc-3472…`, listed, ownership recorded.
- 08:58–09:06: SELL, HOLD.
- 09:07:05: natural reversal (fast 1.09158 > slow 1.09156, BUY):
  `Trading stopped reason=reversal_requires_confirmed_close ... the owned position stays
  open (strategy_owned_positions=1 pending_orders=0)`, exit **1**. **No opposite order.**
  The broker still listed the SELL.
- Cleanup (the plan's manual reconciliation): closed at 09:07:32, `ACCEPTED`.

**Run `sma_extclose`**: `--cycles 10`, 09:34:42–09:36:13 (broker-side closure).

- 09:35:06: SELL, confirmed `…77fc-788c…`, ownership recorded.
- 09:35:25: the cleanup tool closed exactly that deal (a simulated manual or
  broker-side close).
- 09:36:06: `Owned position no longer listed reason=closed_outside_strategy ...
  ownership released, strategy is flat`. A new confirmed entry followed (SELL
  `…77fc-7a43…`), as documented for DEMO.
- Stopped by SIGINT after 2 orders: exit 130, `strategy_owned_positions=1`.
  Cleanup closed `…77fc-7a43…` at 09:36:32, `ACCEPTED`.

**Run `sma_stale`**: `--cycles 2 --max-signal-delay 1`, 09:29:41–09:31:02.

- Both boundaries: `Scheduled cycle skipped reason=stale_boundary stage=cycle_start
  age_seconds=2.0 max_delay_seconds=1.0`. No price, position or order request
  followed. Exit 0.

### moving-average

**Run `ma_main`**: `--cycles 120`, 09:07:48–09:29:05.

- 09:08–09:19: 12 boundaries of startup wait. Price reads only: **no position read and
  no order** (replay: `StartupCross` not armed until the crossing at 09:19).
- 09:20:06: first decision (the boundary after the crossing): BUY `o_…cf78`, confirmed
  `…77fc-6361…`, listed, ownership recorded.
- 09:21–09:28: BUY, HOLD.
- 09:29:05: natural reversal to SELL: `reversal_requires_confirmed_close`, exit 1,
  **no opposite order**, the owned BUY still listed.
- Cleanup: closed at 09:29:25, `ACCEPTED`.

## Ownership (C)

| Check | Result | Evidence |
| --- | --- | --- |
| Owned only after broker confirmation names the deal and the list shows it | PASS | DEMO, all 11 entries: the confirmation's `affectedDeals[0].dealId` was the deal in the next position list each time |
| Unowned position on the instrument blocks entries | PASS | DEMO: earlier-run leftover (hma, 3 boundaries) and external fixture (sma, BUY and SELL, 5 boundaries) |
| Unowned positions never closed or adopted | PASS | DEMO: both stayed listed and untouched until cleanup |
| Unrelated instrument does not block | PASS | DEMO: the US500 position was listed throughout; all 11 EURUSD entries proceeded (`symbol_positions=1` vs `positions=2` at reconciliation) |
| Restart does not adopt | PASS | DEMO: `hma_restart` |
| Broker-side close releases ownership (DEMO) | PASS | DEMO: `sma_extclose` |
| Only `closePosition(dealId)` of the owned deal | PASS | DEMO: all 3 strategy closes were `DELETE /positions/{owned deal}` |
| LIVE ownership, LIVE broker-side close stop | NOT TESTED on DEMO (LIVE) | Offline: `LiveOwnershipTests` |

## Network failure and recovery (D)

| Scenario | Result | Evidence |
| --- | --- | --- |
| Temporary read failure | PASS | DEMO + injected (`hma_restart`): one failed `GET /prices`, `retry=1`, then success |
| Outage, pause and resume (DEMO) | PASS | DEMO + injected (`hma_m5`, owned position open). Outage 06:53:50–06:57:20. At the 06:55 boundary, ping retries 1–3 (2.2 s, 3.4 s, 6.9 s) were exhausted, then `Trading paused reason=connection_failed` at 06:55:14. Probes followed at 06:56:17 and 06:57:20 (60 s interval). After connectivity returned: `Session reauthenticated ... account identity and environment match`, `Broker state reconciled positions=2 symbol_positions=1 working_orders=0`, `Connectivity recovered outage_seconds=185`, and `Scheduled trading resumed` at 06:58:19 |
| Session re-authentication | PASS | DEMO + injected 401 (`hma_restart`), and the fresh-client login during recovery (`hma_m5`) |
| Startup authentication failure (rate limit) | PASS | DEMO, real HTTP 429 on login (`hma` default preflight): paused, recovered after 66 s, then continued |
| Session keepalive while waiting | PASS | DEMO: `/ping` every 5 min during a 25-minute wait |
| Reconciliation after recovery | PASS | DEMO: the owned deal was recognized at 07:00 and 07:05; no adoption warning, no new entry |
| Missed boundary not replayed | PASS | DEMO: 06:55 was never evaluated; the next decision was at 07:00 |
| Stale-signal rejection | PASS | DEMO: `sma_stale`. Offline: `SchedulingTests` (including deadline rechecks before the order and after recovery) |
| No duplicate while confirmation pending | PASS | DEMO + injected (`sma_main`). Offline: `test_delayed_confirmation_and_listing_never_duplicate_the_entry` |
| Uncertain order outcome (transport failure or interrupt during an order) | NOT TESTED on DEMO (unsafe) | Offline: `test_uncertain_order_outcomes_stop_without_recovery_or_resubmission`, `test_forced_interrupt_during_an_order_is_reported_as_uncertain`, `test_unconfirmed_entry_survives_recovery_and_is_never_resent` |
| Rejected, mismatched or missing confirmation; 300 s deadline | NOT TESTED on DEMO | Offline: `OrderLifecycleTests` |
| LIVE never resumes | NOT TESTED on DEMO (LIVE) | Offline: `test_non_transient_failures_and_live_never_resume` |

No system network, DNS or firewall setting was changed. Faults existed only inside
the strategy process.

## Graceful shutdown (E)

| Scenario | Result | Evidence |
| --- | --- | --- |
| SIGINT while waiting, owned position open | PASS | DEMO `hma_s2`: exit 130, `strategy_owned_positions=1 pending_orders=0`, warning that DEMO ownership is not kept across a restart; position left open; no order |
| SIGINT while waiting, flat | PASS | DEMO `hma_m5`, `multiple_hma_m5`: exit 130, `strategy_owned_positions=0` |
| SIGTERM while waiting | PASS | DEMO `ema_hma_m5`: exit 143 |
| Shutdown never closes positions | PASS | DEMO: no order request after any signal; the broker lists were unchanged |
| Pending and uncertain orders reported at exit | PASS (offline) / no case on DEMO | No DEMO run stopped with a pending or uncertain order. Offline: `ShutdownTests` (deferred signal during an order, forced interrupt reported as uncertain) |
| No duplicate after shutdown and restart | PASS | DEMO `hma_restart`: 0 orders while the earlier position was open |

## DEMO orders and reconciliation

Strategy-generated order submissions (11; at most 2 per run, at most one
test-owned position at any time):

| # | Run | UTC | Request | Reference | Confirmation | Deal | Final state |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | hma_s2 | 06:21:06 | open BUY 100 | `o_…9514` | ACCEPTED / OPENED | `…77ce-7dca…` | closed by cleanup C1 |
| 2 | hma_m5 | 06:50:06 | open BUY 100 | `o_…7705` | ACCEPTED / OPENED | `…77ce-a050…` | closed by #3 |
| 3 | hma_m5 | 07:10:09 | close | `p_…311e` | ACCEPTED / FULLY_CLOSED | `…77ce-a050…` | closed |
| 4 | ema_hma_m5 | 07:25:07 | open BUY 100 | `o_…b348` | ACCEPTED / OPENED | `…77ce-cb66…` | closed by #5 |
| 5 | ema_hma_m5 | 08:25:07 | close | `p_…311e` | ACCEPTED / FULLY_CLOSED | `…77ce-cb66…` | closed |
| 6 | multiple_hma_m5 | 08:30:07 | open BUY 100 | `o_…7510` | ACCEPTED / OPENED | `…77fc-107b…` | closed by #7 |
| 7 | multiple_hma_m5 | 08:50:07 | close | `p_…311e` | ACCEPTED / FULLY_CLOSED | `…77fc-107b…` | closed |
| 8 | sma_main | 08:56:05 | open SELL 100 | `o_…485c` | ACCEPTED / OPENED | `…77fc-3472…` | closed by cleanup C3 |
| 9 | ma_main | 09:20:06 | open BUY 100 | `o_…cf78` | ACCEPTED / OPENED | `…77fc-6361…` | closed by cleanup C4 |
| 10 | sma_extclose | 09:35:06 | open SELL 100 | `o_…b03d` | ACCEPTED / OPENED | `…77fc-788c…` | closed by C5 (simulated external close) |
| 11 | sma_extclose | 09:36:06 | open SELL 100 | `o_…e1ac` | ACCEPTED / OPENED | `…77fc-7a43…` | closed by cleanup C6 |

Close references share their visible tail, like deal IDs on this account; the
full references differ.

Validation fixture and cleanup (not strategy orders; each closed deal was in the
ledger and re-verified as listed on EURUSD with size 100 first):

| # | UTC | Action | Deal | Confirmation |
| --- | --- | --- | --- | --- |
| F1 | 08:50:35 | fixture open BUY 100 (unowned-position test) | `…77fc-2b44…` | ACCEPTED |
| C1 | 06:45:22 | close `hma_s2` leftover after the SIGINT and restart tests | `…77ce-7dca…` | ACCEPTED, FULLY_CLOSED |
| C2 | 08:55:26 | close fixture F1 | `…77fc-2b44…` | ACCEPTED |
| C3 | 09:07:32 | close `sma_main` position after its reversal stop (plan: manual reconciliation) | `…77fc-3472…` | ACCEPTED |
| C4 | 09:29:25 | close `ma_main` position after its reversal stop | `…77fc-6361…` | ACCEPTED |
| C5 | 09:35:25 | simulated manual or broker-side close during `sma_extclose` | `…77fc-788c…` | ACCEPTED |
| C6 | 09:36:32 | close `sma_extclose` second position after SIGINT | `…77fc-7a43…` | ACCEPTED |

None of these cleanup closes is counted as a strategy-driven exit.

**Final reconciliation (09:36:39 UTC, read-only observer, DEMO):** account
activity has **18 EURUSD position events for 9 deals, each opened once and closed
once**: the 11 strategy orders, 1 fixture open and 6 cleanup closes above.
There is no other EURUSD activity in the window. **Open EURUSD positions: none.
Working orders: none.** The pre-existing US500 BUY 0.01 (`…74b7-d126…`) is unchanged.
No duplicate order, no order beyond a step's limit, no close of a position the run
did not open, and no uncertain outcome occurred.

## Offline tests

| Run | Result |
| --- | --- |
| Baseline, `uv run --locked scripts/check_offline.py` at `9a5bd56` (before any change) | 806 tests, OK |
| Mid-validation `uv run --locked tb-check-offline`, `tb-check-environment` | 806 OK; all environment checks passed |
| Final `uv run --locked scripts/check_offline.py` | 806 tests, OK |
| Final, `TZ=UTC` | 806 tests, OK |
| Final `uv run --locked tb-check-offline` | 806 tests, OK |
| Final `uv run --locked tb-check-environment` | passed ("no accounts contacted or trades performed") |
| `git diff --check` | clean |

No test was added, changed, skipped or removed: no implementation defect was
found, and the only changes are documentation. Offline tests cannot reach
Capital.com: `check_offline` blocks sockets and credentials, and the suite passed
while the DEMO runs were in progress.

## Backtesting regression

`tb-backtest` was run from `origin/master` (`cc65b1d`, a separate worktree) and
from this branch with all sockets blocked and a shared cache:

- moving-average and sma: `--start 2026-10-13 --end 2026-10-31`;
- hma, ema-hma and multiple-hma: `--start 2026-10-13 --end 2026-11-10`;
- donchian: defaults;
- grid: `--data-source snapshot --start 2024-01-02 --end 2024-04-01`.

The branch was run twice: at `9a5bd56`, and on the final tree after the
documentation edits.

| Strategy | trades.csv | trade_details.csv | equity.csv | grid_orders.csv | report.json | equity.html |
| --- | --- | --- | --- | --- | --- | --- |
| moving-average (2,426 trades) | identical | identical | identical | — | `online_differences` text only | same text only |
| sma (1,032) | identical | identical | identical | — | `online_differences` text only | same text only |
| hma (59) | identical | identical | identical | — | identical (final run); `data.cache_hit` only in the first run | identical |
| ema-hma (382) | identical | identical | identical | — | identical | identical |
| multiple-hma (56) | identical | identical | identical | — | identical | identical |
| donchian (845) | identical | identical | identical | — | identical | identical |
| grid | identical | identical | identical | identical | identical | identical |

The text differences are the intended PR #14 warning updates (the reversal stop
and boundary scheduling). `cache_hit` differed only because the first branch run
populated the cache. Signals, defaults, trade records and equity curves are
unchanged. Donchian and Grid are unaffected.

## Findings

1. **No defect in the shared execution engine or the strategy migrations was found.**
   No fix was needed, and no implementation code changed.
2. **Documentation corrected (no behavior change).** ema-hma and multiple-hma were
   documented as receiving a window "ending with the forming candle". On the real
   DEMO API, a fetch about 4 s after a 5-minute boundary usually ended with the
   *just-completed* candle (13 of 15 cycles); only twice had the broker already
   published the new candle. The 15-minute vote did include the candle in progress.
   Identical boundaries can therefore see different inputs, depending on broker
   publication timing. This strengthens the case for #11 (`completed_closes`
   removes the dependence). Updated: `docs/shared-execution.md`,
   `docs/trading-safety.md`, `docs/demo-validation-plan.md` and the two module
   docstrings.
3. **Pre-existing tool side effect, outside #9: recommend a follow-up issue.**
   `tb-demo-readonly` rewrites the tracked fixture `tests/fixtures/eurusd_demo_prices.json`
   (`tools/demo_readonly.py:271`). The rewrite was reverted with
   `git checkout` and is not part of this change. A diagnostic should not modify a
   tracked test input.
4. **Observation.** Session renewal during order-capable cycles (`prepare_trading_cycle`)
   is not logged; only the read-only probe line says `renewed`. Renewal was
   verified from the request audit. This is optional observability, not a safety
   issue.
5. **Observation (Capital.com semantics).** For every market order, account activity
   records two rows: a `WORKING_ORDER EXECUTED` row with its own deal ID, and the
   `POSITION` row, whose deal ID equals the confirmation's
   `affectedDeals[0].dealId` and the position list. The engine keys ownership on
   `affectedDeals[0].dealId`, which matched in all 11 cases.

## Remaining limitations and unverified scenarios

| Scenario | Status | Reason / substitute evidence |
| --- | --- | --- |
| Hedging account (plan sma step 4) | NOT TESTED | Only a netting DEMO account is available. Offline: `test_netting_and_hedging_accounts_see_only_explicit_closes`, `ReversalExecutionTests` |
| hma order execution at the default `MINUTE_30` | NOT TESTED | Accelerated `MINUTE`/`MINUTE_5` used; read-only default PASS. Same code path; only the candle timeframe and schedule differ |
| multiple-hma order execution at the default `MINUTE_30`/`HOUR_4` | NOT TESTED | Accelerated `MINUTE_5`/`MINUTE_15` used; read-only default PASS |
| Outage on ema-hma (plan step 4) and on the other strategies | NOT TESTED per strategy | The recovery path is in the shared engine, not in strategy modules; observed on hma. Offline: `test_shared_execution_safety.py` (the EMA-HMA outage scenario on the real client) |
| Unowned-position steps for ema-hma, multiple-hma, moving-average | NOT TESTED per strategy | The blocking is in the engine; observed with hma and sma |
| A real network disconnect (Wi-Fi/WSL) | NOT TESTED | Not allowed (no system network changes); replaced by in-process injection |
| Uncertain order outcomes, rejected or mismatched confirmation, confirmation timeout, forced interrupt during an order | NOT TESTED on DEMO | Unsafe or unreliable to reproduce; offline only |
| Pending or uncertain orders reported at shutdown | NOT TESTED on DEMO | No DEMO stop happened with one; offline only |
| LIVE gate, LIVE ownership, LIVE recovery refusal | NOT TESTED | LIVE excluded by authorization; offline only |
| Strategy-driven close for sma / moving-average | n/a | Not possible until #10; the safe stop was verified |
| Platform screenshots (plan "evidence to keep") | NOT TESTED | No UI access. Replaced by an independent read-only API observer session and account activity |

The DEMO ownership record is in memory only, as documented: after a restart,
entries stay blocked until leftover positions are closed on Capital.com.

## LIVE

No LIVE endpoint was contacted, no LIVE session was created and no LIVE order was
submitted, modified or closed. `--REAL`/`--real` was never used. The LIVE gate,
risk limits, `.env`, fee evidence, journals and `test.py` were not modified. DEMO
results do not establish LIVE readiness.

## Issue #9 assessment

The implementation requirements of #9 were met by PR #14, and this validation
found no defect in them. The validation plan was executed, and every DEMO
scenario that was run passed. Some plan steps were not reproduced on DEMO: a
hedging account, the default timeframes of hma and multiple-hma for order
execution, and the per-strategy repetition of the outage and unowned-position
steps. Some failure scenarios are covered only offline by design. These are
listed above.
