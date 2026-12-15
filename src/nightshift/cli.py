import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from .briefs import note_steps, read_note
from .config import (ARCHITECT_LABELS, Config, command_args, load, save, validate_architect_order,
                     validate_endpoint, validate_executor, yaml_module)
from .database import Database
from .demo import prepare_demo
from .errors import NightShiftError
from .executors.aider import AiderExecutor
from .git_manager import Git
from .github_auth import check_github_account
from .inference.lmstudio import detect_loaded_model, list_models, server_kind, test_model
from .managed_tools import install_github_cli
from .process import Runner, redact
from .publishing import CHOICES as PUBLISH_CHOICES, publish
from .providers.claude import ClaudeArchitect
from .providers.base import ArchitectRequest
from .providers.registry import architect_for
from .database import timestamp
from .reporting import (record_overnight, render_handover, render_ledger, render_overnight, write_handover,
                        write_ledger, write_reports)
from . import benchmarks, hardware, morning, readiness
from . import attachments
from .keepawake import keep_awake
from .scheduler import clear_night, current_night, record_night, run_lock, stop_night
from . import live
from . import usage as usage_module
from .supervisor import Supervisor
from .tasks import ACTIVE, UNFINISHED, State, Task


def positive(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="nightshift", description="Run development tasks in isolated Git worktrees.")
    root.add_argument("--home", default=os.environ.get("NIGHTSHIFT_HOME", "~/.nightshift"))
    sub = root.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Create configuration and queue")
    sub.add_parser("demo", help="Prepare a disposable sample project and its task")
    project = sub.add_parser("project").add_subparsers(dest="action", required=True)
    add = project.add_parser("add", help="Register the active repository")
    add.add_argument("repository")
    add.add_argument("--protected-branch")
    add.add_argument("--source-ref", help="Default source branch for new tasks")
    add.add_argument("--test", action="append", help="Trusted validation command; repeat in order")
    connect = project.add_parser("connect", help="Clone or reconnect a GitHub repository")
    connect.add_argument("repository")
    connect.add_argument("--source-ref", help="Default source branch for new tasks")
    inspect = project.add_parser("inspect", help="Prepare a GitHub or local clone and return branch choices")
    inspect.add_argument("repository")
    inspect.add_argument("--local", action="store_true")
    project.add_parser("github-auth", help="Verify GitHub CLI sign-in")
    project.add_parser("publishing", help="What happens to the night's branch when a run ends").add_argument(
        "mode", choices=PUBLISH_CHOICES,
        help="off: keep it local · push: push the branch · pull-request: push and open a draft pull request")
    project.add_parser("github-install", help="Install GitHub CLI privately for NightShift")
    project.add_parser("github-repos", help="Repositories the signed-in GitHub account can push to, as JSON")
    project.add_parser("validation", help="Set the project's validation command").add_argument("test")
    detect = project.add_parser("detect-validation",
                                help="Find a check that passes on the untouched project, as JSON")
    detect.add_argument("--save", action="store_true", help="Save it as the validation command")
    branches = project.add_parser("branches", help="List branches in the registered clone as JSON")
    branches.add_argument("--fetch", action="store_true", help="Refresh origin's remote-tracking branches first")
    architect = sub.add_parser("architect").add_subparsers(dest="action", required=True)
    architect.add_parser("queue", help="Show or replace the preferred architect order").add_argument(
        "providers", nargs="*", metavar="PROVIDER",
    )
    architect.add_parser("check", help="Send one synthetic planning request without repository context").add_argument(
        "provider", choices=ARCHITECT_LABELS,
    )
    elm = architect.add_parser("elm", help="Route OpenAI Codex through ELM (University of Edinburgh), or back")
    elm.add_argument("--model", default="", help="ELM model ID (default gpt-6.2-sol)")
    elm.add_argument("--off", action="store_true", help="Use your own ChatGPT sign-in for Codex again")
    model = sub.add_parser("local").add_subparsers(dest="action", required=True)
    model.add_parser("models", help="List model IDs from the local endpoint").add_argument("--url")
    model.add_parser("detect", help="Detect and test the one chat model loaded in LM Studio").add_argument("--url", required=True)
    configure = model.add_parser("configure", help="Save local inference and validation settings")
    configure.add_argument("--provider", choices=("mock", "aider"), required=True)
    configure.add_argument("--url", required=True)
    configure.add_argument("--model", default="")
    configure.add_argument("--test", action="append", help="Trusted validation command; repeat in order")
    task = sub.add_parser("task").add_subparsers(dest="action", required=True)
    add_task = task.add_parser("add")
    add_task.add_argument("description")
    add_task.add_argument("--step", action="append", help="Add a checklist item; repeat in execution order")
    add_task.add_argument("--base-ref", help="Start from a local or remote-tracking branch ref")
    add_task.add_argument("--attach", action="append", default=[], type=Path, metavar="FILE",
                          help="Attach a picture, video or text file for the architect; repeat for more")
    brief = add_task.add_mutually_exclusive_group()
    brief.add_argument("--brief", help="Task requirements or free-form prompt")
    brief.add_argument("--note", type=Path, help="Read a Markdown or plain-text task brief")
    add_task.add_argument("--first", action="store_true", help="Run it before the rest of the queue")
    suggest = task.add_parser("suggest", help="A task that would help the local model with this project, as JSON")
    suggest.add_argument("--add", action="store_true", help="Queue it, first")
    task.add_parser("list").add_argument("--all", action="store_true",
                                         help="Include tasks finished on earlier nights")
    task.add_parser("clear", help="Move finished tasks off the list now; History keeps them")
    task.add_parser("show").add_argument("id")
    task.add_parser("ledger", help="Read the live task ledger").add_argument("id")
    task.add_parser("retry", help="Send unfinished, backlogged or written-off work to the next night").add_argument("id")
    task.add_parser("backlog", help="Keep a task for later: no night picks it up until you requeue it").add_argument("id")
    task.add_parser("writeoff", help="Give up on a task: it leaves the queue but stays on record").add_argument("id")
    task.add_parser("remove", help="Remove a task that isn't running").add_argument("id")
    task.add_parser("order", help="Run these waiting tasks in this order").add_argument("ids", nargs="+")
    attach = task.add_parser("attach", help="Attach pictures, videos or text files to a task that hasn't started")
    attach.add_argument("id")
    attach.add_argument("files", nargs="+", type=Path)
    detach = task.add_parser("detach", help="Remove one attachment from a task that hasn't started")
    detach.add_argument("id")
    detach.add_argument("name")
    edit_task = task.add_parser("edit", help="Reword a task that hasn't started; its steps are replaced")
    edit_task.add_argument("id")
    edit_task.add_argument("description")
    edit_task.add_argument("--step", action="append", default=[], help="Checklist item; repeat in execution order")
    run = sub.add_parser("run", help="Process pending tasks")
    bounds = run.add_mutually_exclusive_group()
    bounds.add_argument("--once", action="store_true")
    bounds.add_argument("--max-tasks", type=positive)
    bounds.add_argument("--overnight", action="store_true", help="Preflight and run a bounded unattended batch")
    run.add_argument("--branch-name", default="",
                     help="Name of the branch all of this run's tasks commit to (default: nightshift/<date>)")
    run.add_argument("--detach", action="store_true",
                     help="Run in the background and return; output goes to a log in the NightShift folder")
    sub.add_parser("stop", help="Stop the running night safely: the current step can be retried").add_argument(
        "--wait", action="store_true", help="Wait until it has saved its progress and stopped")
    retries = sub.add_parser("retries", help="Show or set attempts per step: local model first, then the architect")
    retries.add_argument("--attempts", type=int, help="Local model attempts per step (0-20; 0 runs architects only)")
    retries.add_argument("--rotate", choices=["on", "off"],
                         help="After a failed written attempt, hand the step to the next architect (on) or keep it (off)")
    retries.add_argument("--takeover", type=int, help="Architect attempts after that (0-5; 0 turns takeover off)")
    ready = sub.add_parser("ready", help="Check everything a night needs, now, while you're awake")
    ready.add_argument("--live", action="store_true", help="Also send each architect one tiny test request")
    ready.add_argument("--json", action="store_true")
    history = sub.add_parser("history", help="Past shifts and benchmark comparisons, all stored locally")
    history_mode = history.add_mutually_exclusive_group()
    history_mode.add_argument("--json", action="store_true", help="Every shift record as JSON")
    history_mode.add_argument("--csv", action="store_true", help="Benchmark data as CSV")
    history_mode.add_argument("--compare", choices=sorted(morning.GROUPS), help="Average results per group")
    history_mode.add_argument("--delete", action="store_true",
                              help="Delete local history: finished tasks, shift records, reports and ledgers")
    history.add_argument("--kind", choices=("shift", "benchmark"))
    history.add_argument("--tasks", action="store_true", help="List each night's tasks under it")
    bench = sub.add_parser("benchmark", help="Controlled benchmarks: identical tasks from one recorded commit")
    bench_actions = bench.add_subparsers(dest="action", required=True)
    bench_actions.add_parser("save", help="Save the queued tasks as a suite, pinned to today's start commit"
                             ).add_argument("name")
    bench_run = bench_actions.add_parser("run", help="Run the suite on its own fresh branch")
    bench_run.add_argument("name")
    bench_run.add_argument("--overnight", action="store_true", help="With the full readiness check")
    bench_actions.add_parser("list", help="Saved suites")
    history.add_argument("--yes", action="store_true", help="Confirm --delete")
    experiment = sub.add_parser("experiment", help="Run a benchmark suite many times with different local "
                                "models, scored by hidden acceptance tests").add_subparsers(dest="action", required=True)
    create = experiment.add_parser("create", help="Set up an experiment in its own folder")
    create.add_argument("name")
    create.add_argument("--tasks", type=Path, required=True, help="JSON list of tasks: description, optional steps")
    create.add_argument("--acceptance", type=Path, required=True,
                        help="Folder with one subfolder per task (1, 2, ...) laid out like the repository")
    create.add_argument("--start-commit", required=True, help="The snapshot every run starts from")
    create.add_argument("--arm", action="append", required=True, metavar="NAME=MODEL",
                        help="One arm per local model; MODEL 'none' runs architects only")
    create.add_argument("--repeats", type=int, default=3)
    create.add_argument("--seed", type=int, default=20261208)
    create.add_argument("--architect", default="codex")
    create.add_argument("--budget", type=int, default=180, help="Minutes each run may take")
    create.add_argument("--context", type=int, default=65536)
    experiment_run = experiment.add_parser("run", help="Run waiting runs in order, carrying on where it stopped")
    experiment_run.add_argument("name")
    experiment_run.add_argument("--hours", type=float, default=0, help="Start no run that wouldn't finish in time")
    experiment.add_parser("status").add_argument("name")
    experiment_export = experiment.add_parser("export", help="Export run-, task-, or step-level results")
    experiment_export.add_argument("name")
    experiment_export.add_argument("--csv", action="store_true")
    export_level = experiment_export.add_mutually_exclusive_group()
    export_level.add_argument("--per-task", action="store_true", help="One row per run and suite task")
    export_level.add_argument("--per-step", action="store_true", help="One row per run, task, and step")
    night_plan = sub.add_parser("plan", help="Have the architect review the queue for the local model now")
    night_plan.add_argument("--apply", action="store_true", help="Make the changes (without it, only show them)")
    night_plan.add_argument("--json", action="store_true")
    night_plan.add_argument("--set", choices=("auto", "off"),
                            help="Whether every overnight run starts with a night plan (default auto)")
    night_review = sub.add_parser("review", help="What kept going wrong last night, and suggested fixes")
    review_mode = night_review.add_mutually_exclusive_group()
    review_mode.add_argument("--add", type=positive, metavar="N", help="Queue finding N's suggested task")
    review_mode.add_argument("--report", type=positive, metavar="N",
                             help="Print finding N as a report for NightShift's developers")
    review_mode.add_argument("--again", action="store_true", help="Review the last night again now")
    review_mode.add_argument("--set", choices=("auto", "off"), help="Whether every night ends with a review")
    review_mode.add_argument("--json", action="store_true")
    plan_usage = sub.add_parser("usage", help="How much of each architect's plan is used, and your reserves")
    plan_usage.add_argument("--refresh", action="store_true",
                            help="Ask Claude and Codex now (a tiny prompt each) instead of the last reading")
    plan_usage.add_argument("--json", action="store_true")
    usage_actions = plan_usage.add_subparsers(dest="action")
    reserve = usage_actions.add_parser("reserve", help="Leave part of a plan's limits for yourself")
    reserve.add_argument("architect", choices=sorted(set(ARCHITECT_LABELS) - {"mock"}))
    reserve.add_argument("--five-hour", type=int, help="Percent of the 5-hour limit to keep free (0-90)")
    reserve.add_argument("--weekly", type=int, help="Percent of the weekly limit to keep free (0-90)")
    status = sub.add_parser("status", help="What the night is doing now")
    status.add_argument("--watch", action="store_true", help="Keep the view up to date until Ctrl+C")
    status.add_argument("--every", type=positive, default=5, help="Seconds between updates with --watch")
    sub.add_parser("report")
    sub.add_parser("log", help="Read recent task timing and execution activity")
    sub.add_parser("doctor")
    sub.add_parser("gui", help="Open the NightShift desktop window")
    return root


def doctor(config_path: Path) -> int:
    config = Config()
    issues = 0

    def emit(name, action):
        nonlocal issues
        try:
            print(f"{name}: {action()}")
        except (NightShiftError, OSError, sqlite3.Error) as exc:
            issues += 1
            print(redact(f"{name}: {exc}"))

    def read_config():
        nonlocal config
        config = load(config_path)
        return "valid"

    def claude():
        settings = config.architect.for_provider("claude")
        adapter = ClaudeArchitect(settings, runner)
        adapter.check(cwd)
        result = runner.run([settings.executable, "auth", "status"], cwd, 15)
        try:
            logged_in = json.loads(result.stdout).get("loggedIn") is True
        except (ValueError, AttributeError):
            logged_in = False
        if not result.ok or not logged_in:
            raise NightShiftError("Authentication unavailable. Run claude auth login.", "authentication")
        return "CLI flags supported, login reported"

    def aider():
        AiderExecutor(config.executor, runner).check(cwd)
        return "CLI flags supported"

    def inference():
        models = list_models(config.executor.base_url, os.environ.get("NIGHTSHIFT_INFERENCE_API_KEY"))
        if config.executor.model and config.executor.model not in models:
            raise NightShiftError("Configured model ID is absent.")
        if not models:
            raise NightShiftError("No models advertised.")
        return redact(", ".join(models))

    print(f"Python: {'.'.join(map(str, sys.version_info[:3]))}")
    emit("SQLite", lambda: sqlite3.sqlite_version)
    emit("PyYAML", lambda: yaml_module().__version__)
    if config_path.exists():
        emit("Configuration", read_config)
    runner = Runner()
    # Avoid loading settings from the directory from which doctor was invoked.
    with TemporaryDirectory(prefix="nightshift-doctor-") as directory:
        cwd = Path(directory)

        def git_version():
            result = runner.run(["git", "--version"], cwd, 15)
            if not result.ok:
                raise NightShiftError("git --version failed.")
            return result.stdout.strip()

        emit("Git", git_version)
        emit("Claude Code", claude)
        for name in config.architect.preferred():
            if name in {"agy", "codex", "grok"}:
                def check_configured():
                    adapter = architect_for(name, config.architect, runner, config_path.parent)
                    adapter.check(cwd)
                    if name == "agy":
                        adapter.check_permissions()
                    if name == "codex":
                        from .providers.codex_settings import credential_status, settings_info
                        if settings_info(adapter.settings)["custom"]:
                            configured, detail = credential_status(adapter.settings)
                            if not configured:
                                raise NightShiftError(detail, "authentication")
                            return "CLI flags and ELM credential configured; run `nightshift architect check codex` for a live check."
                        result = runner.run([adapter.settings.executable, "login", "status"], cwd, 15,
                                            env=adapter.environment())
                        if not result.ok:
                            raise NightShiftError("Codex login unavailable. Run codex login.", "authentication")
                        return "CLI flags supported, login reported"
                    return f"CLI flags supported. For a live check use nightshift architect check {name}."

                emit(ARCHITECT_LABELS[name], check_configured)
        if config.executor.editor == "aider":
            emit("Aider", aider)
        emit("Local inference", inference)
    return int(bool(issues))


REPORT_FILES = ("handover.md", "morning-report.md", "overnight.log", "benchmarks.csv")
TASK_FILE = re.compile(r"[0-9a-f]{12}\.(json|md)")


def delete_reports(home: Path, reports: Path, kept: set[str]) -> None:
    """Remove only files NightShift wrote, never whole folders: the report directory is
    configurable and may be a folder that holds other things too."""
    def remove(path: Path) -> None:
        if path.is_file() and not path.is_symlink():
            path.unlink()

    for folder, names in ((reports, REPORT_FILES), (home, ("overnight-runs.log",))):
        for name in names:
            remove(folder / name)
    for folder in (reports, home / "ledgers"):
        if folder.is_dir() and not folder.is_symlink():
            for path in folder.iterdir():
                if TASK_FILE.fullmatch(path.name) and path.stem not in kept:
                    remove(path)
    for folder in (reports / "handovers", reports / "shifts"):
        if folder.is_dir() and not folder.is_symlink():
            for path in folder.iterdir():
                if path.suffix in {".md", ".json"}:
                    remove(path)
            if not any(folder.iterdir()):
                folder.rmdir()


def attach_files(db: Database, home: Path, task, files: list[Path]):
    entries = list(task.report.get("attachments", []))
    if not db.editable(task):
        raise NightShiftError("Attachments can only change before a task starts.", "configuration")
    before = len(entries)
    try:
        for file in files:
            entries.append(attachments.attach(home, task.id, entries, file))
        return db.set_attachments(task.id, entries)
    except NightShiftError:
        # All or nothing: drop the copies made before the file that failed.
        for entry in entries[before:]:
            attachments.detach(home, task.id, entries, entry["name"])
        raise


def ensure_identity(git: Git, repo: Path, home: Path) -> None:
    """Commits need a name and email. For NightShift's own GitHub clone, borrow the signed-in
    account's, with GitHub's noreply address, rather than stopping the first night over it."""
    try:
        git.run(repo, "var", "GIT_AUTHOR_IDENT")
        return
    except NightShiftError:
        pass
    try:
        from .github_auth import commit_identity
        identity = commit_identity(Runner(), home)
    except (NightShiftError, ValueError):
        return
    if identity:
        git.run(repo, "config", "--local", "user.name", identity[0])
        git.run(repo, "config", "--local", "user.email", identity[1])


def report_directory(home: Path, config: Config) -> Path:
    path = (home / Path(config.reporting.output_directory).expanduser()).resolve()
    if config.project.repository and path.is_relative_to(Path(config.project.repository)):
        raise NightShiftError("Report directory must be outside the repository checkout.", "configuration")
    if path.is_relative_to(home / "worktrees"):
        raise NightShiftError("Report directory must be outside managed worktrees.", "configuration")
    return path


def execute(args: argparse.Namespace) -> int:
    home = Path(args.home).expanduser().resolve()
    config_path = home / "config.yaml"
    db = Database(home / "queue.sqlite3")
    if args.command == "demo":
        demo_home, task_id = prepare_demo()
        print(json.dumps({"home": str(demo_home), "task_id": task_id}))
        return 0
    if args.command == "doctor":
        return doctor(config_path)
    if args.command == "gui":
        if not config_path.exists() or not db.path.is_file():
            execute(argparse.Namespace(home=args.home, command="init"))
        from .webapp import launch
        return launch(home)
    if args.command == "init":
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        with run_lock(home):
            if not config_path.exists():
                save(config_path, Config())
            db.init()
        print(f"NightShift initialized at {home}")
        return 0
    if not config_path.exists() or not db.path.is_file():
        raise NightShiftError("Run nightshift init first.", "configuration")
    if args.command == "task":
        if args.action == "list":
            cutoff = "" if args.all else db.list_cutoff()
            tasks = db.list()
            for task in tasks:
                if not task.earlier(cutoff):
                    print(redact(f"{task.id}  {task.status:13}  {task.description.splitlines()[0]}"))
            if earlier := sum(task.earlier(cutoff) for task in tasks):
                print(f"({earlier} finished on earlier nights: `nightshift task list --all` or "
                      f"`nightshift history --tasks`)")
            return 0
        if args.action == "clear":
            db.set_meta("list_cleared_at", timestamp())
            print("Finished tasks moved off the list; `nightshift history --tasks` keeps them.")
            return 0
        if args.action == "show":
            print(json.dumps(redact(asdict(db.get(args.id))), indent=2))
            return 0
        if args.action == "ledger":
            print(render_ledger(db.get(args.id)), end="")
            return 0
    if args.command == "usage" and not args.action:
        return show_usage(home, load(config_path), refresh=args.refresh, as_json=args.json)
    if args.command == "status":
        return show_status(home, db, config_path, watch=args.watch, every=args.every)
    if args.command == "stop":
        night = stop_night(home)
        print(f"Stopping the night (process {night['pid']}) after it saves its progress…")
        if args.wait:
            while current_night(home):
                sleep(1)
            print("Stopped. `nightshift task retry <id>` carries on from the interrupted step.")
        return 0
    if args.command == "run" and getattr(args, "detach", False):
        return detach_run(home, args)
    if args.command == "log":
        print(render_overnight(home, db.recent()), end="")
        return 0
    if args.command == "ready":
        checks = readiness.check(load(config_path), home, live=args.live)
        if args.json:
            print(readiness.as_json(checks))
        else:
            for item in checks:
                mark = {"ok": "✓", "warn": "!", "fail": "✗"}[item.state]
                print(f"{mark} {item.label}: {item.detail}")
            print("Ready for tonight." if not readiness.blocking(checks) else "Fix the ✗ items before tonight.")
        return int(bool(readiness.blocking(checks)))
    if args.command == "experiment":
        from . import experiments
        if args.action == "create":
            arms = dict(item.split("=", 1) for item in args.arm if "=" in item)
            if len(arms) != len(args.arm):
                raise NightShiftError("Give each arm as NAME=MODEL.", "configuration")
            plan = experiments.create(home, load(config_path), args.name, tasks_file=args.tasks,
                                      acceptance=args.acceptance, start_commit=args.start_commit, arms=arms,
                                      repeats=args.repeats, seed=args.seed, architect=args.architect,
                                      budget_minutes=args.budget, context=args.context)
            print(f"Experiment {args.name}: {len(plan['runs'])} runs from {plan['start_commit'][:10]}, in "
                  f"{experiments.experiment_home(home, args.name)}")
            return 0
        folder = experiments.experiment_home(home, args.name)
        if args.action == "run":
            with keep_awake():
                experiments.run(folder, hours=args.hours)
            return 0
        if args.action == "status":
            print(json.dumps(experiments.status(folder), indent=2))
            return 0
        rows = experiments.export(folder, per_task=args.per_task, per_step=args.per_step)
        if args.csv:
            import csv, io
            output = io.StringIO()
            if rows:
                writer = csv.DictWriter(output, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
            print(output.getvalue(), end="")
        else:
            print(json.dumps(rows, indent=2))
        return 0
    if args.command == "benchmark" and args.action == "list":
        print(json.dumps(benchmarks.suites(home), indent=2))
        return 0
    if args.command == "benchmark" and args.action == "run":
        with run_lock(home):
            config = load(config_path)
            label = benchmarks.enqueue(home, db, config, args.name)
        print(f"Benchmark {args.name} queued on nightshift/{label}.")
        return execute(argparse.Namespace(
            home=args.home, command="run", once=False, max_tasks=None, overnight=args.overnight,
            branch_name=label, benchmark=args.name))
    if args.command == "history" and not args.delete:
        shifts = db.shifts()
        if args.kind:
            shifts = [shift for shift in shifts if shift["kind"] == args.kind]
        if args.csv:
            print(morning.history_csv(shifts), end="")
        elif args.json:
            print(json.dumps(shifts, indent=2))
        elif args.compare:
            print(json.dumps(morning.compare(shifts, args.compare, args.kind), indent=2))
        else:
            tasks = {task.id: task for task in db.list()} if args.tasks else {}
            for shift in shifts:
                metrics = shift["metrics"]
                print(f"{shift['started_at'][:16].replace('T', ' ')}  {shift['kind']:9}  {shift['status']:8}  "
                      f"{shift['settings'].get('model', '')[:30]:30}  "
                      f"{metrics.get('subtasks', {}).get('completed', 0)}/{metrics.get('subtasks', {}).get('assigned', 0)}"
                      f"  {morning.duration(metrics.get('duration_seconds'))}")
                for task_id in shift["task_ids"] if args.tasks else []:
                    if task := tasks.get(task_id):
                        print(redact(f"    {task.id}  {task.status:13}  {task.description.splitlines()[0][:100]}"))
        return 0
    if args.command == "local" and args.action == "models":
        url = args.url or load(config_path).executor.base_url
        validate_endpoint(url)
        print(json.dumps(list_models(url, os.environ.get("NIGHTSHIFT_INFERENCE_API_KEY"))))
        return 0
    if args.command == "architect":
        if args.action == "check":
            config = load(config_path)
            runner = Runner(monotonic() + 45)
            adapter = architect_for(args.provider, config.architect, runner, home)
            decision = adapter.decide(ArchitectRequest(
                "Plan to write a one-line greeting in hello.txt for a disposable demo. Return implement.",
                1, [], {},
            ))
            expected = ["nightshift-demo.txt"] if args.provider == "mock" else ["hello.txt"]
            if decision.status != "implement" or decision.plan is None or decision.plan.files != expected:
                raise NightShiftError(f"{ARCHITECT_LABELS[args.provider]} did not return a plan: {decision.summary}")
            print(f"{ARCHITECT_LABELS[args.provider]} returned a valid test plan.")
            return 0
        if args.action == "queue" and not args.providers:
            print(" → ".join(load(config_path).architect.preferred()))
            return 0
    if args.command == "project" and args.action == "branches" and not args.fetch:
        config = load(config_path)
        if not config.project.repository:
            raise NightShiftError("Register a repository with nightshift project add.")
        git = Git(Runner())
        root = git.repository(Path(config.project.repository), config.project.protected_branch)
        print(json.dumps(git.branch_refs(root)))
        return 0
    if args.command == "project" and args.action == "github-auth":
        print(json.dumps({"account": check_github_account(Runner(), home)}))
        return 0
    if args.command == "project" and args.action == "github-repos":
        from .github_auth import list_repositories
        print(json.dumps(list_repositories(Runner(), home)))
        return 0
    with run_lock(home):
        config = load(config_path)
        if args.command == "review":
            return night_review_command(home, db, config, config_path, args)
        if args.command == "plan":
            from . import nightplan
            if args.set:
                config.execution.night_plan = args.set
                save(config_path, config)
                print(f"Night plan before each overnight run: {args.set}.")
                return 0
            supervisor = Supervisor(db, config, home)
            plan = nightplan.review(supervisor, apply=args.apply)
            if plan is None:
                print("Nothing new to plan: every waiting task has been reviewed for this model.")
                return 0
            print(nightplan.as_json(plan) if args.json else nightplan.describe(plan, db))
            if not args.apply:
                print("\nNothing changed yet. Run `nightshift plan --apply` to make these changes.")
            return 0
        if args.command == "usage":
            from .usage import MAX_RESERVE
            chosen = dict(config.architect.reserves.get(args.architect, {}))
            for window, value in (("five_hour", args.five_hour), ("weekly", args.weekly)):
                if value is not None:
                    if not 0 <= value <= MAX_RESERVE:
                        raise NightShiftError(f"Use a reserve from 0 to {MAX_RESERVE} percent.", "configuration")
                    chosen[window] = value
            config.architect.reserves = {**config.architect.reserves, args.architect: chosen}
            save(config_path, config)
            reserves = usage_module.reserves(config, args.architect)
            print(f"{ARCHITECT_LABELS[args.architect]} reserve: {reserves['five_hour']}% of the 5-hour limit, "
                  f"{reserves['weekly']}% of the weekly limit.")
            return 0
        if args.command == "retries":
            execution = config.execution
            if args.attempts is not None:
                if not 0 <= args.attempts <= 20:
                    raise NightShiftError("Use 0 to 20 local attempts (0 runs architects only).", "configuration")
                execution.max_attempts = args.attempts
            if args.takeover is not None:
                if not 0 <= args.takeover <= 5:
                    raise NightShiftError("Use 0 to 5 architect takeover attempts.", "configuration")
                execution.architect_takeover = args.takeover
            if args.rotate is not None:
                execution.rotate_writers = args.rotate == "on"
            if not execution.max_attempts and not execution.architect_takeover:
                # Architects only, with nobody allowed to write: give them the default attempts.
                execution.architect_takeover = 2
            if args.attempts is not None or args.takeover is not None or args.rotate is not None:
                save(config_path, config)
            rotation = (" A failed written attempt passes to the next architect." if execution.rotate_writers
                        else " The same architect keeps writing a step it started.")
            if not execution.max_attempts:
                print(f"Architects only: no local model; the architects write each step, "
                      f"up to {execution.architect_takeover} attempts per step." + rotation)
                return 0
            print(f"{execution.max_attempts} local attempts per step, then "
                  + (f"{execution.architect_takeover} by the architect.{rotation}" if execution.architect_takeover
                     else "no architect takeover."))
            return 0
        if args.command == "benchmark":
            suite = benchmarks.save_suite(home, db, config, args.name)
            print(f"Saved suite {args.name}: {len(suite['tasks'])} tasks from {suite['start_commit'][:10]}, "
                  f"taken off the queue. Run it with: nightshift benchmark run {args.name}")
            return 0
        if args.command == "history":
            if not args.yes:
                raise NightShiftError("Add --yes to delete local history.", "configuration")
            kept = {task.id for task in db.list()} - {task.id for task in db.list()
                                                       if task.status in {State.COMPLETED, State.FAILED, State.BLOCKED}}
            removed = db.delete_history()
            delete_reports(home, report_directory(home, config), kept)
            print(f"Deleted local history ({removed} shift records). Queued tasks were kept.")
            return 0
        if args.command == "project":
            if args.action == "validation":
                if not config.project.repository:
                    raise NightShiftError("Connect a project before setting validation.", "configuration")
                config.validation.commands = [command_args(args.test)]
                save(config_path, config)
                print("Validation command saved.")
                return 0
            if args.action == "detect-validation":
                if not config.project.repository:
                    raise NightShiftError("Connect a project first.", "configuration")
                found = readiness.detect(config, home, Runner())
                if found["found"] and args.save:
                    config.validation.commands = [found["command"]]
                    save(config_path, config)
                print(json.dumps(found))
                return 0
            if args.action == "publishing":
                config.execution.auto_push = args.mode != "off"
                config.execution.pull_request = args.mode == "pull-request"
                save(config_path, config)
                print({"off": "The night's branch stays on this computer.",
                       "push": "The night's branch will be pushed to GitHub.",
                       "pull-request": "The night's branch will be pushed and opened as a draft pull request."}[args.mode])
                return 0
            if args.action == "github-install":
                print(install_github_cli(home))
                return 0
            if args.action == "branches":
                if not config.project.repository:
                    raise NightShiftError("Register a repository with nightshift project add.")
                git = Git(Runner(), home)
                root = git.repository(Path(config.project.repository), config.project.protected_branch)
                git.fetch_origin(root)
                print(json.dumps(git.branch_refs(root)))
                return 0
            git = Git(Runner(), home)
            if args.action in {"connect", "inspect"} and not getattr(args, "local", False):
                repo, branch = git.connect_github(home, args.repository, refresh=args.action == "inspect")
                ensure_identity(git, repo, home)
            else:
                branch = getattr(args, "protected_branch", None) or config.project.protected_branch
                if branch.startswith(("-", "nightshift/")) or not branch:
                    raise NightShiftError("Invalid protected branch.", "configuration")
                repo = git.repository(Path(args.repository).expanduser().resolve(), branch)
            if home.is_relative_to(repo):
                raise NightShiftError("NightShift data must be outside the repository.", "configuration")
            if args.action == "inspect":
                is_current = config.project.repository == str(repo)
                print(json.dumps({
                    "repository": str(repo), "protected_branch": branch,
                    "source_ref": config.project.source_ref if is_current else "",
                    "branches": git.branch_refs(repo),
                }))
                return 0
            source_ref = args.source_ref or ""
            if source_ref:
                git.resolve_base(repo, source_ref)
            if getattr(args, "test", None) is not None:
                config.validation.commands = [command_args(command) for command in args.test if command.strip()]
            elif config.project.repository != str(repo):
                # Another project's check would fail on every task here; detect-validation finds this one's.
                config.validation.commands = []
            config.project.repository = str(repo)
            config.project.protected_branch = branch
            config.project.source_ref = source_ref
            report_directory(home, config)
            save(config_path, config)
            print(f"Registered {repo} ({branch})")
        elif args.command == "architect" and args.action == "elm":
            from .providers.codex_settings import ELM_DEFAULT_MODEL, elm_args
            codex = dict(config.architect.providers.get("codex") or {})
            if args.off:
                codex.pop("args", None)
                print("OpenAI Codex uses your own sign-in again.")
            else:
                codex["args"] = elm_args(args.model.strip() or ELM_DEFAULT_MODEL)
                codex.setdefault("timeout_seconds", 900)
                print(f"OpenAI Codex now goes through ELM ({codex['args'][1]}).")
            config.architect.providers = {**config.architect.providers, "codex": codex}
            if not codex:
                config.architect.providers.pop("codex")
            save(config_path, config)
        elif args.command == "architect":
            validate_architect_order(args.providers, config.executor.provider)
            config.architect.order = args.providers
            save(config_path, config)
            print(" → ".join(config.architect.preferred()))
        elif args.command == "local":
            config.executor.base_url = args.url.strip()
            if args.action == "detect":
                validate_endpoint(config.executor.base_url)
                api_key = os.environ.get("NIGHTSHIFT_INFERENCE_API_KEY")
                config.executor.provider = "aider"
                config.executor.server = server_kind(config.executor.base_url, api_key)
                config.executor.model = detect_loaded_model(config.executor.base_url, api_key)
                validate_executor(config.executor)
                validate_architect_order(config.architect.preferred(), config.executor.provider)
                test_model(config.executor.base_url, config.executor.model, api_key)
                save(config_path, config)
                print(json.dumps({"model": config.executor.model}))
                return 0
            config.executor.provider = args.provider
            config.executor.model = args.model.strip()
            if args.provider == "aider":
                config.executor.server = server_kind(config.executor.base_url,
                                                     os.environ.get("NIGHTSHIFT_INFERENCE_API_KEY"))
            validate_executor(config.executor)
            validate_architect_order(config.architect.preferred(), config.executor.provider)
            if args.test is not None:
                config.validation.commands = [command_args(command) for command in args.test if command.strip()]
            save(config_path, config)
            print("Local execution settings saved.")
        elif args.command == "task":
            if args.action == "add":
                db.init()
                if not config.project.repository:
                    raise NightShiftError("Register a repository with nightshift project add.")
                source = args.base_ref or config.project.source_ref or None
                if source:
                    Git(Runner()).resolve_base(Path(config.project.repository), source)
                note = read_note(args.note) if args.note else args.brief or ""
                steps = args.step if args.step is not None else note_steps(note)
                task = db.add(args.description, config.project.repository, config.project.protected_branch,
                              steps, base_ref=source, brief=note, first=args.first)
                if args.attach:
                    try:
                        task = attach_files(db, home, task, args.attach)
                    except NightShiftError:
                        # All or nothing: a task never waits in the queue missing a file it was given.
                        db.remove(task.id)
                        attachments.remove_all(home, task.id)
                        raise
                write_ledger(home, task)
                print(task.id)
            elif args.action == "suggest":
                db.init()
                if not config.project.repository:
                    raise NightShiftError("Connect a project first.", "configuration")
                suggestion = readiness.split_suggestion(config, home, Runner())
                queued = {task.description for task in db.list(State.PENDING)}
                if suggestion and suggestion["description"] in queued:
                    suggestion = {**suggestion, "queued": True}
                elif suggestion and args.add:
                    task = db.add(suggestion["description"], config.project.repository,
                                  config.project.protected_branch, suggestion["steps"], first=True)
                    write_ledger(home, task)
                    suggestion = {**suggestion, "queued": True, "task_id": task.id}
                print(json.dumps(suggestion))
            elif args.action == "attach":
                task = attach_files(db, home, db.get(args.id), args.files)
                write_ledger(home, task)
                print(task.id)
            elif args.action == "detach":
                task = db.get(args.id)
                if not db.editable(task):
                    # Checked before anything is deleted, so a started task keeps its files.
                    raise NightShiftError("Attachments can only change before a task starts.", "configuration")
                remaining = attachments.detach(home, task.id, task.report.get("attachments", []), args.name)
                write_ledger(home, db.set_attachments(task.id, remaining))
                print(task.id)
            elif args.action == "edit":
                task = db.edit(args.id, args.description, args.step)
                write_ledger(home, task)
                print(task.id)
            elif args.action == "order":
                db.reorder(args.ids)
                print("Queue reordered.")
            elif args.action == "remove":
                task = db.get(args.id)
                db.remove(args.id)
                worktree = home / "worktrees" / task.id
                if task.worktree and Path(task.worktree) == worktree and worktree.is_dir() and not worktree.is_symlink():
                    # Its commits stay on the night branch; only the working copy goes.
                    Git(Runner()).run(Path(task.repository), "worktree", "remove", "--force", "--", str(worktree))
                (home / "ledgers" / f"{args.id}.md").unlink(missing_ok=True)
                attachments.remove_all(home, args.id)
                print(f"Removed {args.id}")
            elif args.action in {"retry", "backlog", "writeoff"}:
                supervisor = Supervisor(db, config, home)
                supervisor.recover()
                task = db.get(args.id)
                supervisor.allow(task)
                target = {"retry": State.PENDING, "backlog": State.BACKLOG, "writeoff": State.WRITTEN_OFF}[args.action]
                write_ledger(home, move_task(db, task, target))
                print({"retry": "Requeued", "backlog": "Moved to the backlog:",
                       "writeoff": "Wrote off"}[args.action] + f" {task.id}")
        elif args.command in {"report", "run"}:
            output = report_directory(home, config)
            supervisor = Supervisor(db, config, home, branch_name=getattr(args, "branch_name", ""))
            if args.command == "report":
                tasks = db.list()
                for task in tasks:
                    write_ledger(home, task)
                print(write_reports(output, tasks))
                return 0
            record_night(home, os.environ.get("NIGHTSHIFT_LOG", ""))
            limit = 1 if args.once else min(args.max_tasks or config.execution.max_tasks_per_run,
                                           config.execution.max_tasks_per_run)
            if getattr(args, "benchmark", None):
                limit = len(db.list(State.PENDING))
            started, results, stopped, shift = timestamp(), [], "", None
            resources = None
            try:
                if args.overnight:
                    record_overnight(home, f"Starting preflight · up to {limit} tasks · "
                                     f"{config.execution.max_runtime_minutes} minutes")
                    checks = readiness.check(config, home)
                    if problems := readiness.blocking(checks):
                        raise NightShiftError("Not ready for tonight: " + "; ".join(
                            f"{item.label}: {item.detail}" for item in problems), "configuration")
                    if skipped := readiness.unready_architects(checks):
                        supervisor.skip_architects(skipped)
                        record_overnight(home, "Skipping signed-out architects tonight: " + ", ".join(sorted(skipped)))
                    supervisor.preflight_overnight()
                benchmark = getattr(args, "benchmark", None)
                shift = start_shift(db, config, supervisor, home, kind="benchmark" if benchmark else "shift",
                                    benchmark=benchmark)
                if args.overnight and not benchmark and config.execution.night_plan == "auto":
                    plan_the_night(home, db, supervisor)
                with keep_awake() as awake, hardware.Sampler() as sampler:
                    if args.overnight:
                        record_overnight(home, f"Keeping the computer awake: {awake or 'not supported here'}")
                    try:
                        results = supervisor.run(limit)
                    finally:
                        resources = sampler.results()
                for task in results:
                    error = task.report.get("error", {}).get("message")
                    print(redact(f"{task.id}  {task.status}" + (f"  {error}" if error else "")))
                if not results:
                    print("No pending tasks processed.")
                if args.overnight:
                    total = sum(task.status == State.COMPLETED for task in results)
                    record_overnight(home, f"Batch ended · {total}/{len(results)} tasks completed")
            except (NightShiftError, OSError, sqlite3.Error, KeyboardInterrupt) as exc:
                stopped = str(exc) or type(exc).__name__
                if isinstance(exc, KeyboardInterrupt):
                    stopped = "Stopped by you."
                if args.overnight:
                    record_overnight(home, f"Batch stopped · {stopped}")
                raise
            finally:
                write_reports(output, db.list())
                handover = end_of_night(home, db, config, supervisor, output, started, results, stopped,
                                        shift=shift, resources=resources)
                print(f"NightShift over. Handover: {handover}")
                clear_night(home)
            return int(any(task.status != State.COMPLETED for task in results)
                       or any(task.checkpoint for task in db.list(State.INTERRUPTED)))
    return 0


def plan_the_night(home: Path, db: Database, supervisor: Supervisor) -> None:
    """The architect reviews the queue for the local model before the first task. A plan that
    can't be made never stops the night: the tasks simply run as the user wrote them."""
    from . import nightplan
    record_overnight(home, "Night plan: the architect is reviewing the queue for the local model")
    try:
        plan = nightplan.review(supervisor)
    except (NightShiftError, OSError, sqlite3.Error, ValueError) as exc:
        record_overnight(home, redact(f"Night plan skipped: {exc}"))
        return
    if plan is None:
        record_overnight(home, "Night plan: every waiting task was already reviewed")
        return
    changed = [item for item in plan.get("applied", []) if item["action"] != "order"]
    reordered = any(item["action"] == "order" for item in plan.get("applied", []))
    record_overnight(home, redact(f"Night plan by {plan['architect']}: {len(changed)} task"
                                  f"{'' if len(changed) == 1 else 's'} changed"
                                  f"{', order changed' if reordered else ''}. {plan['summary']}"))
    for item in changed:
        record_overnight(home, redact(f"  {nightplan.ACTION_LABELS[item['action']]}: {item['title'][:100]}"
                                      + (f" — {item['reason']}" if item["reason"] else "")))


def review_the_night(home: Path, db: Database, config, ran: list, started: str, night: str,
                     metrics: dict) -> str:
    """The architect looks for what kept going wrong tonight. Never stops the handover."""
    from . import review
    local_model = {"model": config.executor.model, "tokens_per_second": metrics.get("tokens_per_second")}
    try:
        result = review.review(db, config, home, ran, started, night, local_model)
    except (NightShiftError, OSError, sqlite3.Error, ValueError) as exc:
        record_overnight(home, redact(f"Night review skipped: {exc}"))
        return ""
    if result is None:
        record_overnight(home, "Night review: no failure cost more than one attempt or came back from an earlier night")
        return ""
    record_overnight(home, redact(f"Night review by {result['architect']}: {len(result['findings'])} finding"
                                  f"{'' if len(result['findings']) == 1 else 's'}. {result['summary']}"))
    return review.handover_section(result)


def night_review_command(home: Path, db: Database, config, config_path: Path, args) -> int:
    from . import review
    if args.set:
        config.execution.night_review = args.set
        save(config_path, config)
        print(f"Night review after each night: {args.set}.")
        return 0
    if args.again:
        shift = next((item for item in db.shifts() if item["kind"] == "shift" and item["status"] != "running"), None)
        if shift is None:
            raise NightShiftError("No night to review yet.", "configuration")
        tasks = [task for task in db.list() if task.id in set(shift["task_ids"])]
        result = review.review(db, config, home, tasks, shift["started_at"], shift["id"],
                               {"model": config.executor.model,
                                "tokens_per_second": shift["metrics"].get("tokens_per_second")})
        if result is None:
            print("Nothing to review: no failure cost more than one attempt or came back from an earlier night.")
            return 0
    result = review.latest(db)
    if result is None:
        print("No night has been reviewed yet. Reviews run at the end of a night with repeated failures.")
        return 0
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    if args.add or args.report:
        number = args.add or args.report
        if number > len(result["findings"]):
            raise NightShiftError(f"There are {len(result['findings'])} findings.", "configuration")
        finding = result["findings"][number - 1]
        if args.report:
            print(review.report(result, number))
            return 0
        if not finding["task"]:
            raise NightShiftError("That finding has no task to add; it suggests a setting or a change "
                                  "to NightShift.", "configuration")
        project = config.project
        task = db.add(finding["task"], project.repository, project.protected_branch, base_ref=project.source_ref or None,
                      extra={"from_review": {"night": result["night"], "problem": finding["problem"]}})
        print(f"Queued {task.id}: {finding['task'].splitlines()[0][:120]}")
        return 0
    print(f"Review of the night of {result['time'][:10]} by {result['architect']}\n")
    print(review.handover_section(result).replace("## What kept going wrong\n\n", "", 1))
    return 0


def show_usage(home: Path, config, *, refresh: bool, as_json: bool) -> int:
    from datetime import datetime
    if refresh:
        runner = Runner()
        for name in config.architect.preferred():
            if usage_module.reports_plan_limits(config, name):
                try:
                    usage_module.record(home, name, usage_module.probe(
                        name, runner, config.architect.for_provider(name).executable), "probe")
                except (NightShiftError, OSError) as exc:
                    print(redact(f"{ARCHITECT_LABELS.get(name, name)}: couldn't read its usage ({exc})"), file=sys.stderr)
    rows = usage_module.overview(home, config)
    if as_json:
        print(json.dumps(rows, indent=2))
        return 0
    for row in rows:
        if not row["reported"]:
            note = row.get("note") or f"{row['label']}: doesn't report its limits."
            print(f"{note}\n")
            continue
        read = (f"read {usage_module.duration_since(row['fetched_at'])} ago" if row["fetched_at"]
                else "not read yet: `nightshift usage --refresh`")
        print(f"{row['label']}" + (f" · {row['plan']} plan" if row["plan"] else "") + f" · {read}")
        for window, values in row["windows"].items():
            reserve = row["reserve"][window]
            if not values:
                print(f"  {usage_module.WINDOW_LABELS[window]:8} —  reserve {reserve}%")
                continue
            used = float(values["used"])
            filled = round(used / 5)
            bar = "█" * filled + "░" * (20 - filled)
            resets = (f" · resets {datetime.fromtimestamp(values['resets_at']).strftime('%a %H:%M')}"
                      if isinstance(values.get("resets_at"), (int, float)) else "")
            print(f"  {usage_module.WINDOW_LABELS[window]:8} {bar} {used:5.1f}% used{resets} · reserve {reserve}%")
        if row["at_reserve"]:
            print(f"  At your reserve: {row['at_reserve']}. Nights hand its work to the next architect.")
        print()
    return 0


def show_status(home: Path, db: Database, config_path: Path, *, watch: bool, every: int) -> int:
    def render() -> str:
        tasks = db.list()
        counts = Counter(task.status for task in tasks)
        text = "  ".join(f"{state.value}: {counts[state]}" for state in State)
        night = current_night(home)
        if watch or night or any(task.report.get("branch") for task in tasks):
            text += "\n\n" + live.status_text(tasks, load(config_path), night, db.list_cutoff())
        return text
    if not watch:
        print(render())
        return 0
    try:
        while True:
            # Clear the terminal and redraw, like `watch`.
            print("\033[H\033[2J" + render() + f"\n\nUpdating every {every} s · Ctrl+C to leave (the night keeps going).",
                  flush=True)
            sleep(every)
    except KeyboardInterrupt:
        print()
        return 0


def detach_run(home: Path, args: argparse.Namespace) -> int:
    """Start this run as a background process with its own log, and return straight away."""
    import subprocess
    from datetime import date
    from .launching import worker_command
    from .process import own_group
    if night := current_night(home):
        raise NightShiftError(f"A night is already running (process {night['pid']}).", "configuration")
    argv = ["run"] + (["--once"] if args.once else ["--overnight"] if args.overnight
                      else ["--max-tasks", str(args.max_tasks)] if args.max_tasks else [])
    if args.branch_name:
        argv += ["--branch-name", args.branch_name]
    logs = home / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = logs / f"night-{date.today().isoformat()}.log"
    command, environment = worker_command(home, argv)
    environment["NIGHTSHIFT_LOG"] = str(log)
    with log.open("a", encoding="utf-8") as output:
        output.write(f"\n--- {timestamp()} nightshift {' '.join(argv)}\n")
        output.flush()
        process = subprocess.Popen(command, env=environment, stdin=subprocess.DEVNULL, stdout=output,
                                   stderr=subprocess.STDOUT, **own_group())
    # Give preflight a moment, so a night that can't start says why here rather than only in the log.
    for _ in range(30):
        if process.poll() is not None:
            print(log.read_text(encoding="utf-8", errors="replace")[-2000:], end="")
            return process.returncode if process.returncode is not None else 1
        if current_night(home):
            break
        sleep(0.5)
    print(f"NightShift is running in the background (process {process.pid}).\n"
          f"Log: {log}\n"
          f"Watch it: nightshift status --watch\n"
          f"Stop it safely: nightshift stop")
    return 0


def move_task(db: Database, task: Task, target: State) -> Task:
    """Send a task that isn't running to the next night, the backlog, or the write-offs.

    A stopped run is closed first: it moves to the task's history, so a requeued task starts
    clean with its full number of attempts and the architect still sees the earlier ones."""
    if task.status in ACTIVE or task.checkpoint or task.status == State.COMPLETED:
        raise NightShiftError(f"Task {task.id} cannot be moved while it is {task.status.value}.", "configuration")
    if task.status == target:
        return task
    if target == State.PENDING and task.status == State.PENDING:
        return task
    report = task.report
    if task.status in UNFINISHED:
        ran = [attempt for attempt in report.get("attempts", []) if attempt.get("run", 0) == task.run]
        report.setdefault("previous_runs", []).append({
            "ended_at": task.updated_at, "status": task.status.value, "error": report.get("error"),
            "attempts": len(ran), "outcomes": [attempt.get("outcome", "unfinished") for attempt in ran],
        })
        for key in ("diff_stat", "patch", "review"):
            report.pop(key, None)
        report.pop("error", None)
    if target == State.PENDING and report.get("previous_runs"):
        last = report["previous_runs"][-1]
        error = last.get("error") or {}
        why = f" ({error.get('kind')}: {str(error.get('message', ''))[:300]})" if error else ""
        # Tell the architect the stop was dealt with, so it tries again instead of
        # re-reading the old failure and blocking on it.
        report["requeued"] = (f"The user requeued this task after it stopped{why}. They may have fixed the "
                              f"cause, such as a tool, sign-in or environment problem. Plan a fresh attempt; "
                              f"only block again if this attempt shows the same problem.")
    report["moves"] = [*report.get("moves", []), {"to": target.value, "from": task.status.value,
                                                  "time": timestamp()}]
    return db.update(task, target, architect=None, report=report)


def start_shift(db: Database, config, supervisor: Supervisor, home: Path, *, kind: str = "shift",
                benchmark: str | None = None) -> dict:
    db.close_abandoned_shifts()
    pending = db.list(State.PENDING)
    start_commit = None
    try:
        git = Git(Runner(), home)
        repo = Path(config.project.repository)
        start_commit = git.tip(repo, supervisor.night_branch) or (
            git.resolve_base(repo, config.project.source_ref) if config.project.source_ref
            else git.base(repo, config.project.protected_branch))
    except (NightShiftError, OSError):
        pass
    settings = morning.settings_snapshot(config, list(supervisor.architects), pending, start_commit)
    info = hardware.collect()
    shift_id = db.start_shift(supervisor.night_branch, settings, info, kind=kind, benchmark=benchmark)
    return {"id": shift_id, "settings": settings, "hardware": info, "kind": kind}


def end_of_night(home: Path, db: Database, config, supervisor: Supervisor, output: Path,
                 started: str, results: list, stopped: str, *, shift: dict | None = None,
                 resources: dict | None = None) -> Path:
    ran = [db.get(task.id) for task in results]
    branch = supervisor.night_branch
    ahead = None
    try:
        git = Git(Runner(), home)
        repo = Path(config.project.repository)
        if git.tip(repo, branch):
            ahead = int(git.run(repo, "rev-list", "--count",
                                f"refs/heads/{config.project.protected_branch}..refs/heads/{branch}").strip())
    except (NightShiftError, OSError, ValueError):
        pass
    finished = timestamp()
    waiting = db.list(State.PENDING)
    published = None
    if config.execution.auto_push and ahead:
        done = sum(task.status == State.COMPLETED for task in ran)
        title = f"NightShift {branch.removeprefix('nightshift/')}: {done} of {len(ran)} tasks done"
        draft = render_handover(ran, waiting, branch, started, finished, ahead, stopped)
        published = publish(home, Path(config.project.repository), branch, config.project.protected_branch,
                            title, draft, pull_request=config.execution.pull_request)
        # The final push may have landed commits that per-step pushes missed: mark them pushed.
        if published.pushed:
            for task in ran:
                if (commits := task.report.get("commits")) and task.report.get("pushed_commit") != commits[-1]:
                    report = task.report
                    report["pushed_commit"] = commits[-1]
                    for step in report.get("steps", []):
                        if step.get("commit"):
                            step["pushed"] = True
                    if published.pull_request:
                        report.setdefault("github", {})["pull_request"] = published.pull_request
                    try:
                        db.update(task, report=report)
                    except NightShiftError:
                        pass
            ran = [db.get(task.id) for task in ran]
    content = render_handover(ran, waiting, branch, started, finished, ahead, stopped, published)
    if shift is not None:
        from .metrics import shift_metrics
        metrics = shift_metrics(ran, started, finished, stopped=stopped,
                                pushing=config.execution.auto_push, resources=resources,
                                benchmarking=config.benchmarking)
        pull_request = (published.pull_request if published else "") or next(
            (task.report.get("github", {}).get("pull_request") for task in ran
             if task.report.get("github", {}).get("pull_request")), "")
        links = {"branch": branch, "pull_request": pull_request}
        status = "stopped" if stopped else "finished"
        db.finish_shift(shift["id"], status, metrics, [task.id for task in ran], links, finished)
        summary = morning.render_summary(metrics, shift["settings"], shift["hardware"], shift["kind"])
        head, marker, rest = content.partition("\n## Tasks")
        content = f"{head}\n{summary}{marker}{rest}"
        if decisions := morning.render_decisions(ran):
            content += "\n" + decisions
        from .nightplan import handover_section
        if planned := handover_section([*ran, *waiting, *db.list(State.BACKLOG)], started):
            content += "\n" + planned
        if shift["kind"] == "shift" and config.execution.night_review == "auto":
            if reviewed := review_the_night(home, db, config, ran, started, shift["id"], metrics):
                content += "\n" + reviewed
        record = {**next(item for item in db.shifts() if item["id"] == shift["id"])}
        from .reporting import atomic_write
        atomic_write(output / "shifts" / f"{shift['id']}.json", json.dumps(redact(record), indent=2) + "\n")
        atomic_write(output / "benchmarks.csv", morning.history_csv(db.shifts()))
    return write_handover(output, content, finished)


def main(argv: list[str] | None = None) -> int:
    import signal
    if signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
        # Started in the background by a shell (`cmd &`), which ignores Ctrl+C for it: listen again,
        # so `nightshift stop` can still save progress and end the night.
        signal.signal(signal.SIGINT, signal.default_int_handler)
    if sys.platform == "win32":
        # The window's Stop button sends Ctrl+Break; treat it like Ctrl+C so progress is saved.
        import signal

        def interrupt(*_):
            raise KeyboardInterrupt
        signal.signal(signal.SIGBREAK, interrupt)
    args = parser().parse_args(argv)
    try:
        return execute(args)
    except (NightShiftError, OSError, sqlite3.Error) as exc:
        print(redact(f"nightshift: {exc}"), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("nightshift: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
