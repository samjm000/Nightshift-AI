"""Ready for tonight? Everything that could otherwise stop a night at 3am, checked while you're awake.

Each check answers ok, warn (the night can run, with a caveat) or fail (fix it first), and
names the fix the window offers. Nothing here asks for or reads a password or token: sign-in
state comes from each provider's own status command, and GitHub write access from a dry-run
push that changes nothing.
"""
import json
from contextlib import contextmanager
import os
import shutil
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

from . import detection, hardware, keepawake
from .config import ARCHITECT_LABELS, Config
from .errors import NightShiftError
from .git_manager import Git
from .github_auth import check_github_account
from .inference.lmstudio import list_models, model_details, test_model
from .managed_tools import find_github_cli
from .process import Runner, redact
from .providers.base import ArchitectRequest
from .providers.registry import architect_for
from .providers.codex_settings import credential_status, settings_info
from .test_runner import validate
from .executors.aider import CHARS_PER_TOKEN, file_budget, needed_tokens

MIN_FREE_GB = 2
# The last validation command that passed on the untouched project, and on which commit.
BASELINE = "validation-baseline.json"
# The most files one suggested split task covers, one step each.
MAX_SPLIT_FILES = 6


@dataclass
class Check:
    key: str
    label: str
    state: str  # ok, warn or fail
    detail: str
    fix: str = ""  # an action the window offers, e.g. github_sign_in or architect_sign_in:claude


def architect_signed_in(name: str, config: Config, runner: Runner, home: Path, cwd: Path) -> tuple[str, str]:
    """(state, detail) from the provider's own status command, without a model request."""
    settings = config.architect.for_provider(name)
    if not shutil.which(settings.executable):
        return "fail", f"{ARCHITECT_LABELS[name]} is not installed ({settings.executable} not found)."
    adapter = architect_for(name, config.architect, runner, home)
    adapter.check(cwd)
    if name == "claude":
        result = runner.run([settings.executable, "auth", "status"], cwd, 15)
        try:
            data = json.loads(result.stdout)
        except ValueError:
            data = {}
        if not (result.ok and data.get("loggedIn") is True):
            return "fail", "Claude Code is signed out."
        method = data.get("authMethod") or data.get("subscriptionType") or ""
        return "ok", "Signed in" + (f" ({method})" if isinstance(method, str) and method else "") + "."
    if name == "codex":
        info = settings_info(settings)
        if info["custom"]:
            configured, detail = credential_status(settings)
            if not configured:
                return "fail", detail
            # A provider-backed API key has no Codex login status. Prove auth and structured
            # output with the same tiny request used by the explicit live check.
            return live_check(name, config, home)
        result = runner.run([settings.executable, "login", "status"], cwd, 15, env=adapter.environment())
        if not result.ok:
            return "fail", "Codex is signed out."
        mode = "ChatGPT plan" if "chatgpt" in (result.stdout + result.stderr).lower() else "signed in"
        if "api key" in (result.stdout + result.stderr).lower():
            return "warn", "Codex uses an API key, which is billed per use, not your plan."
        return "ok", f"Signed in ({mode})."
    if name == "agy":
        adapter.check_permissions()
        from .providers.antigravity import settings_profile
        if settings_profile() == "planning":
            return "warn", ("Installed, planning only: it can't take over a step. Switch to the editing rules "
                            "in the setup guide to let it. Run the full check to confirm sign-in.")
    return "warn", "Installed. This tool has no sign-in status command; run the full check to be sure."


def live_check(name: str, config: Config, home: Path) -> tuple[str, str]:
    """One tiny synthetic planning request: proves sign-in, quota and any one-time OS permission prompt."""
    runner = Runner(monotonic() + 120)
    adapter = architect_for(name, config.architect, runner, home)
    started = monotonic()
    settings = config.architect.for_provider(name)
    custom_codex = name == "codex" and settings_info(settings)["custom"]
    adapter.last_tokens = None
    outcome, error = "success", None
    try:
        decision = adapter.decide(ArchitectRequest(
            "Plan to write a one-line greeting in hello.txt for a disposable demo. Return implement.", 1, [], {},
        ))
        if decision.status != "implement" or decision.plan is None:
            outcome, error = "failed", "protocol"
            result = ("fail", f"Answered without a plan: {decision.summary[:200]}")
        else:
            result = ("ok", f"Answered a test request in {monotonic() - started:.0f}s.")
    except Exception as exc:
        outcome, error = "failed", getattr(exc, "kind", "unexpected")
        raise
    finally:
        if custom_codex and (home / "experiment.json").is_file():
            record_probe_tokens(home, getattr(adapter, "last_tokens", None), outcome, error,
                                monotonic() - started)
    return result


def record_probe_tokens(home: Path, tokens: dict | None, outcome: str, error_kind: str | None,
                        seconds: float) -> None:
    """Keep experiment readiness usage separate from task planning and code writing."""
    path = home / "architect-overhead.json"
    try:
        records = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
        if not isinstance(records, list):
            records = []
        records.append({"phase": "readiness", "time": datetime.now(UTC).isoformat(timespec="milliseconds"),
                        "seconds": round(seconds, 3), "outcome": outcome, "error_kind": error_kind,
                        "tokens": tokens})
        temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
    except (OSError, ValueError):
        # A bookkeeping failure must not block the readiness check itself.
        return


# Architects with their own file editor, who can write a change rather than only plan it.
EDITING_ARCHITECTS = {"claude", "codex", "agy"}


def check(config: Config, home: Path, *, live: bool = False) -> list[Check]:
    checks: list[Check] = []
    runner = Runner()
    project = config.project
    real_architects = [name for name in config.architect.preferred() if name != "mock"]

    def add(key, label, state, detail, fix=""):
        checks.append(Check(key, label, state, redact(detail)[:600], fix))

    # Project and Git
    if not project.repository:
        add("project", "Project", "fail", "No project connected.", "connect_project")
    else:
        try:
            git = Git(runner, home)
            repo = git.repository(Path(project.repository), project.protected_branch)
            add("project", "Project", "ok", f"{repo.name}, starting from {project.source_ref or project.protected_branch}.")
            if config.execution.auto_commit:
                try:
                    git.run(repo, "var", "GIT_AUTHOR_IDENT")
                    add("git_identity", "Git name and email", "ok", "Set for commits.")
                except NightShiftError:
                    add("git_identity", "Git name and email", "fail",
                        "Commits need a name and email: git config --global user.name / user.email.")
        except NightShiftError as exc:
            add("project", "Project", "fail", str(exc), "connect_project")
    if (real_architects or config.executor.provider != "mock") and not config.validation.commands:
        add("validation", "Validation command", "fail",
            "Set the command that checks each change (for example pytest -q).", "validation")
    elif config.validation.commands:
        # The demo's check expects the demo's change, so only a real night tries it on the untouched project.
        state, detail = (baseline(config, home, runner) if config.executor.provider != "mock" and project.repository
                         else ("ok", " ".join(config.validation.commands[0])))
        add("validation", "Validation command", state, detail, "validation")

    # GitHub: signed in, and allowed to push, so the first push at 1am can't be the first time we find out.
    if config.execution.auto_push and project.repository:
        try:
            origin = Git(runner, home).run(Path(project.repository), "remote", "get-url", "origin").strip()
        except NightShiftError:
            origin = ""
        if "github.com" in origin:
            if find_github_cli(home) is None:
                add("github", "GitHub sign-in", "fail", "GitHub CLI is not installed.", "github_sign_in")
            else:
                try:
                    account = check_github_account(runner, home)
                    if account:
                        add("github", "GitHub sign-in", "ok", f"Signed in as @{account}.")
                    else:
                        add("github", "GitHub sign-in", "fail", "Signed out of GitHub.", "github_sign_in")
                except NightShiftError as exc:
                    add("github", "GitHub sign-in", "fail", str(exc), "github_sign_in")
        if origin:
            try:
                git = Git(runner, home)
                source = git.base(Path(project.repository), project.protected_branch)
                git.run(Path(project.repository), "push", "--dry-run", "--no-verify", "origin",
                        f"{source}:refs/heads/nightshift/ready-check-{uuid4().hex[:8]}")
                add("push", "Push access", "ok", "This account can push NightShift branches.")
            except NightShiftError as exc:
                add("push", "Push access", "fail", f"A test push was refused: {exc}", "github_sign_in")
        else:
            add("push", "Push access", "fail", "The project has no GitHub remote to push to.", "connect_project")
    elif project.repository:
        add("push", "Publishing", "warn", "Work stays on this computer: lights stop at amber, not green.",
            "publishing")

    # Architects, in order. One signed-out architect is skipped for the night, not a reason to stop.
    with TemporaryDirectory(prefix="nightshift-ready-") as directory:
        results = []
        for name in config.architect.preferred():
            if name == "mock":
                results.append((name, "ok", "Built-in, for the demo."))
                continue
            try:
                state, detail = architect_signed_in(name, config, runner, home, Path(directory))
                custom_codex = (name == "codex" and settings_info(config.architect.for_provider(name))["custom"])
                if live and state != "fail" and not custom_codex:
                    state, detail = live_check(name, config, home)
            except NightShiftError as exc:
                state, detail = "fail", str(exc)
            results.append((name, state, detail))
        usable = [name for name, state, _ in results if state != "fail"]
        for index, (name, state, detail) in enumerate(results):
            if state == "fail" and usable:
                state, detail = "warn", f"{detail} Skipped tonight; {ARCHITECT_LABELS[usable[0]]} leads instead."
            add(f"architect:{name}", f"{index + 1}. {ARCHITECT_LABELS[name]}", state, detail,
                "" if name == "mock" else f"architect_sign_in:{name}")
        if real_architects and not usable:
            add("architects", "Architects", "fail", "No architect is ready. Sign in to at least one.",
                "architect_sign_in")

    # Local model: reachable, offering the configured model, and answering a chat message.
    executor = config.executor
    if config.execution.max_attempts == 0 and executor.provider != "mock":
        add("model", "Local model", "ok", "Not used: architects only, so the architects write every change.")
        if real_architects and not any(name in EDITING_ARCHITECTS for name in config.architect.preferred()):
            add("editors", "Architects only", "fail",
                "Add Claude Code, Codex or Antigravity: an architect that can edit files.", "architect_sign_in")
    elif executor.provider == "aider":
        api_key = os.environ.get("NIGHTSHIFT_INFERENCE_API_KEY")
        try:
            if executor.model not in list_models(executor.base_url, api_key):
                raise NightShiftError(f"{executor.model} is not loaded on {executor.base_url}.", "inference")
            test_model(executor.base_url, executor.model, api_key)
            details = model_details(executor.base_url, executor.model, api_key)
            extra = ", ".join(str(value) for value in (details.get("quantization"),
                              details.get("context_window") and f"{details['context_window']:,} context") if value)
            add("model", "Local model", "ok", f"{executor.model} answered" + (f" ({extra})." if extra else "."))
            if project.repository and (window := details.get("context_window") or executor.context_window):
                if warning := context_warning(Path(project.repository), executor, int(window), runner, home):
                    add("context", "Model context", "warn", warning, "detect_model")
        except NightShiftError as exc:
            add("model", "Local model", "fail", str(exc), "detect_model")
        if executor.editor == "aider" and not shutil.which(executor.executable):
            add("aider", "Aider", "fail", "Aider is not installed: pipx install aider-chat.")
    elif real_architects:
        add("model", "Local model", "fail", "Choose a local model for a real night.", "detect_model")

    # The computer itself
    if keepawake.method():
        add("awake", "Stay awake", "ok", keepawake.describe())
    else:
        add("awake", "Stay awake", "warn", "NightShift can't stop this computer sleeping. Turn off sleep "
            "in your power settings for tonight.")
    free = shutil.disk_usage(home).free / 1024 ** 3
    add("disk", "Free space", "ok" if free >= MIN_FREE_GB else "fail", f"{free:.0f} GB free.")
    memory = hardware.total_memory()
    if memory:
        add("memory", "Memory", "ok", f"{memory / 1024 ** 3:.0f} GB installed.")
    hours = config.execution.max_runtime_minutes / 60
    takeover = config.execution.architect_takeover
    from .providers.antigravity import settings_profile
    can_edit = [name for name in config.architect.preferred() if name in {"claude", "codex", "mock"}
                or (name == "agy" and settings_profile() == "editing")]
    add("window", "Run window", "ok", f"Stops starting new work after {hours:g} hours. Each step gets "
        f"{config.execution.max_attempts} local attempts"
        + (f", then up to {takeover} by the architect." if takeover else "; architect takeover is off."))
    if takeover and real_architects and not [name for name in can_edit if name != "mock"]:
        add("takeover", "Architect takeover", "warn", "None of your architects can edit files, so a step the "
            "local model can't finish will fail. Antigravity and Grok only plan: add Claude Code or Codex "
            "to take over.", "architect_sign_in")
    return checks


def starting_point(config: Config, git: Git) -> str:
    project = config.project
    repo = Path(project.repository)
    return git.resolve_base(repo, project.source_ref) if project.source_ref else git.base(repo, project.protected_branch)


@contextmanager
def untouched_copy(git: Git, repo: Path, source: str):
    """A throwaway checkout of the project at its starting point, with its installed packages."""
    with TemporaryDirectory(prefix="nightshift-baseline-") as directory:
        root = Path(directory) / "project"
        git.run(repo, "worktree", "add", "--detach", "--", str(root), source)
        try:
            git.link_dependencies(repo, root)
            yield root
        finally:
            try:
                git.run(repo, "worktree", "remove", "--force", "--", str(root))
            except NightShiftError:
                git.run(repo, "worktree", "prune")


def remember(home: Path, source: str, commands: list[list[str]]) -> None:
    try:
        (home / BASELINE).write_text(json.dumps({"commit": source, "commands": commands}), encoding="utf-8")
    except OSError:
        pass


def failure(result, timeout: int) -> str:
    reason = f"timed out after {timeout}s" if result.timed_out else f"exit {result.returncode}"
    return f"{reason}: " + " ".join(f"{result.stderr}\n{result.stdout}".split())[-300:]


def baseline(config: Config, home: Path, runner: Runner) -> tuple[str, str]:
    """Run the validation command on the untouched project. If it already fails there, every
    attempt tonight fails however good the change is, so find out now. A pass is remembered
    for that commit and command, so checking again before the start is instant."""
    commands, timeout = config.validation.commands, config.validation.timeout_seconds
    shown = " ".join(commands[0])
    git = Git(runner, home)
    try:
        source = starting_point(config, git)
    except NightShiftError as exc:
        return "fail", f"{shown}: couldn't find the project's starting point ({exc})."
    try:
        if json.loads((home / BASELINE).read_text(encoding="utf-8")) == {"commit": source, "commands": commands}:
            return "ok", f"{shown} (passes on {source[:7]})."
    except (OSError, ValueError):
        pass
    try:
        with untouched_copy(git, Path(config.project.repository), source) as root:
            results = validate(runner, root, commands, timeout)
    except NightShiftError as exc:
        return "fail", f"{shown}: couldn't try it on the project ({exc}). Use Detect to find one that works."
    failed = next((result for result in results if not result.ok), None)
    if failed is None:
        remember(home, source, commands)
        return "ok", f"{shown} (passes on {source[:7]})."
    (home / BASELINE).unlink(missing_ok=True)
    return "fail", (f"Fails on the project before any change, so every task would fail. Use Detect, or "
                    f"change it to the command that runs this project's tests. {shown}: {failure(failed, timeout)}")


def detect(config: Config, home: Path, runner: Runner) -> dict:
    """Try each likely check on the untouched project and return the first that passes."""
    git = Git(runner, home)
    repo = Path(config.project.repository)
    source = starting_point(config, git)
    timeout = config.validation.timeout_seconds
    tried = []
    with untouched_copy(git, repo, source) as root:
        for candidate in detection.candidates(root, git.tracked(root), repo):
            try:
                results = validate(runner, root, [candidate.command], timeout)
            except NightShiftError as exc:
                tried.append({"label": candidate.label, "ok": False, "detail": str(exc)})
                continue
            if results[-1].ok:
                remember(home, source, [candidate.command])
                return {"found": True, "command": candidate.command, "label": candidate.label,
                        "kind": candidate.kind, "commit": source[:7], "tried": tried}
            tried.append({"label": candidate.label, "ok": False, "detail": failure(results[-1], timeout)})
    return {"found": False, "tried": tried}


def context_warning(repo: Path, executor, window: int, runner: Runner, home: Path) -> str:
    """A warning when the project's biggest source files won't fit in the local model's context.
    Servers cut an oversized prompt without saying so: the model then never sees the files."""
    from .attachments import CODE_TYPES
    try:
        names = Git(runner, home).tracked(repo)
    except NightShiftError:
        return ""
    sizes = []
    for name in names:
        path = repo / name
        if Path(name).suffix.lower() in CODE_TYPES and path.is_file() and not path.is_symlink():
            sizes.append((path.stat().st_size, name))
    if not sizes:
        return ""
    size, name = max(sizes)
    limit = file_budget(executor.args, window, executor.timeout_seconds)
    if size <= limit:
        return ""
    needed = needed_tokens(executor.args, size, 0)
    if needed > window:
        suggestion = next(value for value in (16_384, 32_768, 49_152, 65_536, 131_072, 262_144, needed)
                          if value >= needed)
        return (f"The model has {window:,} tokens of context, but editing {name} (about "
                f"{int(size / CHARS_PER_TOKEN):,} tokens) needs about {needed:,}. Plans that touch it will go "
                f"straight to the architect. Load the model with at least {suggestion:,} context in LM Studio, "
                f"or split the file.")
    return (f"{name} ({size // 1024} KB) is more than the model can rewrite in one "
            f"{executor.timeout_seconds // 60}-minute attempt (about {limit // 1024} KB), so plans that touch it "
            f"go to the architect. Splitting large files (the suggested first task) fixes this.")


SPLIT_TASK = "Split the largest files into smaller, focused files the local model can work on"


def split_suggestion(config: Config, home: Path, runner: Runner) -> dict | None:
    """A first task for a project whose biggest source files crowd the local model out: split
    them, one step each. A file over half of what one plan can hand the model leaves too little
    room for the other files a change usually touches."""
    executor = config.executor
    if executor.provider != "aider" or not config.project.repository:
        return None
    details = model_details(executor.base_url, executor.model, os.environ.get("NIGHTSHIFT_INFERENCE_API_KEY"))
    window = details.get("context_window") or executor.context_window
    if not isinstance(window, int) or window <= 0:
        return None
    from .attachments import CODE_TYPES
    limit = file_budget(executor.args, window, executor.timeout_seconds)
    target = limit // 2
    repo = Path(config.project.repository)
    try:
        names = Git(runner, home).tracked(repo)
    except NightShiftError:
        return None
    large = []
    for name in names:
        path = repo / name
        if Path(name).suffix.lower() in CODE_TYPES and path.is_file() and not path.is_symlink():
            if (size := path.stat().st_size) > target:
                large.append((size, name))
    if not large:
        return None
    large.sort(reverse=True)
    files = [{"name": name, "kb": round(size / 1024)} for size, name in large[:MAX_SPLIT_FILES]]
    target_kb = max(1, target // 1024)
    steps = [f"Split {item['name']} ({item['kb']} KB) into smaller, focused files of under {target_kb} KB each, "
             f"without changing what the program does. Move whole functions or sections into new files, keep "
             f"every existing name, signal and path working from the old file so nothing else has to change, "
             f"and keep every existing test passing." for item in files]
    return {"description": SPLIT_TASK, "steps": steps, "files": files, "model": executor.model,
            "context": window, "target_kb": target_kb}


def blocking(checks: list[Check]) -> list[Check]:
    return [item for item in checks if item.state == "fail"]


def unready_architects(checks: list[Check]) -> set[str]:
    return {item.key.split(":", 1)[1] for item in checks
            if item.key.startswith("architect:") and item.state in {"fail", "warn"}
            and "Skipped tonight" in item.detail}


def as_json(checks: list[Check]) -> str:
    return json.dumps([asdict(item) for item in checks])
