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
from time import monotonic
from typing import Callable

from .config import Config, load, save
from .database import Database, timestamp
from .errors import NightShiftError
from .git_manager import Git
from .launching import worker_command
from .metrics import offload
from .process import Runner
from .reporting import check_runs
from .test_runner import validate
from .tokens import add as add_tokens

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
CONTROL = "none"
# Per-file results from the built-in Godot test runner.
FILE_RESULT = re.compile(r"^(passed|FAILED)  (\S+\.\w+)$", re.MULTILINE)


def is_pytest(command: list[str]) -> bool:
    """A validation command that runs pytest, directly or as `python -m pytest`."""
    return any(part in {"pytest", "py.test"} or Path(part).name in {"pytest", "py.test"} for part in command)


def _test_file(dotted: str, worktree: Path) -> str | None:
    """The repo-relative file a JUnit classname such as `pkg.tests.test_x.TestCase` came from."""
    parts = [part for part in dotted.split(".") if part]
    for end in range(len(parts), 0, -1):
        candidate = Path(*parts[:end]).with_suffix(".py")
        if (worktree / candidate).is_file():
            return candidate.as_posix()
    return None


def pytest_cases(report: Path, worktree: Path) -> dict[str, list[int]]:
    """Per-file [passed, total] test cases from pytest's --junitxml report. Skips count as passed;
    a file that failed to import is one errored case named after the module. Unreadable or missing
    reports give {}. Scoring asks for the xunit1 format, whose cases carry their file path."""
    import xml.etree.ElementTree as ElementTree
    try:
        root = ElementTree.parse(report).getroot()
    except (OSError, ElementTree.ParseError):
        return {}
    files: dict[str, list[int]] = {}
    for case in root.iter("testcase"):
        name = case.get("file") or _test_file(case.get("classname") or case.get("name") or "", worktree)
        if not name:
            continue
        name = Path(name).as_posix()
        broken = case.find("failure") is not None or case.find("error") is not None
        counts = files.setdefault(name, [0, 0])
        counts[0] += not broken
        counts[1] += 1
    return files


def pytest_files(report: Path, worktree: Path) -> dict[str, bool]:
    """Per-file results: a file passes when none of its test cases failed or errored."""
    return {name: passed == total for name, (passed, total) in pytest_cases(report, worktree).items()}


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
    # The attempt settings come from the user's config, so the experiment runs as their nights do.
    for setting in ("max_attempts", "architect_takeover", "rotate_writers"):
        setattr(config.execution, setting, getattr(source_config.execution, setting))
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
                         "edit_args": config.executor.args, "local_editor": config.executor.editor},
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


def _local_start_time(value: str) -> str | None:
    try:
        return datetime.fromisoformat(value).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return None


def _mains_power(runner: Runner) -> bool | None:
    """Read macOS power state when available; None means the host did not report it."""
    command = shutil.which("pmset")
    if not command or not hasattr(runner, "run"):
        return None
    try:
        result = runner.run([command, "-g", "batt"], Path.home(), 10)
    except (NightShiftError, OSError):
        return None
    if not result.ok:
        return None
    source = re.search(r"Now drawing from '([^']+)'", result.stdout, re.I)
    if not source:
        return None
    state = source.group(1).lower()
    if state == "ac power":
        return True
    if state == "battery power":
        return False
    return None


# What a NightShift run exits with when it is stopped (Ctrl+C or `nightshift stop`).
INTERRUPTED_EXIT = 130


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
        if entry["status"] in {"running", "interrupted"}:
            entry.setdefault("restarts", []).append(entry.pop("started_at", None))
        started_at = timestamp()
        entry.update(status="running", started_at=started_at,
                     local_start_time=_local_start_time(started_at), mains_power=_mains_power(runner))
        write_plan(home, plan)
        say(f"Run {entry['id']}: loading {plan['arms'][entry['arm']]}")
        load_started = monotonic()
        try:
            load_model(plan["arms"][entry["arm"]], plan["context"])
        finally:
            entry["model_load_seconds"] = round(max(0.0, monotonic() - load_started), 3)
            write_plan(home, plan)
        configure_arm(home, plan, entry["arm"])
        db = Database(home / "queue.sqlite3")
        before = {shift["id"] for shift in db.shifts()}
        code = benchmark(home, plan["name"])
        if code == INTERRUPTED_EXIT:
            # Stopped by the user: this run starts again from scratch next time, and no other starts now.
            entry["status"] = "interrupted"
            write_plan(home, plan)
            say(f"Run {entry['id']} was stopped; it starts again from the beginning next time.")
            break
        shift = next((shift for shift in db.shifts() if shift["id"] not in before), None)
        finished_at = timestamp()
        entry.update(status="done", finished_at=finished_at, exit_code=code,
                     shift_id=shift["id"] if shift else None, branch=shift["branch"] if shift else None,
                     execution_started_at=shift.get("started_at") if shift else None)
        overhead = _readiness_overhead(home, entry.get("started_at"), finished_at)
        entry["overhead_calls"] = overhead[0]
        entry["overhead_tokens"] = overhead[1]
        score_started = monotonic()
        entry["score"] = score(home, plan, entry, runner)
        entry["scoring_seconds"] = round(max(0.0, monotonic() - score_started), 3)
        write_plan(home, plan)
        finished.append(entry)
        say(f"Run {entry['id']}: {entry['score']['tasks_passed']}/{plan['tasks']} tasks pass the hidden tests")
    return finished


def acceptance_files(home: Path, task: int) -> list[Path]:
    folder = home / "acceptance" / str(task)
    return sorted(path.relative_to(folder) for path in folder.rglob("*") if path.is_file())


def score(home: Path, plan: dict, entry: dict, runner: Runner) -> dict:
    """Copy the hidden tests onto the run's branch and run the project's checks. With per-file
    results (the Godot runner, or pytest's JUnit report) one run scores every task and finds
    regressions; otherwise each task is run alone."""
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

    report = scratch.with_name(f"{entry['id']}-junit.xml")
    hidden_report = scratch.with_name(f"{entry['id']}-hidden-junit.xml")
    junit = ["-o", "junit_family=xunit1"]
    commands = [[*command, *junit, f"--junitxml={report}"] if is_pytest(command) else command
                for command in config.validation.commands]
    pytest_command = next((command for command in config.validation.commands if is_pytest(command)), None)
    hidden = {name.as_posix() for files in with_files.values() for name in files}
    hidden_tests = sorted(name for name in hidden if Path(name).suffix == ".py" and Path(name).name.startswith("test"))
    criteria: dict[int, list[int]] | None = None
    try:
        for stale in (report, hidden_report):
            stale.unlink(missing_ok=True)
        worktree = checkout(list(with_files))
        outcome = validate(runner, worktree, commands, timeout)
        output = "\n".join(result.stdout + result.stderr for result in outcome)
        per_file = {path: state == "passed" for state, path in FILE_RESULT.findall(output)}
        if not per_file:
            per_file = pytest_files(report, worktree)
        if pytest_command and hidden_tests:
            # The hidden tests by path, so they run wherever a solution moved the project's own
            # tests (an explicit path overrides the project's testpaths).
            validate(runner, worktree, [[*pytest_command, *junit, f"--junitxml={hidden_report}", *hidden_tests]],
                     timeout)
            cases = {name: counts for name, counts in pytest_cases(hidden_report, worktree).items() if name in hidden}
            per_file.update({name: passed == total for name, (passed, total) in cases.items()})
            criteria = {task: [sum(cases.get(name.as_posix(), [0, 0])[0] for name in files),
                               sum(cases.get(name.as_posix(), [0, 0])[1] for name in files)]
                        for task, files in with_files.items()}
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
            "tasks_passed": sum(results.values()), "regressions": regressions,
            "criteria": {str(task): counts for task, counts in criteria.items()} if criteria else None}


TOKEN_COLUMNS = {
    "input": "input", "cached": "cached_read", "cache_write": "cache_write",
    "output": "output", "reasoning": "reasoning", "total": "total",
}


def _token_columns(prefix: str, counts: dict | None) -> dict:
    return {f"{label}_tokens" if prefix == "total" else f"{prefix}_{label}_tokens":
            counts.get(key) if counts else None
            for key, label in TOKEN_COLUMNS.items()}


def _task_tokens(task) -> dict:
    report = task.report
    planning = add_tokens(*(call.get("tokens") for call in report.get("architect_calls", [])))
    writing = add_tokens(*(attempt.get("architect_tokens") for attempt in report.get("attempts", [])))
    return {"planning": planning, "writing": writing, "total": add_tokens(planning, writing)}


def _call_stats(tasks: list) -> dict:
    calls = [call for task in tasks for call in task.report.get("architect_calls", [])]
    return {"failed_architect_calls": sum(call.get("outcome") == "failed" for call in calls),
            "architect_retries": sum(call.get("retry_index", 0) > 0 for call in calls)}


def _readiness_overhead(home: Path, start: str | None, end: str | None) -> tuple[int, dict | None]:
    try:
        records = json.loads((home / "architect-overhead.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0, None
    if not isinstance(records, list):
        return 0, None
    selected = [record for record in records if isinstance(record, dict) and record.get("phase") == "readiness"
                and (not start or record.get("time", "") >= start)
                and (not end or record.get("time", "") <= end)]
    return len(selected), add_tokens(*(record.get("tokens") for record in selected))


def _run_tasks(db: Database, plan: dict, entry: dict, shift: dict) -> list:
    tasks = db.list()
    run_id = entry.get("id")
    found = [task for task in tasks if task.report.get("experiment_run_id") == run_id]
    if not found:
        branch = entry.get("branch") or shift.get("branch")
        if branch:
            found = [task for task in tasks if task.report.get("benchmark") == plan["name"]
                     and task.report.get("branch") == branch]
    if not found:
        found = [db.get(task_id) for task_id in shift.get("task_ids", [])]
    return sorted(found, key=lambda task: (task.report.get("benchmark_task_index", 10**9), task.created_at, task.id))


def _task_index(task, fallback: int) -> int:
    value = task.report.get("benchmark_task_index")
    return value if type(value) is int and value > 0 else fallback


def _seconds(start: str | None, end: str | None) -> float | None:
    try:
        return max(0.0, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
    except (TypeError, ValueError):
        return None


def _task_start(task) -> str | None:
    timeline = task.report.get("timeline", [])
    planning = [event.get("time") for event in timeline
                if event.get("state") == "planning" and event.get("time")]
    if planning:
        return min(planning)
    times = [item.get("started_at") for item in task.report.get("attempts", []) if item.get("started_at")]
    times += [item.get("started_at") for item in task.report.get("architect_calls", [])
              if item.get("started_at")]
    return min(times) if times else None


def _commit_events(task) -> list[dict]:
    events = task.report.get("accepted_commits", [])
    return sorted((event for event in events if event.get("time")), key=lambda event: event["time"])


def _working_seconds(task, end: str | None) -> float | None:
    report = task.report
    seconds = report.get("elapsed_seconds")
    if seconds is None:
        return None
    if report.get("active_since") and end:
        extra = _seconds(report["active_since"], end)
        seconds += extra or 0
    return round(seconds, 3)


def _duration_breakdown(attempts: list[dict], calls: list[dict], wall: float | None) -> dict:
    local = [attempt for attempt in attempts if attempt.get("by", "local") == "local"]
    architect = [attempt for attempt in attempts if attempt.get("by", "local") != "local"]
    kept = {"passed", "incomplete"}
    local_time = lambda attempt: (attempt.get("executor") or {}).get("duration_seconds", 0) or 0
    local_kept = sum(local_time(attempt) for attempt in local if attempt.get("outcome") in kept)
    local_wasted = sum(local_time(attempt) for attempt in local if attempt.get("outcome") not in kept)
    planning = sum(call.get("seconds", 0) or 0 for call in calls)
    writing = sum(local_time(attempt) for attempt in architect)
    checks = sum(test.get("duration_seconds", 0) or 0 for attempt in attempts
                 for test in check_runs(attempt))
    known = local_kept + local_wasted + planning + writing + checks
    other = max(0.0, wall - known) if wall is not None else None
    return {"local_kept_seconds": round(local_kept, 3), "local_wasted_seconds": round(local_wasted, 3),
            "architect_planning_seconds": round(planning, 3), "architect_writing_seconds": round(writing, 3),
            "checks_seconds": round(checks, 3), "other_seconds": round(other, 3) if other is not None else None}


def _local_speed(attempts: list[dict]) -> dict:
    local = [attempt for attempt in attempts if attempt.get("by", "local") == "local"]
    prompt = [attempt.get("tokens", {}).get("sent") for attempt in local
              if attempt.get("tokens", {}).get("sent") is not None]
    generated = [attempt.get("tokens", {}).get("received") for attempt in local
                 if attempt.get("tokens", {}).get("received") is not None]
    seconds = sum((attempt.get("executor") or {}).get("duration_seconds", 0) or 0 for attempt in local)
    return {"local_prompt_tokens": sum(prompt) if prompt else None,
            "local_generated_tokens": sum(generated) if generated else None,
            "local_tokens_per_second": round(sum(generated) / seconds, 2) if generated and seconds else None,
            # Aider/LM Studio do not currently expose TTFT in the stored attempt result.
            "local_time_to_first_token_seconds": None}


def _accepted_lines(attempts: list[dict]) -> tuple[int | None, int | None]:
    kept = [attempt for attempt in attempts if (attempt.get("outcome") in {"passed", "incomplete"}
                                                or attempt.get("standing_kept"))
            and attempt.get("lines") is not None]
    if not kept:
        return None, None
    count = lambda attempt: (attempt.get("lines", {}).get("added", 0) or 0) + \
        (attempt.get("lines", {}).get("removed", 0) or 0)
    return (sum(count(attempt) for attempt in kept if attempt.get("by", "local") == "local"),
            sum(count(attempt) for attempt in kept if attempt.get("by", "local") != "local"))


def _operation_lines(attempts: list[dict]) -> int:
    """Lines NightShift's own file operations (copies, moves, deletions) changed in kept work:
    credited to neither the local model nor the architect."""
    return sum((attempt["operation_lines"].get("added", 0) or 0) + (attempt["operation_lines"].get("removed", 0) or 0)
               for attempt in attempts if (attempt.get("outcome") in {"passed", "incomplete"}
                                           or attempt.get("standing_kept"))
               and attempt.get("operation_lines"))


def _task_timing(task, run_end: str | None, *, step_index: int | None = None) -> dict:
    report = task.report if task else {}
    all_attempts = report.get("attempts", [])
    all_calls = report.get("architect_calls", [])
    attempts = [item for item in all_attempts if step_index is None or (item.get("step") or 1) == step_index]
    calls = [item for item in all_calls if step_index is None or (item.get("step") or 1) == step_index]

    if step_index is None:
        start = _task_start(task) if task else None
        commits = _commit_events(task) if task else []
        end = commits[-1]["time"] if commits else None
        status = str(task.status) if task else "not_reached"
        censored = status in {"pending", "planning", "implementing", "validating", "interrupted"}
        span_end = end or (run_end if start and censored else None)
        working = _working_seconds(task, run_end) if task else None
    else:
        step = (report.get("steps", [])[step_index - 1]
                if step_index <= len(report.get("steps", [])) else {})
        events = [item.get("started_at") for item in attempts + calls if item.get("started_at")]
        start = min(events) if events else None
        end = step.get("commit_at")
        accepted_at = end or step.get("completed_at")
        censored = not bool(accepted_at) and bool(start)
        span_end = accepted_at or (run_end if censored else None)
        working = _seconds(start, span_end) if start else None

    wall_end = span_end if step_index is not None else end
    wall = _seconds(start, wall_end) if start and wall_end else None
    censor_end = (run_end if status in {"pending", "planning", "implementing", "validating"} else
                  (task.updated_at if task else None)) if step_index is None else run_end
    censored_wall = _seconds(start, censor_end) if start and censored else None
    green_times = [item.get("finished_at") for item in attempts
                   if item.get("outcome") in {"passed", "incomplete"} and item.get("finished_at")]
    first_green = min(green_times) if green_times else None
    first_green_seconds = _seconds(start, first_green) if start and first_green else None
    final_commit_seconds = _seconds(start, end) if start and end else None
    line_local, line_architect = _accepted_lines(attempts)
    breakdown = _duration_breakdown(attempts, calls, wall if wall is not None else censored_wall)

    output_tokens = sum((call.get("tokens") or {}).get("output", 0) or 0 for call in calls
                        if (call.get("tokens") or {}).get("output") is not None)
    architect_seconds = sum(call.get("seconds", 0) or 0 for call in calls)
    return {
        "task_wall_seconds": round(wall, 3) if wall is not None else None,
        "task_working_seconds": working,
        "censored_time_seconds": round(censored_wall, 3) if censored_wall is not None else None,
        "first_green_seconds": round(first_green_seconds, 3) if first_green_seconds is not None else None,
        "final_accepted_commit_seconds": round(final_commit_seconds, 3)
        if final_commit_seconds is not None else None,
        **breakdown, "local_accepted_lines": line_local, "architect_accepted_lines": line_architect,
        **_local_speed(attempts),
        "architect_output_tokens_per_second": round(output_tokens / architect_seconds, 2)
        if output_tokens and architect_seconds else None,
        "first_green_at": first_green, "final_commit_at": end,
        "span_start": start, "span_end": span_end,
    }


def _incident_summary(tasks: list) -> dict:
    failed = {}
    handovers = {}
    for task in tasks:
        for call in task.report.get("architect_calls", []):
            if call.get("outcome") == "failed":
                kind = call.get("error_kind") or "unknown"
                failed[kind] = failed.get(kind, 0) + 1
        for event in task.report.get("handovers", []):
            reason = event.get("reason") or "unknown"
            handovers[reason] = handovers.get(reason, 0) + 1
    return {"failed_calls": sum(failed.values()), "failed_call_kinds": failed,
            "handovers": sum(handovers.values()), "handover_reasons": handovers}


def _execution_start(entry: dict) -> str | None:
    return entry.get("execution_started_at") or entry.get("started_at")


def _architect_speed(tasks: list) -> float | None:
    calls = [call for task in tasks for call in task.report.get("architect_calls", [])]
    output = sum((call.get("tokens") or {}).get("output", 0) or 0 for call in calls
                 if (call.get("tokens") or {}).get("output") is not None)
    seconds = sum(call.get("seconds", 0) or 0 for call in calls)
    return round(output / seconds, 2) if output and seconds else None


def _cumulative_pass_curve(entry: dict, tasks: dict, scores: dict) -> tuple[list[dict], int]:
    events = []
    missing = 0
    start = _execution_start(entry)
    for index, task in tasks.items():
        if scores.get(str(index)) is not True:
            continue
        commits = _commit_events(task)
        if not commits:
            missing += 1
            continue
        elapsed = _seconds(start, commits[-1]["time"])
        if elapsed is not None:
            events.append((elapsed, index))
    events.sort()
    curve = []
    for count, (elapsed, index) in enumerate(events, 1):
        curve.append({"task_index": index, "elapsed_seconds": round(elapsed, 3), "cumulative_passes": count})
    return curve, missing


def export(home: Path, *, per_task: bool = False, per_step: bool = False) -> list[dict]:
    """One row per finished run: the arm, the hidden-test score and the shift's measures."""
    if per_task and per_step:
        raise NightShiftError("Choose either --per-task or --per-step.", "configuration")
    if per_task:
        return export_tasks(home)
    if per_step:
        return export_steps(home)
    plan = read_plan(home)
    db = Database(home / "queue.sqlite3")
    shifts = {shift["id"]: shift for shift in db.shifts()}
    rows = []
    for entry in plan["runs"]:
        if entry["status"] != "done":
            continue
        shift = shifts.get(entry.get("shift_id") or "", {})
        metrics = shift.get("metrics", {})
        tasks = _run_tasks(db, plan, entry, shift)
        load_figures = offload(tasks, shift.get("started_at"), shift.get("finished_at")) if tasks else {}
        seconds = load_figures.get("seconds", {})
        score = entry.get("score", {})
        token_metrics = metrics.get("architect_tokens", {})
        planning, writing = token_metrics.get("planning"), token_metrics.get("writing")
        overhead = entry.get("overhead_tokens")
        total_tokens = add_tokens(planning, writing, overhead)
        wall_seconds = metrics.get("duration_seconds")
        known_seconds = sum(seconds.get(key, 0) or 0 for key in
                            ("local_kept", "local_wasted", "architect_planning", "architect_writing", "checks"))
        other_seconds = max(0.0, wall_seconds - known_seconds) if wall_seconds is not None else None
        indexed_tasks = {_task_index(task, offset): task for offset, task in enumerate(tasks, 1)}
        curve, missing_pass_times = _cumulative_pass_curve(entry, indexed_tasks, score.get("tasks", {}))
        rows.append({
            "run": entry["id"], "arm": entry["arm"], "model": plan["arms"][entry["arm"]], "repeat": entry["repeat"],
            "tasks": plan["tasks"], "hidden_tests_passed": score.get("tasks_passed"),
            "hidden_criteria_passed": sum(c[0] for c in (score.get("criteria") or {}).values()) if score.get("criteria") else None,
            "hidden_criteria_total": sum(c[1] for c in (score.get("criteria") or {}).values()) if score.get("criteria") else None,
            "hidden_pass_rate": round(score.get("tasks_passed", 0) / plan["tasks"], 3) if score else None,
            "regressions": None if score.get("regressions") is None else len(score["regressions"]),
            "steps_completed": metrics.get("subtasks", {}).get("completed"),
            "steps_assigned": metrics.get("subtasks", {}).get("assigned"),
            "duration_seconds": metrics.get("duration_seconds"), "attempts": metrics.get("attempts"),
            "model_load_seconds": entry.get("model_load_seconds"), "scoring_seconds": entry.get("scoring_seconds"),
            "execution_started_at": _execution_start(entry),
            "local_start_time": entry.get("local_start_time"), "mains_power": entry.get("mains_power"),
            "architect_incident_summary": json.dumps(_incident_summary(tasks), separators=(",", ":")),
            "architect_output_tokens_per_second": _architect_speed(tasks),
            "cumulative_pass_curve": json.dumps(curve, separators=(",", ":")),
            "passes_without_commit_time": missing_pass_times,
            "first_pass_percent": metrics.get("first_pass_percent"),
            "local_share_percent": load_figures.get("local_utilisation_percent"),
            "local_lines": load_figures.get("local_lines"), "architect_lines": load_figures.get("architect_lines"),
            "architect_calls": metrics.get("architect_calls"), "tokens_per_second": metrics.get("tokens_per_second"),
            **_call_stats(tasks),
            "overhead_calls": entry.get("overhead_calls", 0),
            **_token_columns("planning", planning), **_token_columns("writing", writing),
            **_token_columns("overhead", overhead), **_token_columns("total", total_tokens),
            **{f"{key}_seconds": value for key, value in seconds.items()},
            "other_seconds": round(other_seconds, 3) if other_seconds is not None else None,
            "energy_wh": metrics.get("energy_wh"), "stopped": metrics.get("stopped") or "",
        })
    return rows


def export_tasks(home: Path) -> list[dict]:
    """One row per experiment run and suite task, including tasks that were never reached."""
    plan = read_plan(home)
    db = Database(home / "queue.sqlite3")
    shifts = {shift["id"]: shift for shift in db.shifts()}
    try:
        task_specs = json.loads((home / "benchmarks" / f"{plan['name']}.json").read_text(
            encoding="utf-8"))["tasks"]
    except (OSError, ValueError, KeyError):
        task_specs = []
    rows = []
    for entry in plan["runs"]:
        if entry["status"] != "done":
            continue
        shift = shifts.get(entry.get("shift_id") or "", {})
        tasks = {_task_index(task, offset): task for offset, task in enumerate(
            _run_tasks(db, plan, entry, shift), 1)}
        score = entry.get("score", {}).get("tasks", {})
        criteria = entry.get("score", {}).get("criteria") or {}
        for index in range(1, plan["tasks"] + 1):
            task = tasks.get(index)
            status = ("not_reached" if task is None or task.status in {
                "pending", "planning", "implementing", "validating", "interrupted"} else
                "done" if str(task.status) == "completed" else "failed")
            counts = _task_tokens(task) if task else {phase: None for phase in ("planning", "writing", "total")}
            timing = _task_timing(task, shift.get("finished_at"))
            attempts = task.report.get("attempts", []) if task else []
            calls = task.report.get("architect_calls", []) if task else []
            steps = task.report.get("steps", []) if task else []
            declared_steps = (task_specs[index - 1].get("steps", [])
                              if index <= len(task_specs) and isinstance(task_specs[index - 1], dict) else [])
            local_lines, architect_lines = timing["local_accepted_lines"], timing["architect_accepted_lines"]
            hidden_pass_at = _seconds(_execution_start(entry), timing["final_commit_at"])
            rows.append({
                "run": entry["id"], "arm": entry["arm"], "model": plan["arms"][entry["arm"]],
                "repeat": entry["repeat"], "task_index": index,
                "hidden_test_passed": score.get(str(index)),
                "hidden_criteria_passed": criteria.get(str(index), [None, None])[0],
                "hidden_criteria_total": criteria.get(str(index), [None, None])[1],
                "final_status": status,
                "censored": status == "not_reached",
                "time_spent_so_far_seconds": timing["task_working_seconds"] if status == "not_reached" else None,
                "hidden_pass_at_seconds": round(hidden_pass_at, 3) if hidden_pass_at is not None else None,
                "steps_planned": max(len(steps), len(declared_steps)),
                "steps_completed": sum(bool(step.get("completed_at")) for step in steps),
                # Steps the architect resized into smaller ones once they proved too big.
                "steps_resized": sum(bool(step.get("resized_into")) for step in steps),
                "attempts": len(attempts),
                "local_attempts": sum(attempt.get("by", "local") == "local" for attempt in attempts),
                "architect_takeovers": sum(attempt.get("by", "local") != "local" for attempt in attempts),
                "architect_calls": len(calls),
                "routine_calls": sum(not call.get("corrective") for call in calls),
                "corrective_calls": sum(bool(call.get("corrective")) for call in calls),
                "failed_architect_calls": sum(call.get("outcome") == "failed" for call in calls),
                "architect_retries": sum(call.get("retry_index", 0) > 0 for call in calls),
                **{key: timing[key] for key in (
                    "task_wall_seconds", "task_working_seconds", "censored_time_seconds",
                    "first_green_seconds", "final_accepted_commit_seconds", "local_kept_seconds",
                    "local_wasted_seconds", "architect_planning_seconds", "architect_writing_seconds",
                    "checks_seconds", "other_seconds", "local_prompt_tokens", "local_generated_tokens",
                    "local_tokens_per_second", "local_time_to_first_token_seconds",
                    "architect_output_tokens_per_second", "first_green_at", "final_commit_at")},
                "local_accepted_lines": local_lines,
                "gemma_accepted_lines": local_lines if "gemma" in str(plan["arms"][entry["arm"]]).lower() else None,
                "architect_accepted_lines": architect_lines,
                "file_operation_lines": _operation_lines(attempts),
                **_token_columns("planning", counts["planning"]),
                **_token_columns("writing", counts["writing"]),
                **_token_columns("total", counts["total"]),
            })
    return rows


def export_steps(home: Path) -> list[dict]:
    """One row per experiment run, suite task, and recorded step."""
    plan = read_plan(home)
    db = Database(home / "queue.sqlite3")
    shifts = {shift["id"]: shift for shift in db.shifts()}
    try:
        task_specs = json.loads((home / "benchmarks" / f"{plan['name']}.json").read_text(
            encoding="utf-8"))["tasks"]
    except (OSError, ValueError, KeyError):
        task_specs = []
    rows = []
    for entry in plan["runs"]:
        if entry["status"] != "done":
            continue
        shift = shifts.get(entry.get("shift_id") or "", {})
        tasks = {_task_index(task, offset): task for offset, task in enumerate(
            _run_tasks(db, plan, entry, shift), 1)}
        score = entry.get("score", {}).get("tasks", {})
        for task_index in range(1, plan["tasks"] + 1):
            task = tasks.get(task_index)
            step_records = task.report.get("steps", []) if task else []
            declared_steps = (task_specs[task_index - 1].get("steps", [])
                              if task_index <= len(task_specs) and isinstance(task_specs[task_index - 1], dict) else [])
            step_count = max(len(step_records), len(declared_steps), 1)
            task_timing = _task_timing(task, shift.get("finished_at"))
            for step_index in range(1, step_count + 1):
                calls = [call for call in (task.report.get("architect_calls", []) if task else [])
                         if (call.get("step") or 1) == step_index]
                attempts = [attempt for attempt in (task.report.get("attempts", []) if task else [])
                            if (attempt.get("step") or 1) == step_index]
                planning = add_tokens(*(call.get("tokens") for call in calls))
                writing = add_tokens(*(attempt.get("architect_tokens") for attempt in attempts))
                timing = _task_timing(task, shift.get("finished_at"), step_index=step_index)
                step_record = (step_records[step_index - 1] if step_index <= len(step_records) else {})
                step_lines_local, step_lines_architect = _accepted_lines(attempts)
                step_hidden_pass_at = _seconds(_execution_start(entry), timing["final_commit_at"])
                rows.append({
                    "run": entry["id"], "arm": entry["arm"], "model": plan["arms"][entry["arm"]],
                    "repeat": entry["repeat"], "task_index": task_index, "step_index": step_index,
                    "hidden_test_passed": score.get(str(task_index)),
                    "final_status": "not_reached" if task is None else
                    "done" if str(task.status) == "completed" else
                    "failed" if str(task.status) in {"failed", "blocked", "written_off"} else "not_reached",
                    "censored": task is None or str(task.status) not in {"completed", "failed", "blocked", "written_off"},
                    "step_description": (step_records[step_index - 1].get("description") if
                                         step_index <= len(step_records) else
                                         declared_steps[step_index - 1] if step_index <= len(declared_steps) else ""),
                    "steps_planned": max(len(step_records), len(declared_steps)),
                    "steps_completed": sum(bool(step.get("completed_at")) for step in step_records),
                    "step_depth": (step_records[step_index - 1].get("depth", 0)
                                   if step_index <= len(step_records) else 0),
                    "step_resized_into": (step_records[step_index - 1].get("resized_into")
                                          if step_index <= len(step_records) else None),
                    "attempts": len(attempts), "local_attempts": sum(a.get("by", "local") == "local" for a in attempts),
                    "architect_takeovers": sum(a.get("by", "local") != "local" for a in attempts),
                    "architect_calls": len(calls), "routine_calls": sum(not c.get("corrective") for c in calls),
                    "corrective_calls": sum(bool(c.get("corrective")) for c in calls),
                    "failed_architect_calls": sum(c.get("outcome") == "failed" for c in calls),
                    "architect_retries": sum(c.get("retry_index", 0) > 0 for c in calls),
                    "task_wall_seconds": task_timing["task_wall_seconds"],
                    "task_working_seconds": task_timing["task_working_seconds"],
                    "step_wall_seconds": timing["task_wall_seconds"],
                    "step_working_seconds": timing["task_working_seconds"],
                    "time_spent_so_far_seconds": timing["task_working_seconds"]
                    if task is not None and str(task.status) in {
                        "pending", "planning", "implementing", "validating", "interrupted"} else None,
                    "censored_time_seconds": timing["censored_time_seconds"],
                    "first_green_seconds": timing["first_green_seconds"],
                    "final_accepted_commit_seconds": timing["final_accepted_commit_seconds"],
                    "hidden_pass_at_seconds": round(step_hidden_pass_at, 3)
                    if score.get(str(task_index)) is True and step_index == max(1, len(step_records))
                    and step_hidden_pass_at is not None else None,
                    **{key: timing[key] for key in (
                        "local_kept_seconds", "local_wasted_seconds", "architect_planning_seconds",
                        "architect_writing_seconds", "checks_seconds", "other_seconds",
                        "local_prompt_tokens", "local_generated_tokens", "local_tokens_per_second",
                        "local_time_to_first_token_seconds", "architect_output_tokens_per_second",
                        "first_green_at", "final_commit_at")},
                    "local_accepted_lines": step_lines_local,
                    "gemma_accepted_lines": step_lines_local
                    if "gemma" in str(plan["arms"][entry["arm"]]).lower() else None,
                    "architect_accepted_lines": step_lines_architect,
                    "file_operation_lines": _operation_lines(attempts),
                    "changed_files": json.dumps(step_record.get("files", []), separators=(",", ":")),
                    "changed_file_sizes_bytes": json.dumps(step_record.get("file_sizes", {}), separators=(",", ":")),
                    **_token_columns("planning", planning), **_token_columns("writing", writing),
                    **_token_columns("total", add_tokens(planning, writing)),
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
