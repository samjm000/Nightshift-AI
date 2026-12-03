import contextlib
import io
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nightshift.cli import main
from nightshift.config import load

FAKE_GH = """#!/bin/sh
# Stand-in for GitHub CLI: records calls, keeps one PR per branch.
echo "$@" >> "$FAKE_GH_LOG"
cat > /dev/null
case "$1 $2" in
  "pr view") if [ -f "$FAKE_GH_STATE" ]; then echo '{"url":"https://github.com/me/repo/pull/7","state":"OPEN"}'; exit 0; fi
             echo "no pull requests found" >&2; exit 1 ;;
  "pr create") touch "$FAKE_GH_STATE"; echo "https://github.com/me/repo/pull/7" ;;
  "pr edit") echo "https://github.com/me/repo/pull/7" ;;
esac
"""


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


class EndOfNightPublishing(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.origin = root / "origin.git"
        git(root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.repo = root / "repo"
        git(root, "clone", "-q", str(self.origin), str(self.repo))
        git(self.repo, "config", "user.name", "NightShift Tests")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "Initial")
        git(self.repo, "push", "-q", "origin", "main")
        self.home = root / "data"
        bin_dir = root / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        self.log = root / "gh.log"
        # NightShift passes tools only an allowlisted environment, so bake the paths into the script.
        gh.write_text(FAKE_GH.replace("$FAKE_GH_LOG", str(self.log)).replace("$FAKE_GH_STATE", str(root / "pr-open")))
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
        env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cli("init")
        self.cli("project", "add", str(self.repo))

    def cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = main(["--home", str(self.home), *args])
        return code, output.getvalue()

    def handover(self):
        return (self.home / "nightshift-reports" / "handover.md").read_text()

    def test_off_by_default_keeps_the_branch_local(self):
        self.cli("task", "add", "First fix")
        self.cli("run", "--once", "--branch-name", "mon")
        self.assertEqual(git(self.origin, "branch", "--list", "nightshift/mon"), "")
        self.assertNotIn("GitHub:", self.handover())

    def test_push_and_draft_pull_request_then_update_it(self):
        code, said = self.cli("project", "publishing", "pull-request")
        self.assertEqual(code, 0)
        self.assertIn("draft pull request", said)
        config = load(self.home / "config.yaml")
        self.assertTrue(config.execution.auto_push and config.execution.pull_request)

        self.cli("task", "add", "First fix")
        self.cli("run", "--once", "--branch-name", "mon")
        local = git(self.repo, "rev-parse", "nightshift/mon")
        self.assertEqual(git(self.origin, "rev-parse", "nightshift/mon"), local)
        self.assertIn("GitHub: Pushed to GitHub · draft pull request https://github.com/me/repo/pull/7",
                      self.handover())
        calls = self.log.read_text()
        self.assertIn("pr create --draft --base main --head nightshift/mon", calls)
        self.assertIn("NightShift mon: 1 of 1 tasks done", calls)

        # A second run the same night adds a commit and refreshes the same pull request.
        self.cli("task", "add", "Second fix")
        self.cli("run", "--once", "--branch-name", "mon")
        self.assertEqual(git(self.origin, "rev-list", "--count", "main..nightshift/mon"), "2")
        self.assertIn("pr edit nightshift/mon", self.log.read_text())
        self.assertEqual(self.log.read_text().count("pr create"), 1)

    def test_never_overwrites_github(self):
        self.cli("project", "publishing", "push")
        # Someone else already has a different nightshift/tue on GitHub.
        other = Path(self.repo.parent / "other")
        git(self.repo.parent, "clone", "-q", str(self.origin), str(other))
        git(other, "-c", "user.name=x", "-c", "user.email=x@example.invalid",
            "commit", "-q", "--allow-empty", "-m", "Theirs")
        git(other, "push", "-q", "origin", "HEAD:refs/heads/nightshift/tue")
        theirs = git(other, "rev-parse", "HEAD")
        self.cli("task", "add", "First fix")
        self.cli("run", "--once", "--branch-name", "tue")
        self.assertEqual(git(self.origin, "rev-parse", "nightshift/tue"), theirs)
        handover = self.handover()
        self.assertIn("**GitHub**: Could not push the branch", handover)
        self.assertIn("still on this computer", handover)


if __name__ == "__main__":
    unittest.main()
