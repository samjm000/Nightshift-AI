"""Controlled benchmarks: the same tasks, from the same commit, on a fresh branch each time.

A suite records the task definitions, the starting commit, the validation commands and when it
was saved. Each run copies the tasks into the queue pinned to that commit and names its own
branch, so runs with different models or architects never build on each other.
"""
import json
import re
from datetime import date
from pathlib import Path
from uuid import uuid4

from .database import Database, timestamp
from .errors import NightShiftError
from .git_manager import Git
from .process import Runner
from .tasks import State

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


def suite_path(home: Path, name: str) -> Path:
    if not NAME.fullmatch(name):
        raise NightShiftError("Benchmark names use lowercase letters, digits and hyphens (up to 32).",
                              "configuration")
    directory = home / "benchmarks"
    if directory.is_symlink():
        raise NightShiftError("The benchmarks folder must not be a symlink.", "permission")
    return directory / f"{name}.json"


def save_suite(home: Path, db: Database, config, name: str) -> dict:
    pending = db.list(State.PENDING)
    if not pending:
        raise NightShiftError("Queue the benchmark's tasks first, then save them as a suite.", "configuration")
    git = Git(Runner(), home)
    repo = Path(config.project.repository)
    source = config.project.source_ref
    start = git.resolve_base(repo, source) if source else git.base(repo, config.project.protected_branch)
    suite = {
        "name": name, "saved_at": timestamp(), "start_commit": start,
        "repository": config.project.repository, "protected_branch": config.project.protected_branch,
        "validation_commands": config.validation.commands,
        "tasks": [{"description": task.description, "brief": task.report.get("brief", ""),
                   "steps": [step["description"] for step in task.report.get("steps", [])]}
                  for task in pending],
    }
    path = suite_path(home, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(suite, indent=2) + "\n", encoding="utf-8")
    # The queued tasks become the suite; leaving them queued would mix them into the first run.
    for task in pending:
        db.remove(task.id)
    return suite


def load_suite(home: Path, name: str) -> dict:
    path = suite_path(home, name)
    if not path.is_file():
        raise NightShiftError(f"No benchmark suite named {name}.", "configuration")
    return json.loads(path.read_text(encoding="utf-8"))


def suites(home: Path) -> list[dict]:
    directory = home / "benchmarks"
    if not directory.is_dir():
        return []
    found = []
    for path in sorted(directory.glob("*.json")):
        try:
            suite = json.loads(path.read_text(encoding="utf-8"))
            found.append({"name": suite["name"], "tasks": len(suite["tasks"]), "saved_at": suite["saved_at"],
                          "start_commit": suite["start_commit"][:10]})
        except (OSError, ValueError, KeyError):
            continue
    return found


def enqueue(home: Path, db: Database, config, name: str) -> str:
    """Queue a fresh copy of the suite. Returns the run's branch label."""
    suite = load_suite(home, name)
    if db.list(State.PENDING):
        raise NightShiftError("Other tasks are queued. Run or remove them first, so the benchmark measures "
                              "only its own tasks.", "configuration")
    if (suite["repository"], suite["protected_branch"]) != (config.project.repository,
                                                             config.project.protected_branch):
        raise NightShiftError("This suite was saved for a different project.", "configuration")
    if suite["validation_commands"] != config.validation.commands:
        raise NightShiftError("The validation command has changed since the suite was saved, so results "
                              "would not be comparable.", "configuration")
    # With no local attempts the local model never runs, so the branch shouldn't carry its name.
    writer = config.executor.model if config.execution.max_attempts else "architects-only"
    model = re.sub(r"[^a-z0-9]+", "-", (writer or "mock").lower()).strip("-")[:20]
    label = f"bench-{name}-{model}-{date.today().strftime('%m%d')}-{uuid4().hex[:4]}"
    experiment_run_id = ""
    experiment_plan = home / "experiment.json"
    if experiment_plan.is_file():
        try:
            experiment = json.loads(experiment_plan.read_text(encoding="utf-8"))
            running = [entry["id"] for entry in experiment.get("runs", []) if entry.get("status") == "running"]
            experiment_run_id = running[0] if len(running) == 1 else ""
        except (OSError, ValueError, KeyError, TypeError):
            experiment_run_id = ""
    for index, task in enumerate(suite["tasks"], 1):
        extra = {"pinned_base": suite["start_commit"], "benchmark": name,
                 "benchmark_task_index": index, "branch": f"nightshift/{label}"}
        if experiment_run_id:
            extra["experiment_run_id"] = experiment_run_id
        db.add(task["description"], config.project.repository, config.project.protected_branch,
               task["steps"], brief=task["brief"], extra=extra)
    return label
