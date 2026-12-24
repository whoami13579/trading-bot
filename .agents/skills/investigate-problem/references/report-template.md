# Investigation report

Keep the headings that apply and scale the detail to the problem. Support each claim
with evidence, and write "not checked" or "unknown" where there is none. Remove
credentials, tokens, account and deal identifiers, private configuration, query
strings, and raw API payloads.

## Summary

State the answer in a few sentences: what happened, the cause and its status
(confirmed, probable, hypothesis, or unknown), whether the problem is still
occurring, and the recommended action. Put any uncertain order or open exposure
first.

## Environment

- Commit SHA the evidence applies to, and the checkout inspected if different.
- `TRUSTED_SHA`: the pinned default-branch commit whose instructions applied, and
  whether it was fetched for this investigation or was the last fetched one.
- Whether any code other than `TRUSTED_SHA` was run, its full SHA, and how it was isolated.
- DEMO, LIVE, or offline. Strategy, command, and relevant options.
- Process state, platform, and time range in UTC.

## Expected and actual behavior

Describe both, with the source of the expectation, such as documentation, a test, or
an earlier version.

## Reproduction

List the commands actually run, in order, with their results. State whether the
problem was reproduced, how many times out of how many attempts, and the conditions
tried. If it was not attempted, say why.

## Evidence and findings

| Finding or hypothesis | Status | Confidence | Evidence for and against |
| --- | --- | --- | --- |
| Statement | Confirmed, Probable, Hypothesis, or Ruled out | High, medium, or low | Log line, `file:line`, commit, or test result |

For a network or API incident, add the sanitized request details:

| Time (UTC) | Method | Endpoint template | Status | Elapsed | Failure category | Redirect destination class |
| --- | --- | --- | --- | --- | --- | --- |

## Recommendation and validation plan

Give the smallest solution and where it applies, the alternatives considered, the
trade-offs, and the remaining risks. Name the regression test and checks that would
show it works.

## Tests performed

List test runs and diagnostics with their results, including failures, skipped
checks, and checks that need further authorization.

## Changes and cleanup

- Tracked files, configuration, runtime data, and processes: confirm that they are
  unchanged, or state exactly what changed.
- Temporary artifacts created, including changes made inside an investigation-owned
  worktree, and whether each was removed or kept.
- DEMO requests or orders, when applicable: scope, limits, outcome, cleanup, and any
  remaining or uncertain exposure.

## Limitations and next action

State what remains uncertain and which check would settle it. Include code that was
only inspected because isolation was unavailable. Give the proposed issue
title and body or the next action, and the authorization it needs.
