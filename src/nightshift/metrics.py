"""Benchmark metrics for one shift, worked out only from what was recorded.

A unit of work is a checklist step, or the whole task when it has no checklist. Anything that
was not measured is None, which reports show as "unavailable"; nothing here is estimated by a
model. Badges follow mechanically from these numbers.
"""
from dataclasses import replace
from datetime import datetime

from .reporting import check_runs, task_tokens
from .tasks import Task

# Attempts that ended without passing: tests failed, or the model edited nothing.
FAILED = {"failed", "no_changes"}
# Why an attempt or task stopped: the model's doing, or the environment's.
MODEL_KINDS = {"attempt_limit", "protocol", "architect", "permission"}
ENVIRONMENT_KINDS = {"inference", "dependency", "transient", "timeout", "rate_limit", "authentication",
                     "git", "github", "runtime", "interrupted", "configuration"}
NIGHT_OWL_SECONDS = 8 * 3600


def seconds_between(start: str | None, end: str | None) -> float:
    if not start or not end:
        return 0.0
    return max(0.0, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())


def units(task: Task) -> list[dict]:
    """Each unit: whether it finished, and the attempts it took."""
    attempts = task.report.get("attempts", [])
    steps = task.report.get("steps", [])
    if not steps:
        return [{"done": task.status == "completed", "attempts": attempts}]
    return [{"done": bool(step.get("completed_at")),
             "attempts": [attempt for attempt in attempts if attempt.get("step") == index]}
            for index, step in enumerate(steps, 1)]


def percent(part: float, whole: float) -> float | None:
    return round(100 * part / whole, 1) if whole else None


# Attempts whose work was kept: passed and accepted, or passed and kept to build on.
KEPT = {"passed", "incomplete"}


def utilisation(tasks: list[Task]) -> dict:
    """How much of the work the local model did itself, rather than the architect writing it.

    Counted from accepted work only: lines changed by attempts that passed validation, credited
    to whoever wrote each attempt. Older records without line counts fall back to counting kept
    attempts."""
    attempts = [attempt for task in tasks for attempt in task.report.get("attempts", [])]
    is_local = lambda attempt: attempt.get("by", "local") == "local"
    kept = [attempt for attempt in attempts if attempt.get("outcome") in KEPT]
    size = lambda attempt: (attempt.get("lines") or {}).get("added", 0) + (attempt.get("lines") or {}).get("removed", 0)
    # Failed attempts whose edits stood in a step that was accepted count for their writer too.
    measured = [attempt for attempt in attempts if (attempt.get("outcome") in KEPT or attempt.get("standing_kept"))
                and attempt.get("lines") is not None]
    local_lines = sum(size(attempt) for attempt in measured if is_local(attempt))
    all_lines = sum(size(attempt) for attempt in measured)
    done = [unit for task in tasks for unit in units(task) if unit["done"] and unit["attempts"]]
    local_attempts = [attempt for attempt in attempts if is_local(attempt)]
    code_percent = percent(local_lines, all_lines) if measured and all_lines else None
    kept_percent = percent(sum(1 for attempt in kept if is_local(attempt)), len(kept))
    return {
        "local_utilisation_percent": code_percent if code_percent is not None else kept_percent,
        "local_code_percent": code_percent,
        "local_lines": local_lines if measured else None,
        "architect_lines": all_lines - local_lines if measured else None,
        "local_kept_percent": kept_percent,
        "local_steps": sum(1 for unit in done if all(is_local(attempt) for attempt in unit["attempts"])),
        "steps_with_attempts": len(done),
        "local_steps_percent": percent(sum(1 for unit in done if all(is_local(a) for a in unit["attempts"])), len(done)),
        "local_pass_percent": percent(sum(1 for attempt in local_attempts if attempt.get("outcome") in KEPT),
                                      len(local_attempts)),
    }


def within(time: str | None, start: str | None, end: str | None) -> bool:
    return bool(time) and (not start or time >= start) and (not end or time <= end)


def offload(tasks: list[Task], start: str | None = None, end: str | None = None) -> dict:
    """Who did the night's work, for the finish screen's charts: the accepted code by writer, and
    where the time went, including local attempts that were thrown away. Only attempts and
    architect calls between start and end count, so a retried task's earlier nights don't."""
    attempts = [attempt for task in tasks for attempt in task.report.get("attempts", [])
                if within(attempt.get("started_at"), start, end)]
    calls = [call for task in tasks for call in task.report.get("architect_calls", [])
             if within(call.get("time"), start, end)]
    picked = [replace(task, report={**task.report, "attempts": [a for a in task.report.get("attempts", [])
                                                                 if a in attempts]}) for task in tasks]
    figures = utilisation(picked)
    run_time = lambda attempt: (attempt.get("executor") or {}).get("duration_seconds", 0) or 0
    local = [attempt for attempt in attempts if attempt.get("by", "local") == "local"]
    return {
        **figures,
        "seconds": {
            "local_kept": round(sum(run_time(a) for a in local if a.get("outcome") in KEPT), 1),
            "local_wasted": round(sum(run_time(a) for a in local if a.get("outcome") not in KEPT), 1),
            "architect_planning": round(sum(call.get("seconds", 0) for call in calls), 1),
            "architect_writing": round(sum(run_time(a) for a in attempts if a.get("by", "local") != "local"), 1),
            "checks": round(sum(test.get("duration_seconds", 0) for a in attempts for test in check_runs(a)), 1),
        },
        "attempts": {"local": len(local), "architect": len(attempts) - len(local)},
    }


def offload_lines(figures: dict) -> list[str]:
    """The same, in words, for the morning report."""
    seconds = figures["seconds"]
    total = sum(seconds.values())
    if not total:
        return []
    hours = lambda value: f"{value / 3600:.1f} h"
    share = lambda value: f"{round(100 * value / total)}%"
    return [
        f"- Local model, work kept: {hours(seconds['local_kept'])} ({share(seconds['local_kept'])})",
        f"- Local model, attempts thrown away: {hours(seconds['local_wasted'])} ({share(seconds['local_wasted'])})",
        f"- Architects planning and reviewing: {hours(seconds['architect_planning'])} ({share(seconds['architect_planning'])})",
        f"- Architects writing code: {hours(seconds['architect_writing'])} ({share(seconds['architect_writing'])})",
        f"- Checks (tests): {hours(seconds['checks'])} ({share(seconds['checks'])})",
    ]


def utilisation_line(figures: dict) -> str:
    """One readable sentence, or empty when nothing was attempted."""
    share = figures.get("local_utilisation_percent")
    if share is None:
        return ""
    basis = (f"{share:g}% of the accepted code ({figures['local_lines']} of "
             f"{figures['local_lines'] + figures['architect_lines']} lines changed)"
             if figures.get("local_code_percent") is not None else f"{share:g}% of the accepted attempts")
    steps = (f"; {figures['local_steps']} of {figures['steps_with_attempts']} finished steps with no architect takeover"
             if figures.get("steps_with_attempts") else "")
    passing = (f"; {figures['local_pass_percent']:g}% of its attempts passed"
               if figures.get("local_pass_percent") is not None else "")
    return f"wrote {basis}{steps}{passing}"


def shift_metrics(tasks: list[Task], started: str, finished: str, *, stopped: str = "",
                  pushing: bool = False, resources: dict | None = None, settings: dict | None = None,
                  benchmarking=None) -> dict:
    resources = resources or {}
    all_units = [unit for task in tasks for unit in units(task)]
    attempted_units = [unit for unit in all_units if unit["attempts"]]
    done_units = [unit for unit in all_units if unit["done"]]
    attempts = [attempt for task in tasks for attempt in task.report.get("attempts", [])]
    local = [attempt for attempt in attempts if attempt.get("by", "local") == "local"]
    takeovers = [attempt for attempt in attempts if attempt.get("by", "local") != "local"]
    tests = [test for attempt in attempts for test in check_runs(attempt)]
    calls = [call for task in tasks for call in task.report.get("architect_calls", [])]
    handovers = [event for task in tasks for event in task.report.get("handovers", [])]
    commits = [commit for task in tasks for commit in task.report.get("commits", [])]
    pushed = 0
    for task in tasks:
        task_commits = task.report.get("commits", [])
        if (latest := task.report.get("pushed_commit")) in task_commits:
            pushed += task_commits.index(latest) + 1

    # Reliability: classify every failed attempt and every task-ending error.
    code_errors = sum(1 for attempt in local if (result := attempt.get("executor"))
                      and result["returncode"] != 0 and not result["timed_out"])
    executor_timeouts = sum(1 for attempt in attempts if (attempt.get("executor") or {}).get("timed_out"))
    failed_tests = sum(1 for attempt in attempts if attempt.get("outcome") in FAILED
                       and (attempt.get("executor") or {}).get("returncode") == 0)
    # Each stop is in the timeline once, with the error that caused it.
    errors = [event["error"] for task in tasks for event in task.report.get("timeline", []) if event.get("error")]
    kinds = {}
    for error in errors:
        kinds[error["kind"]] = kinds.get(error["kind"], 0) + 1
    model_failures = code_errors + failed_tests + sum(count for kind, count in kinds.items() if kind in MODEL_KINDS)
    environment_failures = executor_timeouts + sum(count for kind, count in kinds.items()
                                                   if kind in ENVIRONMENT_KINDS)

    # Time
    duration = seconds_between(started, finished)
    executor_seconds = sum((attempt.get("executor") or {}).get("duration_seconds", 0) for attempt in local)
    takeover_seconds = sum((attempt.get("executor") or {}).get("duration_seconds", 0) for attempt in takeovers)
    validation_seconds = sum(test.get("duration_seconds", 0) for test in tests)
    architect_seconds = sum(call.get("seconds", 0) for call in calls) + takeover_seconds
    retry_seconds = sum(seconds_between(attempt.get("started_at"), attempt.get("finished_at"))
                        for attempt in attempts if attempt.get("outcome") in FAILED)
    working = sum(task.report.get("elapsed_seconds", 0) for task in tasks)
    task_seconds = [{"task": task.id, "seconds": round(task.report.get("elapsed_seconds", 0), 1)} for task in tasks]

    # Local model speed
    measured = [tokens for task in tasks if (tokens := task_tokens(task))]
    received = sum(item["received"] for item in measured)
    token_seconds = sum(item["received"] / item["per_second"] for item in measured)

    # Energy: measured GPU draw where there is one; otherwise the user's own estimate of the machine's draw.
    energy_wh, energy_source = resources.get("gpu_energy_wh"), "measured GPU draw" if resources.get("gpu_energy_wh") else None
    watts = getattr(benchmarking, "machine_watts", 0) if benchmarking else 0
    if watts and duration:
        energy_wh, energy_source = watts * duration / 3600, f"estimated from {watts:g} W"
    tariff = getattr(benchmarking, "tariff_per_kwh", 0) if benchmarking else 0
    cost = round(energy_wh / 1000 * tariff, 3) if energy_wh is not None and tariff else None

    corrected_units = {(call["step"], task.id) for task in tasks for call in task.report.get("architect_calls", [])
                       if call.get("corrective")}
    done_without_correction = sum(
        1 for task in tasks for index, unit in enumerate(units(task), 1)
        if unit["done"] and ((index if task.report.get("steps") else None), task.id) not in corrected_units)
    first_pass = sum(1 for unit in done_units if len(unit["attempts"]) == 1
                     and unit["attempts"][0].get("outcome") == "passed")
    recovered = sum(1 for unit in done_units if any(a.get("outcome") in FAILED for a in unit["attempts"]))
    resumed_after_handover = any(task.status == "completed" and task.report.get("handovers") for task in tasks)

    metrics = {
        "tasks": {"assigned": len(tasks), "completed": sum(task.status == "completed" for task in tasks)},
        "subtasks": {"assigned": len(all_units), "completed": len(done_units),
                     "failed": len(attempted_units) - sum(1 for unit in attempted_units if unit["done"]),
                     "not_started": len(all_units) - len(attempted_units)},
        "completion_percent": percent(len(done_units), len(all_units)),
        "first_pass_percent": percent(first_pass, len(attempted_units)),
        "test_pass_percent": percent(sum(1 for test in tests if test["returncode"] == 0 and not test["timed_out"]),
                                     len(tests)),
        "commits": len(commits),
        "pushed_commits": pushed if pushing else None,
        "attempts": len(attempts),
        "retries": max(0, len(attempts) - len(attempted_units)),
        "retry_rate_percent": percent(max(0, len(attempts) - len(attempted_units)), len(attempts)),
        "code_generation_errors": code_errors,
        "failed_acceptance_tests": failed_tests,
        "executor_timeouts": executor_timeouts,
        "invalid_model_responses": kinds.get("protocol", 0),
        "tool_failures": kinds.get("dependency", 0),
        "context_limitations": None,
        "infrastructure_failures": sum(kinds.get(kind, 0) for kind in ("inference", "transient", "git", "github")),
        "model_failures": model_failures,
        "environment_failures": environment_failures,
        "error_kinds": kinds,
        "duration_seconds": round(duration, 1),
        "task_seconds": task_seconds,
        "average_successful_subtask_seconds": round(working / len(done_units), 1) if done_units else None,
        "local_inference_seconds": round(executor_seconds, 1),
        "architect_seconds": round(architect_seconds, 1),
        "validation_seconds": round(validation_seconds, 1),
        "retry_seconds": round(retry_seconds, 1),
        "idle_seconds": round(max(0.0, duration - working), 1),
        "architect_calls": len(calls),
        "corrective_interventions": sum(1 for call in calls if call.get("corrective")),
        "handovers": len(handovers),
        "architect_takeovers": len(takeovers),
        "rescued_by_architect": sum(1 for unit in done_units if unit["attempts"]
                                    and unit["attempts"][-1].get("by", "local") != "local"),
        "without_correction_percent": percent(done_without_correction, len(done_units)),
        "tokens_generated": received or None,
        "tokens_per_second": round(received / token_seconds, 1) if token_seconds else None,
        "peak_memory_gb": resources.get("peak_memory_gb"),
        "peak_gpu_memory_gb": resources.get("peak_gpu_memory_gb"),
        "energy_wh": round(energy_wh, 1) if energy_wh is not None else None,
        "energy_source": energy_source,
        "electricity_cost": cost,
        "currency": getattr(benchmarking, "currency", "£") if benchmarking else "£",
        "stopped": stopped,
        "recovered_units": recovered,
        "resumed_after_handover": resumed_after_handover,
    }
    metrics.update(utilisation(tasks))
    metrics.update(architect_tokens(tasks, metrics))
    metrics["offload_seconds"] = offload(tasks, started, finished)["seconds"]
    if benchmarking is None or getattr(benchmarking, "badges", True):
        metrics["badges"] = badges(metrics, pushing=pushing)
    return metrics


def architect_tokens(tasks: list[Task], figures: dict) -> dict:
    """What the architects spent, as their tools report it: planning and reviewing (including the
    plans the local model followed) apart from writing code themselves. Set against the accepted
    lines, it shows whether handing work to the local model costs fewer tokens than writing it."""
    from .tokens import add
    planning = add(*(call.get("tokens") for task in tasks for call in task.report.get("architect_calls", [])))
    writing = add(*(attempt.get("architect_tokens") for task in tasks for attempt in task.report.get("attempts", [])))
    total = add(planning, writing)
    local_lines, architect_lines = figures.get("local_lines"), figures.get("architect_lines")
    per = lambda count, lines: round(count["total"] / lines) if count and lines else None
    return {
        "premium_tokens": total["total"] if total else None,
        "architect_tokens": {"planning": planning, "writing": writing, "total": total},
        # Tokens the architect spent planning and reviewing for each line the local model wrote,
        # and tokens it spent per line when it wrote the code itself.
        "planning_tokens_per_local_line": per(planning, local_lines),
        "writing_tokens_per_architect_line": per(writing, architect_lines),
    }


BADGES = {
    "flawless": ("Flawless Shift", "All assigned tasks completed with zero retries"),
    "autonomous": ("Fully Autonomous", "All assigned tasks completed without corrective architect intervention"),
    "night_owl": ("Night Owl", "Eight hours of uninterrupted shift operation"),
    "clean_sweep": ("Clean Sweep", "100% task completion"),
    "green_machine": ("Green Machine", "All completed subtasks verified and pushed"),
    "comeback": ("Comeback King", "Recovered from a failed implementation"),
    "baton_pass": ("Baton Pass", "Handed over between architects and carried on"),
}


def badges(metrics: dict, *, pushing: bool) -> list[str]:
    """Earned badge keys, purely from recorded numbers."""
    earned = []
    all_done = metrics["subtasks"]["assigned"] > 0 and metrics["subtasks"]["completed"] == metrics["subtasks"]["assigned"]
    if all_done and metrics["retries"] == 0:
        earned.append("flawless")
    if all_done and metrics["corrective_interventions"] == 0:
        earned.append("autonomous")
    if metrics["duration_seconds"] >= NIGHT_OWL_SECONDS and not metrics["stopped"]:
        earned.append("night_owl")
    if all_done:
        earned.append("clean_sweep")
    if (pushing and metrics["subtasks"]["completed"] and metrics["commits"]
            and metrics["pushed_commits"] == metrics["commits"]):
        earned.append("green_machine")
    if metrics["recovered_units"]:
        earned.append("comeback")
    if metrics["handovers"] and metrics["resumed_after_handover"]:
        earned.append("baton_pass")
    return earned
