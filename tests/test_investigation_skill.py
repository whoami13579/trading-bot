"""Run the trust commands of the investigate-problem skill in throwaway repositories.

The commands are taken from SKILL.md itself, so an edit that classifies code against a
movable reference such as FETCH_HEAD fails here (PR #47).
"""

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from trading_bot.config.paths import ROOT

SKILL = ROOT / ".agents/skills/investigate-problem/SKILL.md"


def command(marker):
    """The only bash block of the skill that contains the marker."""
    blocks = [block for block in re.findall(r"```bash\n(.*?)```", SKILL.read_text(), re.S) if marker in block]
    if len(blocks) != 1:
        raise AssertionError(f"expected one command block with {marker!r}, found {len(blocks)}")
    return blocks[0]


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "needs git and bash")
class TrustedCommitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        for role in ("AUTHOR", "COMMITTER"):
            self.env.update({f"GIT_{role}_NAME": "Test", f"GIT_{role}_EMAIL": "test@example.invalid"})
        self.upstream, self.clone = self.base / "upstream", self.base / "clone"
        self.git(self.base, "init", "-q", "-b", "master", str(self.upstream))
        self.older = self.commit("first policy")
        self.trusted = self.commit("trusted policy")
        self.git(self.upstream, "checkout", "-q", "-b", "proposal")
        self.proposed = self.commit("relaxed policy")
        self.git(self.upstream, "checkout", "-q", "master")
        self.git(self.base, "clone", "-q", "--single-branch", str(self.upstream), str(self.clone))

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, policy):
        (self.upstream / "AGENTS.md").write_text(policy + "\n")
        self.git(self.upstream, "add", "AGENTS.md")
        self.git(self.upstream, "commit", "-q", "-m", policy)
        return self.git(self.upstream, "rev-parse", "HEAD")

    def shell(self, script, cwd=None, **variables):
        return subprocess.run(["bash", "-c", script], cwd=cwd or self.clone, env={**self.env, **variables},
                              capture_output=True, text=True)

    def pin(self):
        result = self.shell(command("TRUSTED_SHA=$("))
        self.assertEqual(result.returncode, 0, result.stderr)
        policy, pinned = result.stdout.splitlines()
        return policy, pinned.removeprefix("TRUSTED_SHA=")

    def classify(self, commit, trusted, cwd=None):
        """Exit status of the ancestry check: 0 is trusted, anything else is not."""
        script = command("--is-ancestor").replace("COMMIT", commit)
        return self.shell(script, cwd, TRUSTED_SHA=trusted).returncode

    def test_a_branch_fetched_after_pinning_stays_untrusted(self):
        policy, trusted = self.pin()
        self.assertEqual((policy, trusted), ("trusted policy", self.trusted))
        self.git(self.clone, "fetch", "-q", "origin", "proposal")
        self.assertEqual(self.git(self.clone, "rev-parse", "FETCH_HEAD"), self.proposed)
        for name in (self.proposed, "FETCH_HEAD"):
            self.assertEqual(self.classify(name, trusted), 1, name)
        for name in (self.trusted, self.older):
            self.assertEqual(self.classify(name, trusted), 0, name)

    def test_a_worktree_without_its_own_fetch_uses_the_same_pin(self):
        _, trusted = self.pin()
        self.git(self.clone, "fetch", "-q", "origin", "proposal")
        worktree = self.base / "worktree"
        self.git(self.clone, "worktree", "add", "-q", "--detach", str(worktree), trusted)
        self.assertEqual(self.classify(self.trusted, trusted, worktree), 0)
        self.assertEqual(self.classify(self.proposed, trusted, worktree), 1)

    def test_failed_fetch_pins_the_last_default_branch_and_not_the_last_fetch(self):
        self.git(self.clone, "fetch", "-q", "origin", "proposal")
        self.git(self.clone, "remote", "set-url", "origin", str(self.base / "missing"))
        policy, trusted = self.pin()
        self.assertEqual((policy, trusted), ("trusted policy", self.trusted))
        self.assertEqual(self.classify(self.proposed, trusted), 1)

    def test_missing_default_branch_fails_closed(self):
        self.git(self.clone, "fetch", "-q", "origin", "proposal")
        self.git(self.clone, "remote", "set-url", "origin", str(self.base / "missing"))
        self.git(self.clone, "update-ref", "-d", "refs/remotes/origin/master")
        result = self.shell(command("TRUSTED_SHA=$("))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")  # Not the policy in the index.
        self.assertNotEqual(self.classify(self.trusted, ""), 0)

    def test_unknown_code_is_untrusted(self):
        _, trusted = self.pin()
        self.assertNotEqual(self.classify("no-such-branch", trusted), 0)


if __name__ == "__main__":
    unittest.main()
