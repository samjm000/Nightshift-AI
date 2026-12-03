"""The bridge between the NightShift window and the engine.

Every method is called from the page's JavaScript and returns plain JSON-able data.
Changes go through the same CLI commands as the terminal, in a child process, so a
run keeps going if the window closes. pywebview calls each method on its own thread.
"""
import json
import shlex
import subprocess
import threading
from datetime import date
from pathlib import Path

from ..briefs import MAX_BRIEF_BYTES, branch_label, night_branch, validate_brief
from ..cli import report_directory
from ..config import ARCHITECT_LABELS, load
from ..database import Database
from ..errors import NightShiftError
from ..github_auth import DEVICE_URL, GitHubDeviceLogin, open_device_page, open_github_page, require_github_cli
from ..launching import worker_command
from ..login import architect_login, open_login_terminal
from ..process import redact
from ..reporting import render_ledger, render_overnight
from ..tasks import ACTIVE, State

NOTE_SUFFIXES = {".txt", ".md", ".markdown"}


def source_label(ref: str) -> str:
    if ref.startswith("refs/heads/"):
        return ref.removeprefix("refs/heads/") + " (local)"
    return ref.removeprefix("refs/remotes/")


def note_title(name: str, content: str) -> str:
    for line in content.splitlines():
        if line.startswith("# "):
            return line[2:].strip() or Path(name).stem
        if line.strip():
            break
    return Path(name).stem.replace("-", " ").replace("_", " ")


class Api:
    def __init__(self, home: Path):
        self.home = home
        self.personal_home = home
        self.window = None  # set by launch(); used only for native file dialogs
        self.lock = threading.Lock()
        self.busy = ""
        self.run_started = None
        self.last_run = None
        self.login = None

    # ---- workspace and state -------------------------------------------------------

    @property
    def db(self) -> Database:
        return Database(self.home / "queue.sqlite3")

    @property
    def config_path(self) -> Path:
        return self.home / "config.yaml"

    def handover_path(self) -> Path | None:
        try:
            return report_directory(self.home, load(self.config_path)) / "handover.md"
        except (NightShiftError, OSError):
            return None

    def state(self, selected: str = "") -> dict:
        """Everything the window shows, read fresh; the page polls this about once a second."""
        config = load(self.config_path)
        project = config.project
        demo = self.home != self.personal_home
        source = project.source_ref or (f"refs/heads/{project.protected_branch}" if project.repository else "")
        name = ""
        if project.repository:
            path = Path(project.repository)
            projects = self.home / "projects"
            slug = (path.relative_to(projects).as_posix()
                    if path.is_relative_to(projects) and len(path.relative_to(projects).parts) == 2 else "")
            name = "Demo project" if demo else slug or path.name
        tasks = self.db.list() if self.db.path.is_file() else []
        rows = [{
            "id": task.id, "title": redact(task.description.splitlines()[0]), "status": task.status.value,
            "branch": task.branch, "commit": (task.commit_sha or "")[:7],
            "steps": len(task.report.get("steps", [])),
            "done": sum(bool(step.get("completed_at")) for step in task.report.get("steps", [])),
        } for task in tasks]
        chosen = next((task for task in tasks if task.id == selected), None)
        if chosen is None and tasks:
            chosen = next((task for task in tasks if task.status in ACTIVE), None) or tasks[-1]
        handover = self.handover_path()
        handover_info = None
        if handover and handover.is_file() and not handover.is_symlink():
            handover_info = {"content": handover.read_text(encoding="utf-8", errors="replace")[:64_000],
                             "updated": handover.stat().st_mtime}
        return {
            "demo": demo,
            "project": {"connected": bool(project.repository), "name": name,
                        "source": source_label(source) if source else "", "source_ref": source,
                        "validation": shlex.join(config.validation.commands[0])
                        if len(config.validation.commands) == 1 else ""},
            "architects": [{"key": key, "label": ARCHITECT_LABELS[key]} for key in config.architect.preferred()],
            "available_architects": [{"key": key, "label": label} for key, label in ARCHITECT_LABELS.items()
                                     if key != "mock" and key not in config.architect.preferred()],
            "local": {"endpoint": config.executor.base_url,
                      "model": config.executor.model if config.executor.provider == "aider" else "",
                      "provider": config.executor.provider},
            "default_branch": date.today().isoformat(),
            "publishing": ("pull-request" if config.execution.pull_request
                           else "push" if config.execution.auto_push else "off"),
            "tasks": rows,
            "selected": None if chosen is None else {
                "id": chosen.id, "status": chosen.status.value, "ledger": render_ledger(chosen),
                "can_retry": chosen.status in {State.BLOCKED, State.INTERRUPTED} and not chosen.checkpoint,
            },
            "log": render_overnight(self.home, self.db.recent()) if tasks else "",
            "handover": handover_info,
            "busy": self.busy,
            "running": bool(self.run_started),
            "last_run": self.last_run,
        }

    # ---- running CLI commands ---------------------------------------------------------

    def command(self, args: list[str], label: str) -> dict:
        """Run one NightShift CLI command and wait for it; only one runs at a time."""
        if not self.lock.acquire(blocking=False):
            return {"ok": False, "message": f"Wait for “{self.busy}” to finish."}
        self.busy = label
        try:
            command, environment = worker_command(self.home, args)
            result = subprocess.run(command, env=environment, stdin=subprocess.DEVNULL, capture_output=True,
                                    start_new_session=True)
            output = (result.stdout + result.stderr).decode(errors="replace").strip()[-300_000:]
            if result.returncode:
                return {"ok": False, "message": redact(output[-1400:]) or f"Command exited with {result.returncode}."}
            return {"ok": True, "message": redact(output)}
        except OSError as exc:
            return {"ok": False, "message": redact(str(exc))}
        finally:
            self.busy = ""
            self.lock.release()

    def start_night(self, branch_name: str = "", only_next: bool = False) -> dict:
        try:
            label = branch_label(branch_name)
        except NightShiftError as exc:
            return {"ok": False, "message": str(exc)}
        if self.busy:
            return {"ok": False, "message": f"Wait for “{self.busy}” to finish."}
        args = ["run", "--once" if only_next else "--overnight"]
        if label:
            args += ["--branch-name", label]
        branch = night_branch(label)

        def work():
            self.run_started = date.today().isoformat()
            try:
                self.last_run = self.command(args, "Running the next task" if only_next else "NightShift running")
            finally:
                self.run_started = None

        threading.Thread(target=work, daemon=True).start()
        return {"ok": True, "message": f"Working on {branch}."}

    # ---- project ---------------------------------------------------------------------

    def inspect_github(self, repository: str) -> dict:
        if not repository.strip():
            return {"ok": False, "message": "Enter a GitHub repository URL or owner/repository."}
        self.leave_demo()
        return self.inspected(self.command(["project", "inspect", "--", repository.strip()], "Loading branches"))

    def inspect_local(self) -> dict:
        folder = self.choose(folder=True)
        if not folder:
            return {"ok": False, "cancelled": True, "message": ""}
        self.leave_demo()
        return self.inspected(self.command(["project", "inspect", "--local", "--", folder], "Loading branches"))

    @staticmethod
    def inspected(result: dict) -> dict:
        if not result["ok"]:
            return result
        found = json.loads(result["message"])
        refs = sorted(found["branches"], key=lambda ref: ref.startswith("refs/heads/"))
        default = f"refs/remotes/origin/{found['protected_branch']}"
        if default not in refs:
            default = f"refs/heads/{found['protected_branch']}"
        return {"ok": True, "repository": found["repository"], "protected_branch": found["protected_branch"],
                "branches": [{"ref": ref, "label": source_label(ref)} for ref in refs],
                "selected": found["source_ref"] if found["source_ref"] in refs else default}

    def connect_project(self, repository: str, protected_branch: str, source_ref: str, validation: str) -> dict:
        config = load(self.config_path)
        before = shlex.join(config.validation.commands[0]) if len(config.validation.commands) == 1 else ""
        options = [f"--test={validation.strip()}"] if validation.strip() != before else []
        return self.command(["project", "add", "--protected-branch", protected_branch, "--source-ref", source_ref,
                             *options, "--", repository], "Connecting project")

    def github_sign_in(self) -> dict:
        try:
            require_github_cli(self.home)
        except NightShiftError:
            return {"ok": True, "needs_install": True, "message": ""}
        checked = self.command(["project", "github-auth"], "Checking GitHub sign-in")
        if not checked["ok"]:
            return checked
        if account := json.loads(checked["message"])["account"]:
            return {"ok": True, "account": account, "message": f"Signed in as @{account}."}
        try:
            self.cancel_github_sign_in()
            self.login = GitHubDeviceLogin(self.home)
        except NightShiftError as exc:
            return {"ok": False, "message": str(exc)}
        return {"ok": True, "pending": True, "message": "Requesting a one-time code from GitHub…"}

    def github_sign_in_status(self) -> dict:
        login = self.login
        if login is None:
            return {"pending": False}
        try:
            status = login.poll()
        except (NightShiftError, OSError) as exc:
            self.login = None
            return {"pending": False, "ok": False, "message": str(exc)}
        if status is None:
            return {"pending": True, "code": login.code, "url": DEVICE_URL}
        self.login = None
        if status:
            return {"pending": False, "ok": False, "message": f"GitHub sign-in failed. {login.error_detail()}"}
        return self.github_sign_in()

    def cancel_github_sign_in(self) -> None:
        if self.login is not None:
            login, self.login = self.login, None
            login.cancel()

    def set_publishing(self, mode: str) -> dict:
        return self.command(["project", "publishing", mode], "Saving")

    def open_link(self, url: str) -> bool:
        try:
            return open_github_page(url)
        except (ValueError, OSError):
            return False

    def install_github_cli(self) -> dict:
        return self.command(["project", "github-install"], "Downloading and verifying GitHub CLI")

    def open_github_device_page(self) -> bool:
        try:
            return open_device_page()
        except OSError:
            return False

    # ---- tasks -----------------------------------------------------------------------

    def add_task(self, description: str) -> dict:
        if not description.strip():
            return {"ok": False, "message": "Describe the task first."}
        return self.with_source(["task", "add", "--", description.strip()], "Adding task")

    def add_note(self, filename: str, content: str) -> dict:
        """A note dropped on, or picked in, the window. Its checklist becomes the task's steps."""
        if Path(filename).suffix.lower() not in NOTE_SUFFIXES:
            return {"ok": False, "message": "Drop a Markdown (.md) or text (.txt) note."}
        try:
            if len(content.encode("utf-8")) > MAX_BRIEF_BYTES:
                raise NightShiftError("Task notes must be 24 KB or smaller.")
            note = validate_brief(content.lstrip("﻿"))
        except (NightShiftError, UnicodeError) as exc:
            return {"ok": False, "message": str(exc)}
        if not note:
            return {"ok": False, "message": "That note is empty."}
        title = note_title(filename, note)
        result = self.with_source(["task", "add", f"--brief={note}", "--", title], "Importing note")
        if result["ok"]:
            result["message"] = f"Queued “{title}”."
        return result

    def with_source(self, args: list[str], label: str) -> dict:
        project = load(self.config_path).project
        if not project.repository:
            return {"ok": False, "message": "Connect a project first, or try the demo."}
        if project.source_ref:
            args = [*args[:2], "--base-ref", project.source_ref, *args[2:]]
        result = self.command(args, label)
        if result["ok"]:
            result["task_id"] = result["message"].splitlines()[-1].strip()
        return result

    def retry_task(self, task_id: str) -> dict:
        return self.command(["task", "retry", task_id], "Requeueing task")

    # ---- architects and local model --------------------------------------------------

    def save_architects(self, keys: list[str]) -> dict:
        return self.command(["architect", "queue", *(keys or ["mock"])], "Saving architect order")

    def check_architect(self, key: str) -> dict:
        return self.command(["architect", "check", key], f"Testing {ARCHITECT_LABELS.get(key, key)}")

    def architect_sign_in(self, key: str) -> dict:
        try:
            provider = load(self.config_path).architect.for_provider(key)
            command = shlex.join(architect_login(provider, self.home))
            opened = open_login_terminal(command)
        except (NightShiftError, OSError) as exc:
            return {"ok": False, "message": str(exc)}
        return {"ok": True, "command": command, "opened": opened,
                "message": "Finish signing in in the terminal that opened." if opened
                else "Run this command in a terminal to sign in."}

    def detect_model(self, endpoint: str) -> dict:
        if not endpoint.strip():
            return {"ok": False, "message": "Enter the LM Studio address."}
        result = self.command(["local", "detect", f"--url={endpoint.strip()}"], "Testing LM Studio")
        if result["ok"]:
            result["model"] = json.loads(result["message"])["model"]
            result["message"] = f"Connected to {result['model']}."
        return result

    # ---- demo ------------------------------------------------------------------------

    def start_demo(self) -> dict:
        result = self.command(["demo"], "Preparing the demo")
        if result["ok"]:
            demo = json.loads(result["message"])
            self.home = Path(demo["home"])
            result.update(task_id=demo["task_id"], message="Demo ready. Start NightShift to watch it work.")
        return result

    def leave_demo(self) -> dict:
        if self.busy:
            return {"ok": False, "message": f"Wait for “{self.busy}” to finish."}
        self.home = self.personal_home
        return {"ok": True, "message": "Back in your workspace."}

    # ---- native dialogs ----------------------------------------------------------------

    def choose(self, *, folder: bool = False) -> str:
        if self.window is None:
            return ""
        import webview
        kind = webview.FileDialog.FOLDER if folder else webview.FileDialog.OPEN
        picked = self.window.create_file_dialog(kind, directory=str(Path.home()))
        return picked[0] if picked else ""
