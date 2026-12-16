---
name: implement-issue
description: Implement a GitHub issue in the trading-bot repository, validate changes, and deliver a pull request while preserving trading safety and research integrity.
---

# Implement a GitHub issue

Use the issue number or GitHub issue URL supplied in the request or invocation
arguments. Resolve a bare number against the trading-bot repository. Verify that
the target issue belongs to this repository and read the root `AGENTS.md` for
repository rules. Ask for the issue identifier if it is missing or ambiguous.
Carry the work through delivery and CI verification when authorized.

## Analyze the issue

Read the full issue, comments, and acceptance criteria. Check dependencies, linked
issues and pull requests, and overlapping work. Inspect the relevant source,
tests, and documentation. Identify whether the scope includes a bug fix, feature,
documentation, research, or trading integration. Map each criterion to a change
or evidence and note any restrictions on broker access or delivery.

## Prepare the checkout

Inspect Git status, branches, worktrees, and open pull requests. Fetch current
remote changes and use the isolated branch and worktree workflow in `AGENTS.md`.
Reuse a checkout only when it is suitable for this issue and its changes are
accounted for. Confirm the checkout and base before running commands. Record
baseline results and distinguish existing failures from task regressions.

## Implement and validate

Implement the smallest complete solution. Reuse existing infrastructure and add
regression tests where behavior changes or where existing coverage would miss a
failure. Run targeted checks and this validation sequence from the worktree root.
Use the sequence for the baseline and the final verification.

```bash
uv sync --locked
uv run --locked tb-check-environment
uv run --locked tb-check-offline
git diff --check
```

Keep automated checks offline. Run separate DEMO integration checks only when a
change needs broker evidence that offline tests cannot provide, and only within the
authorization and isolation rules in `AGENTS.md`. Record the scope, results, cleanup,
and any uncertainty without exposing private account data. For research, preserve
the preregistration, frozen holdout, fingerprints, numerical regression results,
and evidence needed to reproduce the study.

## Review and document

Review the complete diff, including staged and newly added files. Check correctness,
regressions, trading safeguards, secrets, machine-specific settings, look-ahead
bias, data leakage, unrelated changes, and each acceptance criterion. Fix issues
introduced by the change and rerun affected checks. Update the documentation that
the change affects. Check the staged diff with `git diff --cached --check`.

## Deliver and verify CI

A user request to resolve the issue with this skill authorizes an isolated feature
branch and worktree, task-related edits and tests, commits, a feature branch push,
an issue pull request (new or updated), CI inspection, and fixes for CI failures
introduced by the task. Apply explicit task restrictions and the shared Git and
runtime boundaries in `AGENTS.md`. Leave the PR open for review and preserve other
agents' branches and worktrees.

Before creating or updating the pull request, read the
[PR template](references/pr-template.md) from this skill directory and tailor it
to the issue. Search for a suitable existing PR before opening one. Use
`Closes #N` only when the PR completes the issue. Use `Part of #N` or `Refs #N`
for partial work and state what remains. Push the feature branch, open or update
the PR against the issue's target branch (default `master`), and check GitHub
Actions on the delivered commit. Correct task-introduced failures and recheck CI.

## Report the outcome

Report the issue number, implementation summary, acceptance criteria status,
changed files, branch, worktree, commit SHA, and PR URL. Include commands actually
run and their results, DEMO integration results when applicable, and CI status
for that commit. Disclose limitations, unresolved problems or exposure, and
potential conflicts with concurrent work. Mark skipped, blocked, and pending
checks explicitly.
