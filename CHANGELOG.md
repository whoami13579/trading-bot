# Changelog

Notable changes to online trading behavior. Backtest results are unchanged
unless stated.

## Unreleased

### Changed: moving-average and sma reverse with a confirmed close (issue #10)

**Online behavior change.** On a signal change, moving-average and sma no longer
stop trading (`reversal_requires_confirmed_close`, PR #14). They now stop and
reverse:

1. close the owned position by its deal ID;
2. wait for the broker to confirm it `FULLY_CLOSED` and the position list to no
   longer show it, while the signal is still valid (`--max-signal-delay`);
3. recheck positions, ownership, unowned positions, shutdown, session and account
   and, in LIVE, the `--max-orders` opening budget;
4. open the opposite side, which is confirmed and recorded as owned like any entry.

The online positions now match the backtests' direction after each completed
transition (+100, −100, +100, −100 for size 100). They are never long/flat.
Netting and hedging accounts receive identical requests. No opposite market order
is ever sent over an open position.

What can still differ from the backtest (and is stated in each report):

- the two legs fill as separate market orders, at their own prices;
- if the closure is not confirmed while the signal is valid, that signal opens
  nothing and the run is flat until the next fresh decision;
- LIVE: a reversal uses one opening order. With the default `--max-orders 1`, the
  first LIVE reversal closes the position and the run stops flat
  (`reversal_entry_not_permitted`). Every other LIVE limit still applies to the
  opposite entry. No default was changed.

A partial closure, a rejected or inconsistent confirmation, or an uncertain
order outcome stops trading for manual reconciliation (existing policies). hma,
ema-hma and multiple-hma are unchanged: they declare the default
`REFUSE_REVERSAL` policy.

**LIVE closure confirmation matches DEMO (PR #15 review).** The LIVE gate
previously accepted a reversal close once the confirmation was `ACCEPTED` for its
reference and the deal was no longer listed; it did not read `affectedDeals`.
A reversal close now asks the gate (`closePosition(dealId,
require_full_close=True)`) for the DEMO rule as well: exactly the owned deal,
`FULLY_CLOSED`. Otherwise the gate stops (`live_close_not_fully_closed`) before
the opposite entry, with the journal still pending and owning the deal. Both
paths share one predicate (`network_recovery.fully_closed`). Ordinary closes
(FLAT, and every other strategy) are unchanged in DEMO and LIVE. Verified offline
only, with the real gate and a mocked broker; no LIVE request was made.

Details: [shared execution](docs/shared-execution.md#stop-and-reverse-issue-10),
[validation report](docs/reversal-validation-report.md).
