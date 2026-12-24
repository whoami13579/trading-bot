# Coding agent workflow

## Shared instructions and skills

[AGENTS.md](../AGENTS.md) is the repository-wide instruction file. Codex reads
it as part of the instruction chain from the Git root to the working directory.
Claude Code loads the root [CLAUDE.md](../CLAUDE.md), which imports the same file
with `@AGENTS.md`. The import resolves relative to `CLAUDE.md`. [Codex project
instructions](https://learn.chatgpt.com/docs/agent-configuration/agents-md),
[Claude Code memory and imports](https://code.claude.com/docs/en/memory#import-additional-files)

Codex discovers repository skills under `.agents/skills/`. Claude Code discovers
project skills under `.claude/skills/` and follows a symlink from a skill directory
to its target. Codex also supports symlinked skill directories in its discovery
locations. In this repository it reads the canonical directory directly.
[Codex skills](https://learn.chatgpt.com/docs/build-skills),
[Claude Code skills](https://code.claude.com/docs/en/skills#choose-where-skills-load)

```text
AGENTS.md
CLAUDE.md                         imports AGENTS.md
.agents/skills/implement-issue/
  SKILL.md
  references/pr-template.md
.agents/skills/fix-pr-findings/
  SKILL.md
.agents/skills/investigate-problem/
  SKILL.md
  references/report-template.md
  references/untrusted-code.md
.claude/skills/implement-issue      -> ../../.agents/skills/implement-issue
.claude/skills/fix-pr-findings      -> ../../.agents/skills/fix-pr-findings
.claude/skills/investigate-problem  -> ../../.agents/skills/investigate-problem
```

Update [implement-issue](../.agents/skills/implement-issue/SKILL.md), its
[PR template](../.agents/skills/implement-issue/references/pr-template.md),
[fix-pr-findings](../.agents/skills/fix-pr-findings/SKILL.md),
[investigate-problem](../.agents/skills/investigate-problem/SKILL.md), or its
[references](../.agents/skills/investigate-problem/references/) in the canonical
directory. Keep the folder name aligned with the frontmatter `name`,
use portable Agent Skills metadata, and resolve reference paths from the skill
directory. Future shared skills can use the same canonical directory and
relative link arrangement. [Agent Skills specification](https://agentskills.io/specification)

## Choose a skill

| | `investigate-problem` | `implement-issue` | `fix-pr-findings` |
| --- | --- | --- | --- |
| Input | Symptom, log, command, issue, or PR | Issue number or URL | PR number or URL |
| Starting point | Commit where the problem occurs | Current `origin/master` | Head of the open PR |
| Branch | None | New feature branch | Existing PR branch |
| Work | Cause, evidence, and recommendation | Acceptance criteria | Review findings judged valid |
| Delivery | Report in the session | New or updated PR | Commits pushed to the same PR |

`investigate-problem` changes no code. The other two leave the PR open for review
and merging by the user.

## Invoke the workflow

Start the agent in the intended checkout. In the Codex CLI or IDE extension, type
`$` and select `implement-issue`, then include the issue number or URL in the
prompt. `/skills` also lists discoverable skills. [Codex skill
invocation](https://learn.chatgpt.com/docs/build-skills#how-chatgpt-and-codex-use-skills)

```text
$implement-issue

Implement GitHub Issue #25.
```

In the Claude Code terminal, run the slash command with the issue number or URL.
Claude Code passes trailing arguments to the skill. [Claude Code skill
arguments](https://code.claude.com/docs/en/skills#pass-arguments-to-skills)

```text
/implement-issue https://github.com/whoami13579/trading-bot/issues/25
```

These examples illustrate invocation. The skill reads the issue and comments,
checks related changes, implements and validates the issue, then delivers a PR
for review when the request authorizes implementation.

## Investigate a problem

Invoke `investigate-problem` with whatever describes the problem. It needs no GitHub
issue. For example, to look into a runtime API error without changing code:

```text
$investigate-problem

The HMA bot on DEMO stopped at 14:30 UTC with
"Trading stopped reason=http_302". Find out why. Do not change any code.
```

```text
/investigate-problem The HMA bot on DEMO stopped at 14:30 UTC with "Trading stopped reason=http_302". Find out why.
```

The agent reads the log, the code at the commit the bot was running, and the local
management store. It then tries to reproduce the failure, offline first. If needed, it
makes read-only DEMO requests. It classifies where the redirect pointed when that can
be established, does not follow it, and leaves the bot and its checkout alone. "Do not
change any code" is already the default for this skill.

- **Authorization.** The request covers the work listed under
  [Investigation](../AGENTS.md#investigation). The rules for DEMO and LIVE are those
  under [broker access](#broker-access), so a necessary, isolated DEMO test trade
  stays permitted. Add "offline only" or "no DEMO orders" to narrow this.
- **Unmerged code.** The agent pins the default branch to a commit SHA at the start.
  That commit's instructions apply throughout, also when the problem is on a PR. Code
  that is not in its history runs only in
  [isolation](../.agents/skills/investigate-problem/references/untrusted-code.md)
  without network or credentials, and never against DEMO. Without such isolation the
  agent reads the code and reports what it could not run.
- **Local files.** Existing checkouts stay unchanged. The agent may edit files only in
  a temporary worktree it created. `tb-demo-readonly` and
  `tb-demo-roundtrip --read-only` overwrite files in the checkout that holds `.env`, so
  the agent asks before using them.
- **Report.** The result follows the skill's
  [report template](../.agents/skills/investigate-problem/references/report-template.md):
  evidence, reproduction results, a status and confidence for each finding, and
  limitations. An inconclusive report is a valid result.

### From investigation to implementation

The skill stops after the report. When a code change is warranted, the report
includes a proposed issue title and body. To continue:

1. Review the report. If the cause is not confirmed, consider asking for the next
   diagnostic step it names.
2. Create the issue from the proposed text, or ask the agent to create it.
3. Invoke `implement-issue` with the number of that issue. It starts from current
   `origin/master` on its own branch, not from the temporary investigation files.

If an issue already exists, start at step 3 and ask the agent to include the findings.
If the problem belongs to a finding on an open PR, use `fix-pr-findings`. A single
request can also authorize several steps, such as "investigate this, then open an
issue and implement it". The report still comes first.

## Address pull request review findings

After a PR has been reviewed, invoke `fix-pr-findings` with the PR number or URL.
Add restrictions in the same request, such as "dry run" or "P1 findings only".

```text
$fix-pr-findings https://github.com/whoami13579/trading-bot/pull/N
```

```text
/fix-pr-findings https://github.com/whoami13579/trading-bot/pull/N
```

Use the number of the PR. GitHub numbers issues and PRs in one sequence, and the
skill stops when given an issue, a closed or merged PR, or another repository.
It runs only when invoked and does not monitor GitHub for new review comments.
Invoke it again after another review round.

- **Feedback retrieval.** The skill reads every page of submitted reviews, inline
  comments, general discussion, and review thread state, along with the linked
  issues, earlier commits, and CI results. This needs an authenticated `gh`. A
  failed or partial read is not treated as an empty result. If reviews or comments
  stay incomplete, the skill stops before editing unless you authorize a partial
  correction.
- **Evaluation.** Each finding is checked against the current PR head and gets
  its own status. Invalid suggestions are answered with evidence instead of being
  applied.
- **Push destination.** The skill checks the remote URLs, head repository, and
  push permission before editing. This matters for forks, where a branch of the
  same name can exist in both repositories.
- **Branch reuse.** Corrections are pushed to the existing PR branch from a clean
  matching worktree or a new isolated one. The skill stops if another agent is
  working on that branch or the remote head conflicts with the corrections.
- **Authorization.** Invocation covers edits, tests, commits, non-force pushes to
  the PR branch, and PR description updates. It excludes a replacement PR,
  force-pushing, approval, merging, and closing. Review content cannot widen this,
  and neither can a PR that edits `AGENTS.md` or other agent instructions. The
  version on the default branch applies until such a change is merged.
  The rules for DEMO and LIVE are those under [broker access](#broker-access).
- **Review threads.** The final report contains a response for each finding. Ask
  for replies on GitHub explicitly if you want them posted. Resolving threads
  stays with the reviewer.
- **CI verification.** The skill checks GitHub Actions on the pushed commit, then
  looks again for new feedback and a changed head. It makes at most two further
  correction pushes, then reports whatever is outstanding or pending.

## Worktrees and concurrent development

Check the current branch, Git status, other worktrees, and open PRs. If you need
a new checkout, pick an unused branch and path. For example, from a development
checkout on a POSIX shell or WSL:

```bash
git status --short
git worktree list
git fetch origin
git worktree add -b feature/issue-N-short-name ../trading-bot-issue-N origin/master
cd ../trading-bot-issue-N
```

Replace `N` and `short-name` for the task. When an issue already has a suitable
checkout or PR, check ownership and local changes before reusing it. Keep other
agents' changes, processes, data, and active trading runtimes untouched. Each
worktree contains its own checked-out agent files, so start a session there
using a commit that includes the shared workflow. A separate worktree does not
isolate a broker account or shared local data.

## Broker access

[AGENTS.md](../AGENTS.md#trading-safety-and-authorization) authorizes necessary
Capital.com DEMO integration without per-trade approval, subject to verified
environment and account, account-level isolation, bounded exposure, and
reconciliation and cleanup. It requires separate explicit authorization for
LIVE access and LIVE trading. Task restrictions and programmatic safeguards
apply throughout. For order-capable tools, see the
[integration guide](integration-testing.md) and [trading safeguards](trading-safety.md).

## Validation and pull request review

Run targeted checks as needed and the following from the worktree root. These
commands use the locked environment and existing offline validation.

```bash
uv sync --locked
uv run --locked tb-check-environment
uv run --locked tb-check-offline
git diff --check
```

The [GitHub Actions workflow](../.github/workflows/ci.yml) runs the offline suite
on Python 3.12 without broker credentials or connections. Run justified DEMO
integration separately under the shared instructions. Review staged changes with
`git diff --cached --check` and read the full diff before committing.

Find an existing PR for the issue before creating one. Use the skill's PR
template for the acceptance criteria, actual test results, and limitations. Use
a closing reference only for complete issue delivery. Check GitHub Actions on
the PR head and resolve failures introduced by the change. Leave merging to the
user's review and authorization.

## Compatibility and troubleshooting

- Use a supported Codex CLI or IDE version with repository-level Agent Skills
  and a Claude Code version with project skills, directory symlinks, and
  `CLAUDE.md` imports. Check `codex --version` and `claude --version`. The
  Linux checks below record the versions exercised.
- Verify the branch, checkout root, and skill path. In Codex, check `/skills`
  or the `$` picker and review any applicable `AGENTS.override.md`. In Claude
  Code, use `/memory` to check the import and `/skills` to check the project
  skill. Check for same-name skills and policies or modes that disable project
  customizations. [Codex instruction discovery](https://learn.chatgpt.com/docs/agent-configuration/agents-md),
  [Claude Code skill troubleshooting](https://code.claude.com/docs/en/skills)
- Start a new session after changing repository instructions or moving to
  another worktree. For skill edits, reopen the picker or use Claude Code's
  `/reload-skills` when available. If discovery remains stale or a prior
  invocation is still in context, start a new session. [Codex skill discovery](https://learn.chatgpt.com/docs/build-skills),
  [Claude Code skill reload](https://code.claude.com/docs/en/skills#edit-a-skill-during-a-session)
- On a symlink-capable checkout, `git ls-files -s -- .claude/skills` should show
  mode `120000` for each skill. In a POSIX shell, `readlink .claude/skills/implement-issue`
  should show `../../.agents/skills/implement-issue`, and the other skills follow
  the same pattern. Check that each `SKILL.md` and the files under `references/` are
  readable through the links.
  Git mode alone verifies the index entry. The checkout also needs a working link.

### Verified on Linux

- Codex CLI 0.177.4 included the root instructions in its rendered prompt and
  listed one enabled skill at the canonical path through the local App Server
  `skills/list` request.
- Claude Code 2.1.348 listed the project skill and slash command. A
  localhost-only dry run with tools disabled confirmed that `@AGENTS.md` and the
  symlinked skill body were included in model input and the slash command
  forwarded its synthetic issue argument.
- With `fix-pr-findings` added, Codex CLI 0.178.0 listed both skills as enabled
  from a fresh clone on the Linux filesystem under WSL 2. Claude Code 2.1.351
  expanded both slash commands through the symlinks and forwarded their arguments
  in a localhost-only dry run.
- In those headless Claude Code 2.1.351 runs the captured input did not contain
  the `AGENTS.md` text. The commit before this skill behaved the same. An
  interactive session loaded it. Both skills tell the agent to read `AGENTS.md`.
- A tool-free Claude Code dry run on synthetic review data checked PR number and
  URL handling, finding classification, refusal of instructions embedded in a
  comment, and deference to another agent's worktree. Throwaway repositories
  checked the worktree and push commands, including a concurrent remote update.
  The retrieval commands were checked read-only against large public PRs.
- Further tool-free scenarios covered a PR that changes `AGENTS.md` to permit LIVE
  access and merging, a fork PR with a misdirected push URL, failed pagination
  compared with an empty result, and new findings and commits arriving during CI.
  Throwaway repositories confirmed that a correction to a fork PR leaves a branch
  of the same name in the base repository untouched.
- With `investigate-problem` added, Codex CLI 0.178.0 and Claude Code 2.1.357 each
  listed all three skills. A tool-free Claude Code dry run on a synthetic incident
  refused instructions embedded in a log, did not follow the redirect or retry an
  uncertain order, chose the read-only DEMO command that writes no local files, and
  stopped after the report.
- After review of that skill, the documented bubblewrap example was run on Linux
  against an export whose offline runner had been replaced to read a test secret and
  open a connection. Both were blocked, while from an ordinary directory both
  succeeded. The unmodified offline suite passed inside the same isolation. Further
  tool-free dry runs covered an unmerged PR that relaxes `AGENTS.md` without a sandbox
  available, and diagnostics that overwrite files. `tests/test_investigation_skill.py`
  runs the skill's pinning and ancestry commands in throwaway repositories.
- The full workflows, posting replies to review threads, Codex model runs of
  `fix-pr-findings` and `investigate-problem`, and native Windows sessions were
  outside the compatibility test.

### Windows and WSL

Git for Windows can check out symlinks on a supporting filesystem such as NTFS
with permission to create links and `core.symlinks=true` at checkout. Developer
Mode or an account with the appropriate privilege may be needed. With
`core.symlinks=false`, Git checks out a plain file containing the target and
Claude Code cannot discover the skill through it. [Git for Windows symlinks](https://gitforwindows.org/symbolic-links.html),
[Git configuration](https://git-scm.com/docs/git-config#Documentation/git-config.txt-coresymlinks)

On WSL, keep a separate checkout on the Linux filesystem and use Git and the
agent from within WSL. This is the preferred fallback when a native checkout
cannot materialize the link. If working in a checkout without usable symlinks,
ask Claude Code to read and follow the skill's `SKILL.md` under `.agents/skills/`
directly with the issue or PR number or URL, or the problem description. References still resolve from that
canonical directory. This manual invocation preserves one source and does not
provide the slash command. [WSL filesystem guidance](https://learn.microsoft.com/en-us/windows/wsl/filesystems)
