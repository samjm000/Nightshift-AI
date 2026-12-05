import os
import re
import shutil
import subprocess
import sys
import tempfile
import webbrowser
from pathlib import Path
from time import monotonic

from .errors import NightShiftError
from .managed_tools import find_github_cli
from .process import SAFE_ENV, Runner, adapter_failure, kill_tree, own_group, redact

HOST = "github.com"
DEVICE_URL = "https://github.com/login/device"
LOGIN_ARGS = ["auth", "login", "--hostname", HOST, "--web", "--git-protocol", "https"]
AUTH_ENV = (
    "GH_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
    "GIT_CONFIG_GLOBAL", "SSH_AUTH_SOCK", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "ALL_PROXY",
    "https_proxy", "http_proxy", "no_proxy", "all_proxy",
)
DEVICE_CODE = re.compile(
    r"\bone[- ]time (?:OAuth device )?code(?:\s*:\s*|\s*\()([A-Z0-9]{4}-[A-Z0-9]{4})\b", re.I,
)


def credential_environment() -> dict[str, str]:
    return {name: os.environ[name] for name in AUTH_ENV if name in os.environ}


def require_github_cli(home: Path | None = None) -> str:
    path = find_github_cli(home)
    if path is None:
        suggestion = (" On Ubuntu/WSL, run `sudo apt update && sudo apt install gh` in Ubuntu."
                      if os.environ.get("WSL_DISTRO_NAME") else " Install GitHub CLI (gh) and try again.")
        raise NightShiftError("GitHub CLI (gh) was not found." + suggestion, "dependency")
    return path


def check_github_account(runner: Runner, cwd: Path) -> str | None:
    gh = require_github_cli(cwd)
    environment = credential_environment() | {"GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
    result = runner.run([gh, "api", "--hostname", HOST, "user", "--jq", ".login"], cwd, 15, env=environment)
    if not result.ok:
        failure = adapter_failure(result, "GitHub account check")
        detail = result.stderr.lower()
        if (result.returncode == 4 or "gh auth login" in detail or failure.kind == "authentication"):
            return None
        raise failure
    login = result.stdout.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", login):
        raise NightShiftError("GitHub CLI returned an invalid account name.", "protocol")
    return login


class GitHubDeviceLogin:
    def __init__(self, cwd: Path):
        gh = require_github_cli(cwd)
        environment = {name: value for name, value in os.environ.items() if name in SAFE_ENV}
        environment.update(credential_environment())
        # gh can offer to configure Git during login. Keep any such change private.
        self.git_config = tempfile.NamedTemporaryFile(prefix="nightshift-github-gitconfig-")
        environment.update(GH_PROMPT_DISABLED="1", NO_COLOR="1", GIT_CONFIG_GLOBAL=self.git_config.name)
        try:
            self.process = subprocess.Popen(
                [gh, *LOGIN_ARGS], cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, **own_group(),
            )
        except OSError as exc:
            self.git_config.close()
            raise NightShiftError(f"Could not start GitHub CLI: {exc}", "dependency") from exc
        self.stream = self.process.stdout
        os.set_blocking(self.stream.fileno(), False)
        self.deadline = monotonic() + 15 * 60
        self.output = ""
        self.code = None

    def poll(self) -> int | None:
        for _ in range(4):
            chunk = self.stream.read(4096)
            if not chunk:
                break
            self.output = (self.output + chunk.decode("utf-8", errors="replace"))[-16_000:]
            if match := DEVICE_CODE.search(self.output):
                self.code = match.group(1).upper()
        status = self.process.poll()
        if status is not None:
            self.stream.close()
            self.git_config.close()
        elif monotonic() >= self.deadline:
            self.cancel()
            raise NightShiftError("GitHub sign-in expired. Start again for a fresh code.", "timeout")
        return status

    def error_detail(self) -> str:
        output = DEVICE_CODE.sub("one-time code: [expired]", self.output)
        detail = redact(output).strip()
        return detail.splitlines()[-1][:400] if detail else "GitHub CLI exited before sign-in completed."

    def cancel(self) -> None:
        if self.process.poll() is None:
            kill_tree(self.process)
            self.process.wait()
        self.stream.close()
        self.git_config.close()


def open_device_page() -> bool:
    return open_github_page(DEVICE_URL)


def open_github_page(url: str) -> bool:
    """Open a github.com page in the user's browser (the Windows browser under WSL)."""
    if not re.fullmatch(r"https://github\.com/[A-Za-z0-9._/-]*", url):
        raise ValueError("Only github.com pages can be opened.")
    if os.environ.get("WSL_DISTRO_NAME") and (windows_shell := shutil.which("powershell.exe")):
        subprocess.Popen(
            [windows_shell, "-NoProfile", "-NonInteractive", "-Command", f"Start-Process '{url}'"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **own_group(),
        )
        return True
    if sys.platform == "darwin":
        # macOS's own opener: webbrowser goes through an AppleScript, which a packaged app can't
        # always run, so the button did nothing.
        return subprocess.run(["/usr/bin/open", url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=30, check=False).returncode == 0
    return webbrowser.open(url)


def github_cli_json(runner: Runner, cwd: Path, *args: str):
    gh = require_github_cli(cwd)
    environment = credential_environment() | {"GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
    result = runner.run([gh, *args], cwd, 30, env=environment)
    if not result.ok:
        raise adapter_failure(result, "GitHub CLI")
    import json
    return json.loads(result.stdout or "null")


def list_repositories(runner: Runner, cwd: Path) -> list[dict]:
    """Repositories the signed-in account can push to, most recently pushed first."""
    import json
    gh = require_github_cli(cwd)
    environment = credential_environment() | {"GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
    result = runner.run([gh, "api", "--hostname", HOST, "--paginate",
                         "user/repos?per_page=100&sort=pushed&affiliation=owner,collaborator,organization_member",
                         "--jq", "[.[] | select(.permissions.push) | {name: .full_name, private: .private, description: .description}]"],
                        cwd, 30, env=environment)
    if not result.ok:
        raise adapter_failure(result, "GitHub CLI")
    # --paginate with --jq prints one JSON array per page, one after another.
    decoder, text, position, found = json.JSONDecoder(), result.stdout, 0, []
    while position < len(text):
        if text[position].isspace():
            position += 1
            continue
        page, position = decoder.raw_decode(text, position)
        found.extend(page if isinstance(page, list) else [])
    return [item for item in found if isinstance(item, dict)
            and re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", str(item.get("name", "")))][:300]


def commit_identity(runner: Runner, cwd: Path) -> tuple[str, str] | None:
    """A commit name and GitHub's private noreply email for the signed-in account."""
    data = github_cli_json(runner, cwd, "api", "--hostname", HOST, "user")
    if not isinstance(data, dict) or not isinstance(data.get("id"), int):
        return None
    login = str(data.get("login", ""))
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", login):
        return None
    name = str(data.get("name") or login).strip()[:100] or login
    return name, f"{data['id']}+{login}@users.noreply.github.com"
