"""The bridge between the NightShift window and the engine.

Every method is called from the page's JavaScript and returns plain JSON-able data.
Changes go through the same CLI commands as the terminal, in a child process, so a
run keeps going if the window closes. pywebview calls each method on its own thread.
"""
import base64
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import webbrowser
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import quote

from ..briefs import MAX_BRIEF_BYTES, branch_label, night_branch, validate_brief
from ..cli import report_directory
from ..config import ARCHITECT_LABELS, load
from ..database import Database
from .. import attachments
from ..errors import NightShiftError
from ..github_auth import DEVICE_URL, GitHubDeviceLogin, open_device_page, open_github_page, require_github_cli
from ..launching import worker_command
from .. import live
from .. import review as review_module
from ..login import architect_login, open_login_terminal
from ..process import own_group, redact
from ..scheduler import current_night, stop_night as stop_recorded_night
from .. import keepawake, morning
from ..metrics import BADGES, offload
from ..reporting import LIGHTS, render_ledger, render_overnight, step_lights, task_light
from ..tasks import ACTIVE, UNFINISHED, State

NOTE_SUFFIXES = {".txt", ".md", ".markdown"}
CAPTION = "My computer worked while I slept. Powered by Night Shift AI — a Doctors that Code project."
# Sharing opens the site's own compose page with the text filled in; the user posts it themselves.
SHARE_URLS = {
    "x": "https://x.com/intent/post?text={text}",
    "bluesky": "https://bsky.app/intent/compose?text={text}",
    "reddit": "https://www.reddit.com/submit?type=TEXT&title={title}&text={text}",
    "linkedin": "https://www.linkedin.com/feed/?shareActive=true&text={text}",
}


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



LIST_MARKER = re.compile(r"^\s*(?:[-*+•]|\d+[.)]|\[[ xX]?\])\s*(?:\[[ xX]?\]\s*)?")


def task_lines(text: str) -> list[str]:
    """Each non-empty line of a pasted list, without its bullet, number or checkbox."""
    lines = (LIST_MARKER.sub("", line).strip() for line in text.splitlines())
    # Headings ("# Tonight", "Bugs:") label the list; they aren't tasks.
    return [line[:500] for line in lines if line and not line.startswith("#") and not line.endswith(":")]

# pywebview allows only letters, digits and spaces before the pattern list.
ATTACHMENT_FILTER = f"Pictures videos text and zips ({';'.join(f'*{suffix}' for suffix in attachments.ACCEPTED)})"


def architect_label(config, key: str) -> str:
    """The architect's name, showing ELM (and its model) when Codex is routed through it."""
    if key == "codex":
        from ..providers.codex_settings import provider_label
        if custom := provider_label(config.architect.for_provider("codex")):
            return f"OpenAI Codex ({custom})"
    return ARCHITECT_LABELS.get(key, key)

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
        self.process = None
        self.stopping = False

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
        cutoff = self.db.list_cutoff()
        pushing = config.execution.auto_push
        night = None if self.process else current_night(self.home)
        running = bool(self.run_started or night)
        if not running:
            self.stopping = False
        rows = [{
            "id": task.id, "title": redact(task.description.splitlines()[0]), "status": task.status.value,
            "branch": task.branch, "commit": (task.commit_sha or "")[:7],
            "steps": len(task.report.get("steps", [])),
            "done": sum(bool(step.get("completed_at")) for step in task.report.get("steps", [])),
            "light": (light := task_light(task, pushing)), "light_label": LIGHTS[light],
            "editable": self.db.editable(task),
            "earlier": task.earlier(cutoff),
            "attachments": len(task.report.get("attachments", [])),
            "step_lights": [{**step, "description": redact(step["description"]), "label": LIGHTS[step["light"]]}
                            for step in step_lights(task, pushing)],
        } for task in tasks]
        chosen = next((task for task in tasks if task.id == selected), None)
        listed = [task for task in tasks if not task.earlier(cutoff)]
        if chosen is None and listed:
            chosen = next((task for task in listed if task.status in ACTIVE), None) or listed[-1]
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
            "architects": [{"key": key, "label": architect_label(config, key)} for key in config.architect.preferred()],
            "available_architects": [{"key": key, "label": label} for key, label in ARCHITECT_LABELS.items()
                                     if key != "mock" and key not in config.architect.preferred()]
            + ([{"key": "elm", "label": "ELM, University of Edinburgh (through Codex)"}]
               if "codex" not in config.architect.preferred() else []),
            "local": {"endpoint": config.executor.base_url,
                      "model": config.executor.model if config.executor.provider == "aider" else "",
                      "provider": config.executor.provider},
            "default_branch": night_branch().removeprefix("nightshift/"),
            "custom_frame": sys.platform.startswith("linux"),
            "retries": {"attempts": config.execution.max_attempts, "takeover": config.execution.architect_takeover,
                        "rotate": config.execution.rotate_writers, "night_plan": config.execution.night_plan,
                        "night_review": config.execution.night_review},
            "review": review_module.latest(self.db) if self.db.path.is_file() else None,
            "finale": None if running else self.finale(),
            "publishing": ("pull-request" if config.execution.pull_request
                           else "push" if config.execution.auto_push else "off"),
            "tasks": rows,
            "selected": None if chosen is None else {
                "id": chosen.id, "status": chosen.status.value, "ledger": render_ledger(chosen),
                "can_retry": chosen.status in {*UNFINISHED, State.BACKLOG, State.WRITTEN_OFF} and not chosen.checkpoint,
                "can_backlog": chosen.status in {*UNFINISHED, State.PENDING, State.WRITTEN_OFF} and not chosen.checkpoint,
                "can_write_off": chosen.status in {*UNFINISHED, State.PENDING, State.BACKLOG} and not chosen.checkpoint,
            },
            "log": render_overnight(self.home, self.db.recent()) if tasks else "",
            "handover": handover_info,
            "busy": self.busy,
            "running": running,
            "night_elsewhere": bool(night),
            "stopping": self.stopping,
            "last_run": self.last_run,
            "dashboard": live.dashboard(tasks, config, running),
            "lights": LIGHTS,
            "keep_awake": keepawake.describe(),
        }

    # ---- running CLI commands ---------------------------------------------------------

    def command(self, args: list[str], label: str) -> dict:
        """Run one NightShift CLI command and wait for it; only one runs at a time."""
        if not self.lock.acquire(blocking=False):
            return {"ok": False, "message": f"Wait for “{self.busy}” to finish."}
        self.busy = label
        try:
            command, environment = worker_command(self.home, args)
            process = subprocess.Popen(command, env=environment, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, **own_group())
            if args and args[0] == "run":
                self.process = process
            stdout, stderr = process.communicate()
            output = (stdout + stderr).decode(errors="replace").strip()[-300_000:]
            if process.returncode:
                return {"ok": False, "message": redact(output[-1400:]) or f"Command exited with {process.returncode}.",
                        "output": redact(stdout.decode(errors="replace"))}
            return {"ok": True, "message": redact(output), "output": redact(stdout.decode(errors="replace"))}
        except OSError as exc:
            return {"ok": False, "message": redact(str(exc))}
        finally:
            self.process = None
            self.busy = ""
            self.lock.release()

    def stop_night(self) -> dict:
        """Stop safely: the current step is marked interrupted, reports are written, and Retry resumes it."""
        process = self.process
        if process is None or process.poll() is not None:
            # A night started from the terminal: stop it through its recorded process.
            try:
                stop_recorded_night(self.home)
            except NightShiftError as exc:
                return {"ok": False, "message": "Nothing is running." if exc.kind == "configuration" else str(exc)}
            self.stopping = True
            return {"ok": True, "message": "Stopping after saving progress…"}
        self.stopping = True
        try:
            if sys.platform == "win32":
                process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(process.pid, signal.SIGINT)
        except (OSError, ProcessLookupError) as exc:
            self.stopping = False
            return {"ok": False, "message": str(exc)}
        return {"ok": True, "message": "Stopping after saving progress…"}

    def start_night(self, branch_name: str = "", only_next: bool = False) -> dict:
        try:
            label = branch_label(branch_name)
        except NightShiftError as exc:
            return {"ok": False, "message": str(exc)}
        if self.busy:
            return {"ok": False, "message": f"Wait for “{self.busy}” to finish."}
        if current_night(self.home):
            return {"ok": False, "message": "A night is already running (started from the terminal)."}
        args = ["run", "--once" if only_next else "--overnight"]
        if label:
            args += ["--branch-name", label]
        branch = night_branch(label)

        def work():
            self.run_started = date.today().isoformat()
            try:
                self.last_run = self.command(args, "Running the next task" if only_next else "NightShift running")
                if self.stopping:
                    self.last_run = {"ok": True, "message": "Stopped. Progress is saved; Retry carries on."}
            finally:
                self.run_started = None
                self.stopping = False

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

    def github_repositories(self) -> dict:
        """The connect dialog's account and repository list; empty when signed out, never an error.
        Checking the account never starts a sign-in."""
        try:
            require_github_cli(self.home)
        except NightShiftError:
            return {"ok": True, "account": None, "repositories": []}
        checked = self.command(["project", "github-auth"], "Checking GitHub sign-in")
        if not checked["ok"]:
            # Busy with another command, or GitHub unreachable: the dialog retries.
            return {"ok": False, "account": None, "repositories": [], "message": checked["message"]}
        try:
            account = json.loads(checked["message"])["account"]
        except (ValueError, KeyError):
            account = None
        if not account:
            return {"ok": True, "account": None, "repositories": []}
        result = self.command(["project", "github-repos"], "Loading your repositories")
        try:
            return {"ok": True, "account": account,
                    "repositories": json.loads(result["message"]) if result["ok"] else []}
        except ValueError:
            return {"ok": True, "account": account, "repositories": []}

    def set_rotation(self, rotate: bool) -> dict:
        return self.command(["retries", f"--rotate={'on' if rotate else 'off'}"], "Saving")

    def set_night_review(self, enabled: bool) -> dict:
        return self.command(["review", f"--set={'auto' if enabled else 'off'}"], "Saving")

    def add_review_task(self, number: int) -> dict:
        if type(number) is not int or number < 1:
            return {"ok": False, "message": "Unknown finding."}
        return self.command(["review", "--add", str(number)], "Adding the task")

    def review_report(self, number: int) -> dict:
        result = review_module.latest(self.db)
        if not result or type(number) is not int or not 1 <= number <= len(result["findings"]):
            return {"ok": False, "message": "Unknown finding."}
        return {"ok": True, "report": review_module.report(result, number)}

    def set_night_plan(self, enabled: bool) -> dict:
        return self.command(["plan", f"--set={'auto' if enabled else 'off'}"], "Saving")

    def set_retries(self, attempts: int, takeover: int) -> dict:
        try:
            attempts, takeover = int(attempts), int(takeover)
        except (TypeError, ValueError):
            return {"ok": False, "message": "Enter whole numbers."}
        return self.command(["retries", f"--attempts={attempts}", f"--takeover={takeover}"], "Saving")

    def set_publishing(self, mode: str) -> dict:
        return self.command(["project", "publishing", mode], "Saving")

    def set_validation(self, command: str) -> dict:
        return self.command(["project", "validation", "--", command], "Saving validation")

    def suggestion(self, add: bool = False) -> dict:
        """A first task that would help the local model with this project, if there is one."""
        if self.process is not None or self.run_started:
            return {"ok": True, "suggestion": None}
        result = self.command(["task", "suggest", *(["--add"] if add else [])],
                              "Queueing the suggested task" if add else "Looking at the project")
        lines = result.get("output", "").strip().splitlines()
        try:
            suggestion = json.loads(lines[-1])
        except (IndexError, ValueError):
            return {"ok": False, "message": result["message"], "suggestion": None}
        return {"ok": True, "suggestion": suggestion, "task_id": (suggestion or {}).get("task_id", "")}

    def detect_validation(self) -> dict:
        """Find and save a check that passes on the untouched project."""
        result = self.command(["project", "detect-validation", "--save"], "Finding how to check this project")
        lines = result.get("output", "").strip().splitlines()
        try:
            found = json.loads(lines[-1])
        except (IndexError, ValueError):
            return {"ok": False, "message": result["message"]}
        tried = "; ".join(f"{item['label']} ({item['detail'][:120]})" for item in found["tried"])
        if not found["found"]:
            return {"ok": False, "message": "No check passed on this project"
                    + (f". Tried: {tried}" if tried else ": no tests or build files found")
                    + ". Enter the command that runs its tests."}
        message = f"Found {found['label']}: {shlex.join(found['command'])} passes on {found['commit']}."
        if found["kind"] == "build":
            message += " It catches broken code but not wrong behaviour; tests give the night a stronger check."
        return {"ok": True, "message": message, "command": shlex.join(found["command"])}

    def window_action(self, action: str) -> None:
        if self.window is not None and action in {"minimize", "maximize", "restore", "destroy"}:
            getattr(self.window, action)()

    def resize_window(self, width: int, height: int) -> None:
        if self.window is not None:
            self.window.resize(max(900, width), max(640, height))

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

    def add_task(self, description: str, files: list[str] | None = None) -> dict:
        """files: paths picked with choose_attachments, copied into the task when it's added."""
        if not description.strip():
            return {"ok": False, "message": "Describe the task first."}
        attach = [f"--attach={path}" for path in files or []]
        return self.with_source(["task", "add", *attach, "--", description.strip()],
                                "Adding task" + (" and attachments" if attach else ""))

    def choose_attachments(self) -> dict:
        """The file picker for task attachments. Nothing is copied until the task is added or saved."""
        if self.window is None:
            return {"ok": False, "message": "No window to open the file picker in."}
        import webview
        try:
            picked = self.window.create_file_dialog(webview.FileDialog.OPEN, directory=str(Path.home()),
                                                    allow_multiple=True, file_types=(ATTACHMENT_FILTER,))
        except Exception as exc:  # The dialog is the window toolkit's; say what went wrong rather than nothing.
            return {"ok": False, "files": [], "message": f"Couldn't open the file picker: {exc}"}
        files, problems = [], []
        for path in picked or []:
            try:
                files.append({"path": path, "name": Path(path).name, "kind": attachments.kind_of(path)})
            except NightShiftError as exc:
                problems.append(str(exc))
        return {"ok": True, "files": files, "message": " ".join(problems)}

    def attach_files(self, task_id: str, files: list[str]) -> dict:
        if not files:
            return {"ok": True, "message": ""}
        return self.command(["task", "attach", "--", task_id, *files], "Attaching files")

    def detach_file(self, task_id: str, name: str) -> dict:
        return self.command(["task", "detach", "--", task_id, name], "Removing attachment")

    def add_note(self, filename: str, content: str) -> dict:
        """A note dropped on, or picked in, the window. Its checklist becomes the task's steps."""
        if Path(filename).suffix.lower() not in NOTE_SUFFIXES:
            if Path(filename).suffix.lower() in {*attachments.IMAGE_TYPES, *attachments.VIDEO_TYPES,
                                                 *attachments.ARCHIVE_TYPES}:
                return {"ok": False, "message": "To give a task pictures, videos or a zip, use the paperclip "
                                                "next to Add. This upload is for task notes."}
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
        return self.command(["task", "retry", task_id], "Sending to the next night")

    def backlog_task(self, task_id: str) -> dict:
        return self.command(["task", "backlog", task_id], "Moving to the backlog")

    def write_off_task(self, task_id: str) -> dict:
        return self.command(["task", "writeoff", task_id], "Writing off")

    # ---- architects and local model --------------------------------------------------

    def elm_options(self) -> dict:
        """Whether the ELM key is in the Keychain, and ELM's chat models grouped by family."""
        from ..providers import elm
        from ..providers.codex_settings import ELM_DEFAULT_MODEL
        if not elm.key_stored():
            return {"ok": True, "key_stored": False, "groups": [], "default": ELM_DEFAULT_MODEL,
                    "message": "No ELM key in your login Keychain yet: store it in step 2."}
        try:
            groups = elm.group_models(elm.list_models())
        except RuntimeError as exc:
            return {"ok": True, "key_stored": True, "groups": [], "default": ELM_DEFAULT_MODEL,
                    "message": redact(str(exc))}
        return {"ok": True, "key_stored": True, "groups": groups, "default": ELM_DEFAULT_MODEL, "message": ""}

    def set_codex_route(self, route: str, model: str = "") -> dict:
        """Point OpenAI Codex at ELM ('elm', with a model ID) or back at the user's own sign-in ('plan')."""
        if route == "elm":
            return self.command(["architect", "elm", f"--model={model.strip()}"], "Connecting ELM")
        if route == "plan":
            return self.command(["architect", "elm", "--off"], "Using your Codex sign-in")
        return {"ok": False, "message": "Unknown Codex route."}

    def save_architects(self, keys: list[str]) -> dict:
        return self.command(["architect", "queue", *(keys or ["mock"])], "Saving architect order")

    def check_architect(self, key: str) -> dict:
        return self.command(["architect", "check", key], f"Testing {ARCHITECT_LABELS.get(key, key)}")

    def antigravity_rules(self, profile: str = "") -> dict:
        """With no profile, which NightShift rule set Antigravity has ('' for none); otherwise add
        that set to Antigravity's settings."""
        from ..providers import antigravity
        if not profile:
            return {"ok": True, "profile": antigravity.settings_profile()}
        try:
            result = antigravity.apply_rules(profile)
        except (NightShiftError, ValueError, OSError) as exc:
            return {"ok": False, "message": str(exc)}
        return {"ok": True, "profile": result,
                "message": "Rules added. Now select Test and add."}

    def architect_sign_in(self, key: str) -> dict:
        format_command = subprocess.list2cmdline if sys.platform == "win32" else shlex.join
        if key == "elm":
            from ..providers.codex_settings import ELM_KEY_COMMAND
            opened = sys.platform == "darwin" and open_login_terminal(ELM_KEY_COMMAND)
            return {"ok": True, "command": ELM_KEY_COMMAND, "opened": opened,
                    "message": ("Paste your ELM API key into the terminal that opened; it is stored in your "
                                "login Keychain, never in NightShift." if opened else
                                "Run this command in a terminal and paste your ELM API key when asked.")}
        try:
            provider = load(self.config_path).architect.for_provider(key)
            args = architect_login(provider, self.home)
            executable = shutil.which(provider.executable)
            if not executable:
                return {"ok": False, "message": f"Install {ARCHITECT_LABELS[key]} in this environment first.",
                        "command": format_command(args)}
            args[2 if key == "grok" else 0] = str(Path(executable).absolute())
            command = format_command(args)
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

    def find_model(self) -> dict:
        """Look for LM Studio and Ollama on their usual ports, then test the loaded model."""
        from ..inference.lmstudio import discover
        found = discover(os.environ.get("NIGHTSHIFT_INFERENCE_API_KEY"))
        if not found:
            return {"ok": False, "message": "No LM Studio (port 1234) or Ollama (port 11434) server answered. "
                                            "Start one and load a model, or enter its address."}
        last = {}
        for url in found:
            last = self.detect_model(url)
            if last["ok"]:
                last["endpoint"] = url
                return last
        return last

    # ---- readiness ---------------------------------------------------------------------

    def ready(self, live: bool = False) -> dict:
        """Everything tonight needs, checked now. live sends each architect one tiny request."""
        result = self.command(["ready", "--json", *(["--live"] if live else [])],
                              "Checking everything" if live else "Checking tonight's setup")
        # The check exits non-zero when something needs fixing; its JSON is on stdout either way.
        lines = result.get("output", "").strip().splitlines()
        try:
            checks = json.loads(lines[-1]) if lines else None
        except ValueError:
            checks = None
        if not isinstance(checks, list):
            return {"ok": False, "message": result["message"]}
        return {"ok": True, "ready": not any(item["state"] == "fail" for item in checks), "checks": checks}

    def remove_task(self, task_id: str) -> dict:
        return self.command(["task", "remove", task_id], "Removing task")

    def reorder_tasks(self, task_ids: list[str]) -> dict:
        return self.command(["task", "order", "--", *task_ids], "Reordering tasks") if task_ids else {"ok": True}

    def task_details(self, task_id: str) -> dict:
        """The full wording of a queued task, for the Edit dialog."""
        try:
            task = self.db.get(task_id)
        except NightShiftError as exc:
            return {"ok": False, "message": str(exc)}
        return {"ok": True, "description": task.description, "editable": self.db.editable(task),
                "steps": [step["description"] for step in task.report.get("steps", [])],
                "attachments": [{"name": entry["name"], "kind": entry["kind"]}
                                for entry in task.report.get("attachments", [])]}

    def edit_task(self, task_id: str, description: str, steps: str) -> dict:
        """Steps arrive one per line, bullets and numbers optional; blank lines are ignored."""
        if not description.strip():
            return {"ok": False, "message": "Describe the task first."}
        lines = [re.sub(r"^(?:[-*•]|\d+[.)])\s+", "", line.strip()) for line in steps.splitlines() if line.strip()]
        # --step=… keeps a step that starts with "-" from reading as an option.
        return self.command(["task", "edit", *(f"--step={line}" for line in lines), "--", task_id, description.strip()],
                            "Saving task")

    # ---- history and sharing -------------------------------------------------------------

    # ---- plan usage -------------------------------------------------------------------------

    def usage(self, refresh: bool = False) -> dict:
        """Each architect's plan limits; refreshing asks Claude and Codex with a tiny prompt each."""
        from .. import usage
        from ..process import Runner
        config = load(self.config_path)
        problems = []
        if refresh:
            runner = Runner()
            for name in config.architect.preferred():
                if usage.reports_plan_limits(config, name):
                    try:
                        reading = usage.probe(name, runner, config.architect.for_provider(name).executable)
                    except (NightShiftError, OSError) as exc:
                        problems.append(f"{ARCHITECT_LABELS.get(name, name)}: {exc}")
                        continue
                    if reading:
                        usage.record(self.home, name, reading, "probe")
                    else:
                        problems.append(f"{ARCHITECT_LABELS.get(name, name)} didn't report its limits; is it signed in?")
        return {"ok": not problems, "message": redact("; ".join(problems)) if problems else "Usage updated.",
                "rows": usage.overview(self.home, config)}

    def set_reserve(self, architect: str, window: str, percent: int) -> dict:
        flag = {"five_hour": "--five-hour", "weekly": "--weekly"}.get(window)
        if not flag or architect not in ARCHITECT_LABELS or type(percent) is not int:
            return {"ok": False, "message": "Unknown reserve."}
        return self.command(["usage", "reserve", architect, flag, str(percent)], "Saving the reserve")

    def clear_finished(self) -> dict:
        """Tidy the list now instead of waiting for the next night: finished tasks move to History."""
        return self.command(["task", "clear"], "Clearing finished tasks")

    def history(self, group: str = "model", kind: str = "") -> dict:
        shifts = self.db.shifts() if self.db.path.is_file() else []
        tasks = {task.id: task for task in self.db.list()} if shifts else {}
        rows = []
        for shift in shifts:
            metrics = shift["metrics"]
            rows.append({
                "id": shift["id"], "kind": shift["kind"], "benchmark": shift.get("benchmark") or "",
                "status": shift["status"], "started": shift["started_at"],
                "summary": morning.share_summary(shift) if metrics else None,
                "branch": shift["branch"], "pull_request": shift["links"].get("pull_request", ""),
                "tasks": [{"id": task.id, "title": redact(task.description.splitlines()[0]),
                           "status": task.status.value, "commit": (task.commit_sha or "")[:7]}
                          for task in (tasks.get(task_id) for task_id in shift["task_ids"]) if task],
            })
        return {"shifts": rows, "groups": sorted(morning.GROUPS),
                "compare": morning.compare(shifts, group if group in morning.GROUPS else "model",
                                           kind if kind in {"shift", "benchmark"} else None)}

    def finale(self) -> dict | None:
        """The night that just ended, for the finish screen: what got done, and where it is."""
        shifts = self.db.shifts(limit=1) if self.db.path.is_file() else []
        if not shifts or shifts[0]["status"] == "running" or not shifts[0]["metrics"]:
            return None
        shift, metrics = shifts[0], shifts[0]["metrics"]
        tasks, records = [], []
        for task_id in shift["task_ids"]:
            try:
                task = self.db.get(task_id)
            except NightShiftError:
                continue
            records.append(task)
            tasks.append({"title": task.description, "done": task.status == State.COMPLETED,
                          "status": task.status.value})
        # The night only stops early at a problem every task would hit; then the rest are still queued.
        stopped_at = (tasks[-1]["title"] if tasks and not tasks[-1]["done"] and self.db.list(State.PENDING)
                      else "")
        return {
            "id": shift["id"], "stopped": shift["status"] == "stopped", "finished": shift["finished_at"],
            "stopped_at": stopped_at,
            "tasks": tasks, "done": sum(task["done"] for task in tasks), "total": len(tasks),
            "steps": metrics.get("subtasks", {}), "duration": morning.duration(metrics.get("duration_seconds")),
            "seconds": metrics.get("duration_seconds"),
            "commits": metrics.get("commits", 0), "pushed": metrics.get("pushed_commits"),
            "pull_request": shift["links"].get("pull_request", ""), "branch": shift["links"].get("branch", ""),
            "badges": [BADGES[key][0] for key in metrics.get("badges", []) if key in BADGES],
            "offload": offload(records, shift["started_at"], shift["finished_at"]),
        }

    def add_tasks(self, text: str) -> dict:
        """A pasted list of features or fixes: one task per line, kept in order."""
        items = task_lines(text)
        if not items:
            return {"ok": False, "message": "Paste one feature or fix per line."}
        if len(items) > 50:
            return {"ok": False, "message": "Add at most 50 tasks at once."}
        first = None
        for number, item in enumerate(items, 1):
            result = self.with_source(["task", "add", "--", item], f"Adding task {number} of {len(items)}")
            if not result["ok"]:
                result["message"] = f"Added {number - 1} of {len(items)}. {result['message']}"
                return result
            first = first or result.get("task_id")
        return {"ok": True, "message": f"Queued {len(items)} tasks, in order.", "task_id": first}

    def share_card(self, shift_id: str) -> dict:
        shift = next((item for item in self.db.shifts() if item["id"] == shift_id), None)
        if shift is None or not shift["metrics"]:
            return {"ok": False, "message": "That shift has no results yet."}
        return {"ok": True, "summary": morning.share_summary(shift), "caption": CAPTION,
                "badges": {BADGES[key][0]: BADGES[key][1] for key in shift["metrics"].get("badges", [])}}

    def share_to(self, site: str, text: str) -> bool:
        """Open the site's compose page with the approved text. Nothing is posted automatically."""
        if site not in SHARE_URLS or len(text) > 2000:
            return False
        url = SHARE_URLS[site].format(text=quote(text), title=quote("My Night Shift AI results"))
        try:
            return webbrowser.open(url)
        except OSError:
            return False

    def save_share_image(self, data_url: str) -> dict:
        prefix = "data:image/png;base64,"
        if not data_url.startswith(prefix) or len(data_url) > 8_000_000:
            return {"ok": False, "message": "Invalid image."}
        path = self.save_dialog("nightshift-shift.png")
        if not path:
            return {"ok": False, "cancelled": True, "message": ""}
        Path(path).write_bytes(base64.b64decode(data_url[len(prefix):]))
        return {"ok": True, "message": f"Saved {Path(path).name}."}

    def export_history(self, kind: str = "csv") -> dict:
        shifts = self.db.shifts()
        if not shifts:
            return {"ok": False, "message": "No shifts recorded yet."}
        path = self.save_dialog(f"nightshift-history.{'csv' if kind == 'csv' else 'json'}")
        if not path:
            return {"ok": False, "cancelled": True, "message": ""}
        content = morning.history_csv(shifts) if kind == "csv" else json.dumps(redact(shifts), indent=2)
        Path(path).write_text(content, encoding="utf-8")
        return {"ok": True, "message": f"Exported {len(shifts)} shifts to {Path(path).name}."}

    def delete_history(self) -> dict:
        return self.command(["history", "--delete", "--yes"], "Deleting local history")

    def save_dialog(self, filename: str) -> str:
        if self.window is None:
            return ""
        import webview
        picked = self.window.create_file_dialog(webview.FileDialog.SAVE, directory=str(Path.home()),
                                                save_filename=filename)
        if isinstance(picked, (list, tuple)):
            picked = picked[0] if picked else ""
        return picked or ""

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
