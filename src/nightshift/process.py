import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from .errors import NightShiftError

OUTPUT_LIMIT = 256_000
SAFE_ENV = {"PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
            "SYSTEMROOT", "SSL_CERT_FILE", "SSL_CERT_DIR"}
SECRET_NAMES = re.compile(r"token|secret|pass(?:word|wd)?|api[_-]?key|credential", re.I)
SECRET_TEXT = re.compile(
    r"(?im)((?:[\w-]*(?:token|secret|password|passwd|api[_-]?key|credential)[\w-]*|authorization)"
    r"""["']?\s*[:=]\s*['"]?(?:bearer\s+)?)([^\s"',;}]+)"""
)
TOKEN = re.compile(r"\b(?:elm-[\w-]{8,}|sk-[\w-]{8,}|gh[pousr]_[\w]{8,}|github_pat_[\w_]{8,}|AKIA[A-Z0-9]{16})\b")
PRIVATE_KEY = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", re.S)
URL_AUTH = re.compile(r"(https?://)[^/\s@]+@", re.I)


WINDOWS = sys.platform == "win32"
SAFE_ENV.update({"USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PATHEXT",
                 "COMSPEC", "TEMP", "TMP", "HOMEDRIVE", "HOMEPATH", "WINDIR"} if WINDOWS else set())


def own_group() -> dict:
    """Popen options that put a child in its own process group, so its whole tree can be stopped."""
    return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"start_new_session": True}


def kill_tree(process: subprocess.Popen) -> None:
    """Kill a child and everything it started (the process group on macOS/Linux, the tree on Windows)."""
    if WINDOWS:
        if process.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def redact(value):
    if isinstance(value, dict):
        return {redact(key): redact(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if not isinstance(value, str):
        return value
    secrets = {item for key, item in os.environ.items() if SECRET_NAMES.search(key) and len(item) >= 4}
    for secret in sorted(secrets, key=len, reverse=True):
        value = value.replace(secret, "[REDACTED]")
    value = SECRET_TEXT.sub(r"\1[REDACTED]", value)
    value = URL_AUTH.sub(r"\1[REDACTED]@", value)
    return PRIVATE_KEY.sub("[REDACTED]", TOKEN.sub("[REDACTED]", value))


@dataclass(frozen=True)
class Result:
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    duration_seconds: float

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


class Runner:
    def __init__(self, deadline: float | None = None):
        self.deadline = deadline

    def remaining(self, timeout: float) -> float:
        if self.deadline is not None:
            timeout = min(timeout, self.deadline - monotonic())
        if timeout <= 0:
            raise NightShiftError("Run time limit reached.", "runtime")
        return timeout

    def run(self, argv: list[str], cwd: Path, timeout: float, *,
            env: dict[str, str] | None = None, input_text: str | None = None,
            output_limit: int = OUTPUT_LIMIT) -> Result:
        timeout = self.remaining(timeout)
        executable = shutil.which(argv[0], path=os.environ.get("PATH", os.defpath))
        if executable is None:
            raise NightShiftError(f"Executable unavailable: {argv[0]}", "dependency")
        environment = {key: value for key, value in os.environ.items() if key in SAFE_ENV}
        environment.update(env or {})
        started = monotonic()
        with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            if input_text is not None:
                stdin.write(input_text.encode())
                stdin.seek(0)
            try:
                process = subprocess.Popen(
                    [str(Path(executable).absolute()), *argv[1:]], cwd=cwd, env=environment,
                    stdin=stdin, stdout=stdout, stderr=stderr, **own_group(),
                )
            except OSError as exc:
                raise NightShiftError(f"Cannot start {argv[0]}: {exc}", "permission") from exc
            timed_out = False
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                kill_tree(process)
                process.wait()
            return Result(argv, process.returncode, read_output(stdout, output_limit),
                          read_output(stderr, output_limit), timed_out, monotonic() - started)


def read_output(file, limit: int) -> str:
    file.seek(0)
    data = file.read(limit + 1)
    if len(data) > limit:
        return data[:limit].decode(errors="replace") + "\n[output truncated]"
    return data.decode(errors="replace")


def require_flags(runner: Runner, executable: str, cwd: Path, flags: list[str], *subcommands: str) -> None:
    result = runner.run([executable, *subcommands, "--help"], cwd, 15)
    if not result.ok:
        raise NightShiftError(f"Unable to read {executable} --help.", "dependency")
    available = set(re.findall(r"(?<![\w-])--[\w-]+", result.stdout + result.stderr))
    missing = set(flags) - available
    # argparse often prints a single --foo | --no-foo option pair.
    if missing:
        raise NightShiftError(f"{executable} lacks required flags: {', '.join(sorted(missing))}", "dependency")


def adapter_failure(result: Result, name: str) -> NightShiftError:
    if result.timed_out:
        return NightShiftError(f"{name} timed out.", "timeout")
    output = f"{result.stderr}\n{result.stdout}".strip()
    message = f"{name} failed: {redact(output[:4000]) or f'exit code {result.returncode}'}"
    patterns = {
        "authentication": r"\b401\b|unauthorized|not logged in|not authenticated|authentication|invalid api key|please (?:log|sign) in|run /login|failed to authenticate|session expired",
        "rate_limit": r"\b429\b|rate.limit|usage limit|quota|hit your limit|out of extra usage",
        "permission": r"\b403\b|permission denied|forbidden|not permitted|not authorized|read-only file system",
        "transient": r"\b50[0234]\b|overloaded|connection refused|network error|eai_again|enotfound|failed to connect",
    }
    for kind, pattern in patterns.items():
        if re.search(pattern, output, re.I):
            return NightShiftError(message, kind)
    return NightShiftError(message)
