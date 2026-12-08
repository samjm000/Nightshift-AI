"""Experiments: the same benchmark suite run many times, with different local models, scored
against acceptance tests the models never see.

An experiment lives in its own NightShift home, with its own clone of the project, settings,
queue and history, so it never touches the user's nights and never pushes or opens pull requests.
Its plan is a list of runs (arm x repeat) in a blocked random order: every block runs each arm
once, in an order drawn from a recorded seed, so time of night and run order can't favour an arm.
Running carries on from the first unfinished run, so an experiment can span several nights.
"""
from __future__ import annotations

import json
import random
import re
import shutil
import subprocess
from datetime import datetime, timedelta, UTC
from pathlib import Path
from typing import Callable

from .config import Config, load, save
from .database import Database, timestamp
from .errors import NightShiftError
from .git_manager import Git
from .launching import worker_command
from .metrics import offload
from .process import Runner
from .test_runner import validate

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
CONTROL = "none"
# Per-file results from the built-in Godot test runner.
FILE_RESULT = re.compile(r"^(passed|FAILED)  (\S+\.\w+)$", re.MULTILINE)


def experiment_home(root: Path, name: str) -> Path:
    if not NAME.fullmatch(name):
        raise NightShiftError("Experiment names use lowercase letters, digits and hyphens (up to 32).",
                              "configuration")
    return root / "experiments" / name


def plan_path(home: Path) -> Path:
    return home / "experiment.json"


def read_plan(home: Path) -> dict:
    path = plan_path(home)
    if not path.is_file():
        raise NightShiftError(f"No experiment in {home}.", "configuration")
    return json.loads(path.read_text(encoding="utf-8"))


def write_plan(home: Path, plan: dict) -> None:
    path = plan_path(home)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def schedule(arms: list[str], repeats: int, seed: int) -> list[dict]:
    """Blocked randomisation: block b runs every arm once, in a shuffled order."""
    generator = random.Random(seed)
    runs = []
    for block in range(1, repeats + 1):
        order = list(arms)
        generator.shuffle(order)
        runs += [{"id": f"{arm}-r{block}", "arm": arm, "repeat": block, "status": "waiting"} for arm in order]
    return runs


def read_tasks(path: Path) -> list[dict]:
    """Tasks file: JSON list of {"description", "steps"?, "brief"?}."""
    tasks = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(tasks, list) or not tasks or any(not str(task.get("description", "")).strip() for task in tasks):
        raise NightShiftError("The tasks file must be a JSON list of objects with a description.", "configuration")
    return [{"description": task["description"].strip(), "steps": list(task.get("steps", [])),
             "brief": task.get("brief", "")} for task in tasks]


def create(root: Path, source_config: Config, name: str, *, tasks_file: Path, acceptance: Path,
           start_commit: str, arms: dict[str, str], repeats: int, seed: int, architect: str,
           budget_minutes: int, context: int, runner: Runner | None = None) -> dict:
    """Set up the experiment's own home: a clone at the snapshot, settings, suite and plan."""
    home = experiment_home(root, name)
    if plan_path(home).exists():
        raise NightShiftError(f"Experiment {name} already exists.", "configuration")
    if not arms or not 1 <= repeats <= 20:
        raise NightShiftError("Give at least one arm and 1 to 20 repeats.", "configuration")
    tasks = read_tasks(tasks_file)
    folders = sorted(path for path in acceptance.iterdir() if path.is_dir()) if acceptance.is_dir() else []
    if [folder.name for folder in folders] != [str(index) for index in range(1, len(tasks) + 1)]:
        raise NightShiftError(f"The acceptance folder needs one subfolder per task, named 1 to {len(tasks)}, "
                              "laid out like the repository.", "configuration")
    runner = runner or Runner()
    source = Path(source_config.project.repository)
    git = Git(runner)
    commit = git.run(source, "rev-parse", "--verify", f"{start_commit}^{{commit}}").strip()
    home.mkdir(parents=True)
    clone = home / "projects" / "snapshot"
    clone.parent.mkdir()
    runner.run(["git", "clone", "--quiet", "--no-hardlinks", str(source), str(clone)], home, 600)
    git.run(clone, "checkout", "--quiet", "-B", "experiment-base", commit)
    # Runs commit as the project does: the clone keeps the source's name and email.
    for key in ("user.name", "user.email"):
        result = runner.run(["git", "config", key], source, 30)
        if result.ok and result.stdout.strip():
            git.run(clone, "config", key, result.stdout.strip())
    shutil.copytree(acceptance, home / "acceptance")

    config = Config()
    config.project.repository = str(clone)
    config.project.protected_branch = "experiment-base"
    config.project.source_ref = ""
    config.validation = source_config.validation
    config.architect = source_config.architect
    config.architect.order = [architect]
    config.executor = source_config.executor
    config.executor.context_window = context
    config.execution.max_runtime_minutes = budget_minutes
    config.execution.max_tasks_per_run = max(len(tasks), config.execution.max_tasks_per_run)
    config.execution.auto_push = False
    config.execution.pull_request = False
    save(home / "config.yaml", config)
    Database(home / "queue.sqlite3").init()

    suite = {"name": name, "saved_at": timestamp(), "start_commit": commit, "repository": str(clone),
             "protected_branch": "experiment-base", "validation_commands": config.validation.commands,
             "tasks": tasks}
    (home / "benchmarks").mkdir()
    (home / "benchmarks" / f"{name}.json").write_text(json.dumps(suite, indent=2) + "\n", encoding="utf-8")
    plan = {"name": name, "created_at": timestamp(), "start_commit": commit, "seed": seed, "repeats": repeats,
            "architect": architect, "budget_minutes": budget_minutes, "context": context,
            "settings": {"max_attempts": config.execution.max_attempts,
                         "architect_takeover": config.execution.architect_takeover,
                         "rotate_writers": config.execution.rotate_writers,
                         "executor_timeout_seconds": config.executor.timeout_seconds,
                         "edit_args": config.executor.args},
            "arms": arms, "tasks": len(tasks), "runs": schedule(list(arms), repeats, seed)}
    write_plan(home, plan)
    return plan


def lms_load(model: str, context: int, runner: Runner) -> None:
    """Load exactly one model in LM Studio, so arms never share memory."""
    lms = shutil.which("lms") or str(Path.home() / ".lmstudio" / "bin" / "lms")
    runner.run([lms, "unload", "--all"], Path.home(), 120)
    if model == CONTROL:
        return
    result = runner.run([lms, "load", model, "--context-length", str(context), "-y"], Path.home(), 900)
    if not result.ok:
        raise NightShiftError(f"LM Studio could not load {model}: {(result.stdout + result.stderr)[-400:]}",
                              "inference")


def run_benchmark(home: Path, suite: str) -> int:
    command, environment = worker_command(home, ["benchmark", "run", suite, "--overnight"])
    return subprocess.run(command, env=environment, stdin=subprocess.DEVNULL).returncode


def configure_arm(home: Path, plan: dict, arm: str) -> None:
    config = load(home / "config.yaml")
    model = plan["arms"][arm]
    if model == CONTROL:
        config.execution.max_attempts = 0
        config.execution.architect_takeover = max(plan["settings"]["architect_takeover"], 1)
    else:
        config.executor.model = model
        config.execution.max_attempts = plan["settings"]["max_attempts"]
        config.execution.architect_takeover = plan["settings"]["architect_takeover"]
    save(home / "config.yaml", config)


def run(home: Path, *, hours: float = 0, load_model: Callable[[str, int], None] | None = None,
        benchmark: Callable[[Path, str], int] = run_benchmark, runner: Runner | None = None,
        say: Callable[[str], None] = print) -> list[dict]:
    """Run waiting runs in plan order until none are left or the hours are used. A run that was
    interrupted part-way is marked and run again from the start, on a fresh branch."""
    runner = runner or Runner()
    load_model = load_model or (lambda model, context: lms_load(model, context, runner))
    plan = read_plan(home)
    stop_at = datetime.now(UTC) + timedelta(hours=hours) if hours else None
    finished = []
    for entry in plan["runs"]:
        if entry["status"] == "done":
            continue
        if stop_at and datetime.now(UTC) + timedelta(minutes=plan["budget_minutes"]) > stop_at:
            say("Not enough time left tonight for another full run; the rest wait for the next one.")
            break
        if entry["status"] == "running":
            entry.setdefault("restarts", []).append(entry.pop("started_at", None))
        entry.update(status="running", started_at=timestamp())
        write_plan(home, plan)
        say(f"Run {entry['id']}: loading {plan['arms'][entry['arm']]}")
        load_model(plan["arms"][entry["arm"]], plan["context"])
        configure_arm(home, plan, entry["arm"])
        db = Database(home / "queue.sqlite3")
        before = {shift["id"] for shift in db.shifts()}
        code = benchmark(home, plan["name"])
        shift = next((shift for shift in db.shifts() if shift["id"] not in before), None)
        entry.update(status="done", finished_at=timestamp(), exit_code=code,
                     shift_id=shift["id"] if shift else None, branch=shift["branch"] if shift else None)
        entry["score"] = score(home, plan, entry, runner)
        write_plan(home, plan)
        finished.append(entry)
        say(f"Run {entry['id']}: {entry['score']['tasks_passed']}/{plan['tasks']} tasks pass the hidden tests")
    return finished


def acceptance_files(home: Path, task: int) -> list[Path]:
    folder = home / "acceptance" / str(task)
    return sorted(path.relative_to(folder) for path in folder.rglob("*") if path.is_file())


def score(home: Path, plan: dict, entry: dict, runner: Runner) -> dict:
    """Copy the hidden tests onto the run's branch and run the project's checks. With per-file
    results (the Godot runner) one run scores every task; otherwise each task is run alone."""
    config = load(home / "config.yaml")
    clone = Path(config.project.repository)
    git = Git(runner)
    branch = entry.get("branch") or ""
    try:
        tip = git.run(clone, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").strip() if branch else ""
    except NightShiftError:
        tip = ""  # the run committed nothing: score the snapshot as it was
    revision = tip or plan["start_commit"]
    timeout = config.validation.timeout_seconds
    results = {}
    with_files = {task: acceptance_files(home, task) for task in range(1, plan["tasks"] + 1)}
    scratch = home / "scoring" / entry["id"]

    def checkout(tasks: list[int]) -> Path:
        if scratch.exists():
            git.run(clone, "worktree", "remove", "--force", "--", str(scratch))
        scratch.parent.mkdir(parents=True, exist_ok=True)
        git.run(clone, "worktree", "add", "--detach", "--", str(scratch), revision)
        for task in tasks:
            for name in with_files[task]:
                target = scratch / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(home / "acceptance" / str(task) / name, target)
        return scratch

    try:
        worktree = checkout(list(with_files))
        outcome = validate(runner, worktree, config.validation.commands, timeout)
        output = "\n".join(result.stdout + result.stderr for result in outcome)
        per_file = {path: state == "passed" for state, path in FILE_RESULT.findall(output)}
        hidden = {name.as_posix() for files in with_files.values() for name in files}
        if per_file:
            for task, files in with_files.items():
                tests = [name.as_posix() for name in files if name.as_posix() in per_file]
                results[task] = bool(tests) and all(per_file[name] for name in tests)
            regressions = sorted(name for name, ok in per_file.items() if not ok and name not in hidden)
        else:
            for task in with_files:
                worktree = checkout([task])
                results[task] = all(result.ok for result in validate(
                    runner, worktree, config.validation.commands, timeout))
            regressions = None
    finally:
        if scratch.exists():
            git.run(clone, "worktree", "remove", "--force", "--", str(scratch))
    return {"revision": revision, "tasks": {str(task): ok for task, ok in results.items()},
            "tasks_passed": sum(results.values()), "regressions": regressions}


def export(home: Path) -> list[dict]:
    """One row per finished run: the arm, the hidden-test score and the shift's measures."""
    plan = read_plan(home)
    db = Database(home / "queue.sqlite3")
    shifts = {shift["id"]: shift for shift in db.shifts()}
    rows = []
    for entry in plan["runs"]:
        if entry["status"] != "done":
            continue
        shift = shifts.get(entry.get("shift_id") or "", {})
        metrics = shift.get("metrics", {})
        tasks = []
        for task_id in shift.get("task_ids", []):
            try:
                tasks.append(db.get(task_id))
            except NightShiftError:
                pass
        load_figures = offload(tasks, shift.get("started_at"), shift.get("finished_at")) if tasks else {}
        seconds = load_figures.get("seconds", {})
        score = entry.get("score", {})
        rows.append({
            "run": entry["id"], "arm": entry["arm"], "model": plan["arms"][entry["arm"]], "repeat": entry["repeat"],
            "tasks": plan["tasks"], "hidden_tests_passed": score.get("tasks_passed"),
            "hidden_pass_rate": round(score.get("tasks_passed", 0) / plan["tasks"], 3) if score else None,
            "regressions": None if score.get("regressions") is None else len(score["regressions"]),
            "steps_completed": metrics.get("subtasks", {}).get("completed"),
            "steps_assigned": metrics.get("subtasks", {}).get("assigned"),
            "duration_seconds": metrics.get("duration_seconds"), "attempts": metrics.get("attempts"),
            "first_pass_percent": metrics.get("first_pass_percent"),
            "local_share_percent": load_figures.get("local_utilisation_percent"),
            "local_lines": load_figures.get("local_lines"), "architect_lines": load_figures.get("architect_lines"),
            "architect_calls": metrics.get("architect_calls"), "tokens_per_second": metrics.get("tokens_per_second"),
            **{f"{key}_seconds": value for key, value in seconds.items()},
            "energy_wh": metrics.get("energy_wh"), "stopped": metrics.get("stopped") or "",
        })
    return rows


def status(home: Path) -> dict:
    plan = read_plan(home)
    counts = {}
    for entry in plan["runs"]:
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    upcoming = [entry["id"] for entry in plan["runs"] if entry["status"] != "done"][:5]
    return {"name": plan["name"], "runs": len(plan["runs"]), **counts, "next": upcoming,
            "start_commit": plan["start_commit"][:10], "budget_minutes": plan["budget_minutes"]}
