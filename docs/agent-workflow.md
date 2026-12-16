# Coding agent workflow

## Shared instructions and skill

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
.claude/skills/implement-issue    -> ../../.agents/skills/implement-issue
```

Update [SKILL.md](../.agents/skills/implement-issue/SKILL.md) or its
[PR template](../.agents/skills/implement-issue/references/pr-template.md) in the
canonical directory. Keep the folder name aligned with the frontmatter `name`,
use portable Agent Skills metadata, and resolve reference paths from the skill
directory. Future shared skills can use the same canonical directory and
relative link arrangement. [Agent Skills specification](https://agentskills.io/specification)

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
- On a symlink-capable checkout, `git ls-files -s -- .claude/skills/implement-issue`
  should show mode `120000`. In a POSIX shell, `readlink .claude/skills/implement-issue`
  should show `../../.agents/skills/implement-issue`. Check that both `SKILL.md`
  and `references/pr-template.md` are readable within the linked directory.
  Git mode alone verifies the index entry. The checkout also needs a working link.

### Verified on Linux

- Codex CLI 0.177.4 included the root instructions in its rendered prompt and
  listed one enabled skill at the canonical path through the local App Server
  `skills/list` request.
- Claude Code 2.1.348 listed the project skill and slash command. A
  localhost-only dry run with tools disabled confirmed that `@AGENTS.md` and the
  symlinked skill body were included in model input and the slash command
  forwarded its synthetic issue argument.
- These checks cover local discovery and Claude Code command expansion. The
  full issue workflow and native Windows and WSL sessions were outside the
  compatibility test.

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
ask Claude Code to read and follow `.agents/skills/implement-issue/SKILL.md`
directly with the issue number or URL. References still resolve from that
canonical directory. This manual invocation preserves one source and does not
provide the slash command. [WSL filesystem guidance](https://learn.microsoft.com/en-us/windows/wsl/filesystems)
