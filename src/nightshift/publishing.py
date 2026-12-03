"""End-of-night publishing: push the overnight branch and open or update a draft pull request."""
import json
import re
from dataclasses import dataclass
from pathlib import Path

from .errors import NightShiftError
from .git_manager import Git
from .github_auth import credential_environment, require_github_cli
from .process import Runner, redact

PR_URL = re.compile(r"https://github\.com/[^\s/]+/[^\s/]+/pull/\d+")
CHOICES = ("off", "push", "pull-request")


@dataclass
class Published:
    pushed: bool = False
    pull_request: str = ""
    problem: str = ""

    def summary(self) -> str:
        if self.problem:
            return ""
        if self.pull_request:
            return f"Pushed to GitHub · draft pull request {self.pull_request}"
        return "Pushed to GitHub" if self.pushed else ""


def publish(home: Path, repo: Path, branch: str, base: str, title: str, body: str, *,
            pull_request: bool, runner: Runner | None = None) -> Published:
    """Push `branch` to origin (fast-forward only) and, if asked, open or refresh its draft PR."""
    runner = runner or Runner()
    git = Git(runner, home)
    result = Published()
    try:
        # No force: if GitHub has commits NightShift does not, the push is refused rather than overwriting them.
        git.run(repo, "push", "--no-verify", "origin", f"refs/heads/{branch}:refs/heads/{branch}")
        result.pushed = True
        if pull_request:
            result.pull_request = open_pull_request(home, repo, branch, base, title, body, runner)
    except NightShiftError as exc:
        step = "open the pull request" if result.pushed else "push the branch"
        result.problem = f"Could not {step}: {redact(str(exc))[:500]}"
    return result


def open_pull_request(home: Path, repo: Path, branch: str, base: str, title: str, body: str,
                      runner: Runner) -> str:
    gh = require_github_cli(home)
    environment = credential_environment() | {"GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
    body = body[:60_000]

    def run(*args: str, stdin: str | None = None) -> str:
        outcome = runner.run([gh, *args], repo, 60, env=environment, input_text=stdin)
        if not outcome.ok:
            raise NightShiftError(redact(outcome.stderr.strip() or outcome.stdout.strip())[-400:]
                                  or f"gh exited with {outcome.returncode}", "github")
        return outcome.stdout

    existing = runner.run([gh, "pr", "view", branch, "--json", "url,state"], repo, 60, env=environment)
    if existing.ok:
        found = json.loads(existing.stdout or "{}")
        if found.get("state") == "OPEN" and PR_URL.fullmatch(found.get("url", "")):
            run("pr", "edit", branch, "--title", title, "--body-file", "-", stdin=body)
            return found["url"]
    output = run("pr", "create", "--draft", "--base", base, "--head", branch,
                 "--title", title, "--body-file", "-", stdin=body)
    if match := PR_URL.search(output):
        return match.group(0)
    raise NightShiftError("GitHub CLI did not return a pull request link.", "github")
