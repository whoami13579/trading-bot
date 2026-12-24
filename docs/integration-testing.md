# Integration testing and diagnostics

## Command safety categories

| Category | Commands | Account access / orders |
| --- | --- | --- |
| Offline | `uv run tb-check-offline`, `uv run tb-check-environment`, `uv run tb-trade --list-strategies`, `uv run tb-backtest --list-strategies`, any supported `--help` | No account access; guards in checkers |
| Saved report | `uv run tb-demo-roundtrip --report-only` | Reads private saved results; no network |
| DEMO read-only | `uv run tb-demo-roundtrip --read-only`, `uv run tb-demo-readonly`, `uv run tb-trade --strategy hma --read-only` | Authenticated DEMO reads, no orders |
| LIVE read-only | `uv run tb-live-preflight --REAL` | Authenticated LIVE preflight, no orders |
| Historical simulation | `uv run tb-backtest --strategy NAME` (all seven strategies) | Public Dukascopy/Yahoo history or a local snapshot only; no broker access or orders |
| Legacy history diagnostic | `uv run python -m trading_bot.tools.history_probe` | Authenticated read-only broker history, then legacy quote simulation |
| DEMO order execution | `uv run test.py` (one BUY 100 EURUSD, left open); `uv run tb-demo-roundtrip`; `uv run tb-trade` (HMA) or `uv run tb-trade --strategy NAME`, without `--REAL` or `--read-only` | Orders; separate authorization required during maintenance |
| LIVE order execution | `tb-trade --strategy NAME --REAL`; `tb-demo-roundtrip --REAL`; explicit legacy LIVE execution flags below | Real-money orders subject to existing gates; never run during refactoring |

Each `tb-*` command has an original equivalent that still works: the
`trading-bot-*` console command or the `scripts/*.py` wrapper. For example,
`scripts/check_offline.py`, `scripts/demo_roundtrip.py`, `scripts/live_preflight.py`,
`scripts/backtest.py`, and `trading-bot-hma` for `tb-trade --strategy hma`. See the
[CLI migration table](cli.md#backward-compatible-commands-and-migration).
The former root scripts were removed: `test_api_key.py` is now `tb-demo-roundtrip`,
`test_live_api.py` is `tb-live-preflight` and `test_strategy.py` is
`python -m trading_bot.tools.history_probe`, each the same code with the same
arguments ([removed root-level modules](cli.md#removed-root-level-modules)). The
procedures below use the supported spellings.

The ping command is a repeating service loop; `--help` alone is used in offline
validation. `test.py` and `tb-demo-roundtrip` are executable integration tools, not
unit tests. Never discover `test*.py` across the repository root.

Paths `scripts/demo_roundtrip.py`, `scripts/live_preflight.py`, and
`scripts/ping_service.py` retain the old argument and environment selection
behavior. `scripts/backtest.py` now runs the isolated historical provider CLI and
rejects broker environment/account options. The removed root `test_strategy.py`
diagnostic remains available as `uv run python -m trading_bot.tools.history_probe`.
See [historical backtesting](backtesting.md) for deterministic tests and real-data results.

## DEMO order test (`test.py`)

`test.py` checks, with one real DEMO trade, that your computer, network connection,
Capital.com DEMO account, API credentials and trading permissions work together:

```bash
uv run test.py
```

**It places a real market order on your Capital.com DEMO account** (demo funds, no
real money). It is not an offline unit test and not a read-only connectivity check;
for those, use `uv run tb-check-offline` and `uv run tb-demo-roundtrip --read-only`.

Its configuration is fixed (issue #20):

| Setting | Value |
| --- | --- |
| Environment | DEMO only |
| Instrument | EURUSD |
| Direction and size | BUY 100 |
| Order type | Market order |
| Orders per run | At most one; never resubmitted |
| Position closure | Never: a successful run leaves the position open |

It accepts no options except `--help`. `--REAL`, `--real`, `--symbol`, `--size`,
`--account`, the LIVE risk limits and every other argument are rejected (exit code
1) before `.env` is read. DEMO is enforced in the code, not chosen by default:
the client is always built for the DEMO endpoint, and every request passes through
`DemoTransport`, which refuses any host but `demo-api-capital.backend-capital.com`,
does not follow redirects, ignores proxy and `.netrc` environment settings, permits
one login and exactly one `POST /positions` with the fixed BUY payload, and blocks
every close, amendment and other trade-changing request. No argument, environment
variable or `.env` setting can select LIVE.

### What a run does

1. Reads `X-CAP-API-KEY`, `identifier` and `password` from the project's `.env`
   (mode 600), logs in to DEMO once, and verifies that the active account is an
   enabled DEMO CFD account. It never switches accounts or changes settings.
2. Reads the EURUSD market: it must be tradeable and accept size 100.
3. Reads open positions and working orders. Any EURUSD position or working order
   stops the test before an order is sent, so the BUY cannot close, reduce or join
   existing exposure. Every listed position or working order must name its
   instrument (`epic`) and its `dealId`; if any cannot be read that way, the test
   stops too (`FAILED: Existing EURUSD exposure could not be verified.`), because
   it could be EURUSD. These checks are read-only and cannot lock the account: a
   program or person changing it between the last check and the order is not
   detected before the order is sent.
4. Submits one BUY 100 EURUSD market order and checks its `dealReference`.
5. Polls the order confirmation at most 5 times, about 1.1 s apart. A reference or
   HTTP 200 alone is not proof of execution: the confirmation must be `ACCEPTED`
   for EURUSD, BUY, size 100, and report exactly one newly `OPENED` deal that was
   not among the positions read before the order.
6. Reads that position by its `dealId` and checks that it is open on the same DEMO
   account, for EURUSD, BUY and size 100.

### Results and exit codes

| Result | Exit code | Meaning |
| --- | --- | --- |
| `SUCCESS` | 0 | The purchase and the open position were verified |
| `FAILED` | 1 | A confirmed failure: no order was sent, it never reached Capital.com, or Capital.com rejected it |
| `UNKNOWN` | 2 | The order may have been executed, but this could not be confirmed |

```text
SUCCESS: Successfully bought 100 EURUSD.
Environment: DEMO
Account: ****4821
Position: OPEN (left open for you to inspect; close it in Capital.com when done)
```

On any failure, a diagnosis is printed automatically; no other command is needed.
It explains the evidence that was received: a broker error code, an HTTP status,
a network error category, the confirmation status, or a market or exposure check.
It never claims a cause that the evidence does not show. For example, HTTP 401
without the broker's `error.invalid.api.key` code is reported as an authentication
rejection whose exact cause could not be determined, not as an invalid API key.
Only fixed text and the documented, value-free broker error codes listed in
`src/trading_bot/api/errors.py` are printed. Any other error code, confirmation
reason or exception message is never shown, because a value that looks like a code
can be a key, token or account ID; the diagnosis then says that the exact cause
could not be determined.

```text
FAILED: Authentication rejected.
Reason: Invalid API key.
Suggestion: Check X-CAP-API-KEY in .env.
No order was submitted.
```

```text
FAILED: EURUSD market is closed.
Reason: Capital.com reports the market status as CLOSED.
Suggestion: Try again when the market opens.
No order was submitted.
```

`UNKNOWN` means Capital.com may have executed the order even though the test could
not confirm it: for example, the connection failed after the order was sent, the
confirmation was still pending after 5 checks, or the confirmation and position did
not match. An error answer to the order is `FAILED` only with a confirmation of
`REJECTED` or one of the documented codes `error.invalid.amount`,
`error.not-found.epic`, `error.null.epic` or `error.too-many.requests`; any other
answer (HTTP 408, a 4xx or 429 without one of these codes, a 5xx) is `UNKNOWN`. A
connection that failed before it was opened (DNS failure or connect timeout) is
`FAILED`: the order never reached Capital.com. The test never resubmits the order
and never closes anything.

```text
UNKNOWN: Order execution could not be confirmed.
Reason: The connection to Capital.com failed.
The order may have been executed.
Check your DEMO account before running this test again.
```

**After `UNKNOWN`, check your DEMO account before running the test again.** If a
EURUSD position from the test is open, the next run refuses to start until it is
closed.

The diagnosis is printed by `src/trading_bot/tools/order_diagnostics.py`. It only
interprets what the test already received and makes no request, so it cannot send,
change or close anything, or contact LIVE. If it fails, the result and exit code
still stand.

### Inspecting and closing the DEMO position

A successful run leaves a BUY 100 EURUSD position open in your DEMO account. To
inspect or close it, log in to Capital.com, switch to your DEMO account, and open
the positions list on the web platform or in the app. Close the EURUSD position
there when you are done; `test.py` does not close it, and refuses to run again while
it is open.

### Errors before `test.py` starts

The diagnosis covers failures after `test.py` starts. If Python, `uv` or a
dependency fails first, `test.py` cannot run, and the error comes from that tool.
Typical signs are `uv: command not found`, a Python version error, or a
`ModuleNotFoundError` traceback. Run `uv sync --locked` and then
`uv run tb-check-environment`, which checks Python 3.12 and the locked dependencies
without contacting Capital.com.

## DNS failures and safe connectivity checks

During the 2026-11-11 investigation, the DEMO hostname resolved and guarded DEMO
login, time and ping checks returned HTTP 200. The earlier `socket.gaierror`
occurred before authentication; its exact transient DNS cause could not be
reproduced. WSL's generated resolver was preserved, and `.env` was not modified.
Machine-specific diagnostic reports remain private and are excluded from Git.

For an unauthenticated, read-only connectivity check:

```bash
getent hosts demo-api-capital.backend-capital.com
curl --noproxy '*' --connect-timeout 5 --max-time 20 --fail --silent --show-error \
  https://demo-api-capital.backend-capital.com/api/v1/time
```

`tb-demo-roundtrip` remains order-capable by default. To authenticate and preflight
without any orders, use **only** its DEMO read-only mode:

```bash
uv run tb-demo-roundtrip --read-only
```

`test.py` places a real DEMO order after successful authentication; do not use it
as a read-only connectivity check. Network failures stop the API client with sanitized DNS, timeout,
proxy, TLS or connection diagnostics, distinct from HTTP 401. Requests use a
5-second connection timeout and 20-second read inactivity timeout; libc DNS
resolution is governed by the system resolver, not an absolute 5-second deadline.
Network exceptions and position-changing requests are never automatically retried. A stopped
client clears session state and blocks all subsequent requests, including orders
and reauthentication. Restore connectivity and start a fresh client explicitly;
reconcile any uncertain order outcome first. Existing ping session refresh and
bounded GET confirmation polling are retained.

`TradingUnavailable` inherits `SystemExit` so existing strategy loops cannot
swallow it with `except Exception` and continue with stale data. CLI/report
boundaries catch it explicitly and return failure. Missing market data is never
converted into a trading signal or an empty price series after an HTTP failure.

## Demo connection checks and automated tests

During previous read-only DEMO testing, login initially returned HTTP 401 before a DEMO account existed. After
that account was created, one independent session POST succeeded with HTTP 200
and both token headers using the unchanged credentials. Subsequent read-only
integration checks passed for ping, the active demo CFD account, EURUSD market
rules, 210 MINUTE_30 candles, and positions. No orders were sent.

Run the automated suite with all HTTP and socket connections blocked:

```bash
cd /home/chu/code/trading-bot
.venv/bin/python scripts/test_offline.py
```

This runner discovers only `tests/`, blocks dotenv credential loading, and never
executes strategy entry points. Tests cover API response mocks, session refresh,
request safety, synthetic signals, and archived public ECB daily EUR/USD prices.
ECB daily reference rates are separate from Capital.com intraday quotes. The
Capital.com snapshot test is explicitly skipped until a demo snapshot is obtained.

After separately authorizing the next read-only validation stage, the following
makes **online, read-only demo requests**, including a login; it still cannot
place, change, or close orders:

```bash
.venv/bin/python scripts/demo_readonly.py
.venv/bin/python scripts/test_offline.py
```

The connection checker reads only this project's `.env`, ignoring ambient shell
credentials and parent dotenv files. Its final-request guard permits HTTPS only
to `demo-api-capital.backend-capital.com`, with an exact method/path allowlist:
session creation and the requested read-only endpoints. Redirects and environment
proxies are disabled; TLS verification, a 5-second connection timeout and a
20-second read timeout are enforced.
Requests are spaced at least 1.1 seconds apart, with a 20-request cap.
It never calls `write_keys()` and verifies `.env` contents remain unchanged.

Only sanitized pass/fail flags and HTTP statuses are saved in
`DEMO_API_RESULTS.json`; credential values, session tokens, account details,
response bodies, and exception messages are excluded. If all history requests
succeed, price-only snapshots are saved under `tests/fixtures/` for offline
replay. Running this checker with rejected credentials exits with status 1.

Session fixes keep fresh tokens in memory, explicitly mark plaintext API-password
authentication, validate both response token headers, and standardize ping returns.
Two-hour history sampling now returns its computed samples. Indicator guards reject
invalid periods and inadequate history; valid-data formulas and signal rules are
unchanged. `test.py` was then an order-capable SELL script and was not executed; it
is now the [DEMO order test](#demo-order-test-testpy) (issue #20).

Offline tests verify the session request contract. Checker preflight flags
parsing hazards without exposing values, and response diagnostics distinguish
known codes from unknown/missing codes and non-JSON responses. Automatic `.netrc`
authentication is disabled before request preparation. Offline tests cover those
guards.
Additional online requests require their own authorization.

For independent request construction without any network request, run:

```bash
.venv/bin/python scripts/diagnose_demo_auth.py
```

This compares PreparedRequest JSON bytes with a stdlib construction and prints
only flags. Its optional `encryption-key` and `session` probe modes use direct
`http.client` transport and refuse network access without the explicit
`--approve-demo-request` flag. The latest explicitly authorized session probe
succeeded after DEMO account creation.

## BUY and SELL integration test

`tb-demo-roundtrip` is an order-executing integration test. It defaults to **EURUSD,
size 100, DEMO**. It authenticates and verifies the active account and instrument,
opens one BUY, confirms acceptance and the exact resulting position, closes that
position, and verifies closure. Only after that cycle succeeds does it perform
one SELL (short) and close that exact position. A successful HTTP order response
alone is insufficient; the [broker's confirmation API](https://open-api.capital.com/)
identifies affected positions separately from the order ID.

```bash
# DEMO: submits one BUY/close and one SELL/close
uv run tb-demo-roundtrip

# LIVE: real money; one terminal confirmation after risk preflight
uv run tb-demo-roundtrip --REAL

# Read-only credential/account/market checks; no orders
uv run tb-demo-roundtrip --read-only
```

`--real` remains an alias, and the legacy `--environment live` explicit selector
is supported. Both environments use the same unchanged permission-600 `.env`.
There is no endpoint fallback, automatic account switching, token sharing, or
mutation retry. Imports, `--help`, and the offline test runner do not start this
test. **The default invocation now places DEMO trades**; use `--read-only` for
credential validation. The old `--execute-demo-trade` flag is accepted as a
compatibility alias for the same two-roundtrip DEMO test.

`--symbol` and `--size` remain optional overrides. Size is validated against the
broker's minimum, maximum and increment; it is never rounded or replaced with
the broker minimum. Forex overrides use the supported contract mapping. LIVE
risk calculations support USD-quoted currency pairs with unit contracts and USD
accounts; unsupported mappings fail before any order. A non-default LIVE size
also requires matching `position_size` scope in verified fee evidence. Overrides
remain subject to the risk caps and stop-distance restrictions.

For LIVE, preflight verifies the account, instrument, available margin, exposure,
market direction restrictions, funding, applicable fees, stop distance and risk
limits for both directions. Risk defaults are the shared USD 5 margin, USD 120
exposure, USD 1 cumulative estimated charges and USD 2 drawdown limits, with a
0.001 price-unit broker stop. Optional `--max-margin`, `--max-exposure`,
`--max-charges`, `--max-loss`, and `--stop-distance` overrides remain available.
The integration test's opening-order cap is fixed at **two: one BUY and one SELL**.
The integration test supports both **hedging** and **normal (non-hedging)**
accounts. `hedgingMode` must be a known boolean and remain unchanged during the
test; no account preference is updated. BUY and SELL are sequential roundtrips,
with verified BUY closure before any SELL opening, so simultaneous opposite
positions are unnecessary. Existing EURUSD positions or working orders block
entry in either mode. The existing conservative account-wide rule also blocks
other open positions or working orders. Multiple LIVE
accounts require explicit selection of the already-active account with `--account`.

Positions and working orders are rechecked after risk preflight immediately before
each opening. In normal mode, positions are read again after the working-order
check to catch an intervening fill. The account mode is rechecked before entry
and position management. A confirmation must prove exactly one newly opened
position; a netted/amended/closed affected deal is not adopted as test ownership.
The close uses `DELETE /positions/{dealId}` for that proven position, verifies its
identity and size again, and confirms its absence before proceeding. It never
uses a new opposite-direction order to close the BUY.

[Capital.com's hedging help](https://help.capital.com/hc/en-us/articles/26358080503698-How-to-enable-hedging-mode)
describes simultaneous BUY and SELL positions as the hedging feature. The
[API reference](https://open-api.capital.com/) documents reading trading mode with
`GET /accounts/preferences`, confirmation with `GET /confirms/{dealReference}`,
and closing an exact position by ID. Capital Com Bel's published
[execution policy, section 4](https://trade.capital.com/docs/order_execution_policy_v2_0_nbrb_capital_com.pdf)
describes normal-mode opposite orders as reducing, closing or reversing existing
exposure; its same-direction positions can also coexist. These distinctions are
why existing target exposure is blocked instead of requiring hedging. The policy
is entity-specific; the integration test continues to verify actual API responses
and refuses ambiguous outcomes.

Keep other EURUSD trading activity stopped while this controlled test runs.
Account locks coordinate local integration runs, but API inventory reads and
order submission are not atomic against another app or person trading the account.
Unknown mode, detected concurrent exposure, a changed position, or an uncertain
order stops further mutations and requires reconciliation. The separate automated
LIVE strategy-loop gate retains its existing hedging requirement; this change
applies to the integration test.

LIVE missing fee data or unverified evidence still blocks execution. An existing
verified `.live-integration/fees.json` is reused, or select evidence with
`--fee-profile`; no fees are invented. Fees must cover the requested instrument,
account, size and planned holding costs. After preflight, type `LIVE` once in an
interactive terminal within 60 seconds to confirm both roundtrips. There is no
second confirmation before SELL. Checks are refreshed before each entry, so a
new risk failure can stop the test after BUY has safely closed.

The report displays execution, broker transaction P/L, fee cashflows and exposure
independently. Each side distinguishes confirmed closure from an order whose
outcome is uncertain and a side never attempted. Missing BUY reconciliation still
stops the workflow before SELL. That case prints `Overall: INCOMPLETE`, preserves
the successful BUY closure and returns status 1. `PASS` covers execution and trade
cashflow attribution; fee completeness is always reported separately. Missing
execution prices or unattributable P/L prevents a full PASS even after closure.

Transactions match the exact position `dealId`, because `reference` can contain
a separate ledger ID. A reference fallback is used only when no `dealId` is
supplied; explicit foreign IDs, currencies or markets cannot override that match.
Processed zero cashflows are valid. Five bounded history reads use explicit UTC
`from`/`to` windows rather than a moving ten-minute window. Fees remain separately
reported and incomplete when records are absent. No account balance change is
attributed to the test. Quote spread estimates are in account currency; they are
already embedded in fill-price P/L and must not be subtracted a second time.

The final account-wide positions snapshot is separate from the current run's
owned positions. A missing/failed check is `UNKNOWN`, never an assumed empty list.
Close confirmations must identify exactly the owned, fully closed position with
the correct opposite direction and size; an echoed reference alone is insufficient.

Safely display the saved result without credentials, network requests or orders:

```bash
uv run tb-demo-roundtrip --report-only
```

Saved position data is historical, and this command does not fetch new financial
records or overwrite the original report. Account-specific investigation reports
and recovered cashflow records remain private and are excluded from Git.
`test.py` is now the [DEMO order test](#demo-order-test-testpy): one BUY 100 EURUSD
with confirmed execution and position verification. It does not close the position.

A lock and durable intent journal under `.demo-integration/` or
`.live-integration/` prevent concurrent integration tests and retries after
uncertain outcomes. Results are saved privately in `buy-sell-results.json` in the
selected directory. The deleted root-level reports are not recreated. A known
owned position is closed once even if post-open price or stop verification fails.
If a close fails or is uncertain, the script stops, never proceeds to SELL, and
prominently reports the known remaining position or an unknown-exposure warning.
No unrelated position is closed. A failed or interrupted run can require manual
reconciliation; never erase an unresolved journal simply to retry. Quotes, stops
and estimated costs cannot guarantee a maximum loss or successful closure.

Run mocked coverage without any network access using
`.venv/bin/python scripts/test_offline.py`. No actual DEMO or LIVE orders were
submitted while implementing this workflow.

## LIVE preflight and user-run test

`tb-live-preflight` and `tb-demo-roundtrip` use the same permission-600 `.env`.
`tb-live-preflight` defaults to DEMO read-only checks, and `--REAL` or `--real`
selects its read-only LIVE checker. `tb-demo-roundtrip` defaults to the BUY/SELL
trading workflow above; add `--read-only` for diagnostic use. The legacy `--environment live` explicit selector remains supported.
Conflicting selectors are rejected, and authentication failures never reroute. The following commands perform authentication and reads only:

```bash
# Explicit DEMO read-only checks
uv run tb-demo-roundtrip --read-only
# Explicit LIVE selection; orders remain disabled.
uv run tb-live-preflight --REAL
```

The LIVE preflight checks authentication tokens, ping, session/account identity,
enabled LIVE CFD accounts, balance, available funds, leverage, EURUSD restrictions,
positions and working orders. It never switches accounts. Fixed official HTTPS
hosts, matching login/session/account IDs, active environment availability, and
any returned demo flag establish the selected environment. A CFD product type
alone is insufficient. There is no fallback between endpoints.

Account IDs come from `GET /accounts` and the active account from `GET /session`.
A single eligible active account needs no configured ID. If several eligible LIVE
accounts exist, the report lists masked accounts and selection keys; trading is
blocked until `--account SELECTION_KEY` explicitly selects the active account.
Selecting a different or unavailable account aborts; activate the intended account
through the platform before rerunning. Account selection is checked again before
execution. Strategy CLIs accept `--REAL`, `--real` and `--account` and use the shared
LIVE execution gate described above. Strategy loops must not be run as credential
validation: use the read-only integration checkers instead.

Requests use certificate verification, finite timeouts, no redirects/retries or
ambient proxy/netrc authentication, and at least 1.1 seconds between calls. Private
LIVE results/state are under Git-ignored `.live-integration/`; DEMO uses
`.demo-integration/`.
Successful read-only API checks are reported separately from trade readiness.

The older single-BUY `tb-live-preflight` execution path still requires `--REAL` (or the legacy
`--environment live`), `--execute-live-trade`,
user-chosen `--max-margin`, `--max-exposure`, and `--max-charges` in USD (USD accounts only), a verified private fee profile,
explicit account selection when needed, and an exact fresh phrase typed in a TTY.
Unknown risk data, existing exposure/orders, exceeded limits or unresolved prior
state block execution. It permits one EURUSD BUY of size 100 and a position-specific
DELETE of only its confirmed new position; no separate SELL is used.

Quotes, margin and costs are estimates. A market fill can slip; margin or a stop
does not cap possible loss. Uncertain outcomes stop mutation attempts and trigger
read-only reconciliation. No automatic opening/closing retries are permitted.
No real-money orders were submitted during shared-configuration validation.
