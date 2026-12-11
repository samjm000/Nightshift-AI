"""The shift summary at the top of the morning report, plus history, comparisons and exports."""
import csv
import io
import os
from statistics import mean

from . import hardware
from .config import ARCHITECT_LABELS, Config
from .inference.lmstudio import model_details
from .metrics import BADGES, offload_lines, utilisation_line
from .process import redact

UNAVAILABLE = "unavailable"


def settings_snapshot(config: Config, architects: list[str], tasks: list, start_commit: str | None) -> dict:
    """What a shift ran with, so a benchmark can be reproduced and compared."""
    executor = config.executor
    details = {}
    architects_only = config.execution.max_attempts == 0 and executor.provider != "mock"
    if executor.provider == "aider" and executor.model and not architects_only:
        details = model_details(executor.base_url, executor.model, os.environ.get("NIGHTSHIFT_INFERENCE_API_KEY"))
    return {
        "architects": architects,
        "model": "none (architects only)" if architects_only
        else executor.model if executor.provider == "aider" else "mock",
        "model_server": details.get("server"),
        "quantization": details.get("quantization"),
        "context_window": details.get("context_window") or (executor.context_window or None),
        "model_architecture": details.get("architecture"),
        "model_parameters": details.get("parameters"),
        "temperature": executor.temperature if executor.temperature >= 0 else None,
        "max_attempts": config.execution.max_attempts,
        "architect_takeover": config.execution.architect_takeover,
        "max_runtime_minutes": config.execution.max_runtime_minutes,
        "executor_timeout_seconds": executor.timeout_seconds,
        "architect_timeout_seconds": config.architect.timeout_seconds,
        "publishing": ("pull-request" if config.execution.pull_request
                       else "push" if config.execution.auto_push else "off"),
        "start_commit": start_commit,
        "validation_commands": config.validation.commands,
        "tasks": [{"description": task.description, "steps": [step["description"] for step in
                                                                task.report.get("steps", [])]} for task in tasks],
    }


def duration(seconds: float | None) -> str:
    if seconds is None:
        return UNAVAILABLE
    hours, rest = divmod(int(seconds), 3600)
    minutes = rest // 60
    if hours:
        return f"{hours} hour{'s' * (hours != 1)} {minutes} minute{'s' * (minutes != 1)}"
    if minutes:
        return f"{minutes} minute{'s' * (minutes != 1)}"
    return f"{seconds:.1f} seconds" if seconds < 10 else f"{int(seconds)} seconds"


def show(value, suffix: str = "") -> str:
    return UNAVAILABLE if value is None else f"{value:g}{suffix}" if isinstance(value, float) else f"{value}{suffix}"


def model_label(settings: dict) -> str:
    parts = [settings.get("model") or UNAVAILABLE]
    if settings.get("quantization"):
        parts.append(settings["quantization"])
    return " · ".join(parts)


def architect_label(settings: dict) -> str:
    return " → ".join(ARCHITECT_LABELS.get(name, name) for name in settings.get("architects", [])) or UNAVAILABLE


def recommendations(metrics: dict, settings: dict) -> list[str]:
    tips = []
    kinds = metrics.get("error_kinds", {})
    if kinds.get("rate_limit") or kinds.get("authentication"):
        tips.append("An architect ran out of allowance or was signed out. Add a second architect to the queue "
                    "so the night hands over instead of stopping.")
    if kinds.get("inference") or metrics.get("executor_timeouts"):
        tips.append("The local model stopped answering or timed out. Keep LM Studio or Ollama open and turn off "
                    "its idle auto-unload, or raise the executor timeout.")
    if (metrics.get("first_pass_percent") or 100) < 50 and metrics.get("attempts", 0) >= 3:
        tips.append("Fewer than half the steps passed first time. Split tasks into smaller checklist steps "
                    "with explicit acceptance criteria.")
    if metrics.get("rescued_by_architect"):
        tips.append(f"The architect had to write {metrics['rescued_by_architect']} step(s) itself. Smaller steps, "
                    "or a stronger local model, would save subscription allowance.")
    if (speed := metrics.get("tokens_per_second")) is not None and speed < 8:
        tips.append(f"The local model generated {speed:g} tokens/s. A smaller or more heavily quantised model, "
                    "or more GPU offload, would leave more time for work.")
    if metrics.get("duration_seconds", 0) > 1800 and metrics.get("idle_seconds", 0) > 0.5 * metrics["duration_seconds"] \
            and not metrics.get("subtasks", {}).get("not_started"):
        tips.append("The computer was idle for over half the shift. Queue more tasks.")
    if "time limit" in (metrics.get("stopped") or "").lower():
        tips.append("The run window closed with work left. Lengthen it in the configuration.")
    if settings.get("publishing") == "off":
        tips.append("Publishing is off, so nothing reached GitHub overnight. Turn it on to see green lights.")
    if metrics.get("subtasks", {}).get("not_started"):
        tips.append("Some tasks never started because an earlier one stopped. Fix the blocker in Problems, "
                    "then use Retry.")
    return tips or ["Nothing to change. Queue a larger batch tomorrow."]


def token_rows(metrics: dict) -> list[str]:
    """The architects' token spend, when their tools reported it: planning and review apart from
    writing code, and each per accepted line, so you can see whether offloading saves tokens."""
    spent = metrics.get("architect_tokens") or {}
    if not spent.get("total"):
        return ["| Architect tokens | unavailable |"]
    count = lambda part: f"{part['total']:,}" if part else "0"
    rows = [f"| Architect tokens: planning and review / writing code | {count(spent.get('planning'))} / "
            f"{count(spent.get('writing'))} |"]
    per_local, per_own = metrics.get("planning_tokens_per_local_line"), metrics.get("writing_tokens_per_architect_line")
    if per_local or per_own:
        rows.append(f"| Tokens per accepted line: planning per local line / writing per architect line | "
                    f"{f'{per_local:,}' if per_local else '—'} / {f'{per_own:,}' if per_own else '—'} |")
    return rows


def render_summary(metrics: dict, settings: dict, hardware_info: dict, kind: str = "shift") -> str:
    tasks, subtasks = metrics["tasks"], metrics["subtasks"]
    cost = metrics.get("electricity_cost")
    title = "NIGHT SHIFT COMPLETE" if kind == "shift" else "CONTROLLED BENCHMARK COMPLETE"
    lines = [f"## {title}", "",
             f"- Duration: {duration(metrics['duration_seconds'])}",
             f"- Architect: {architect_label(settings)}",
             f"- Local model: {model_label(settings)}",
             f"- Hardware: {hardware.summary(hardware_info)}",
             f"- Tasks completed: {tasks['completed']}/{tasks['assigned']}"
             + (f" ({subtasks['completed']}/{subtasks['assigned']} steps)" if subtasks['assigned'] != tasks['assigned'] else ""),
             f"- Completion rate: {show(metrics['completion_percent'], '%')}",
             f"- First-pass success: {show(metrics['first_pass_percent'], '%')}",
             "- Local model utilisation: " + (utilisation_line(metrics) or UNAVAILABLE),
             f"- Retries: {metrics['retries']}",
             f"- Corrective architect interventions: {metrics['corrective_interventions']}"
             + (f" (the architect wrote {metrics['rescued_by_architect']} step"
                f"{'s' * (metrics['rescued_by_architect'] != 1)} itself)" if metrics.get("rescued_by_architect") else ""),
             "- Successful GitHub commits: " + (f"{metrics['pushed_commits']} of {metrics['commits']} pushed"
                                                 if metrics.get("pushed_commits") is not None
                                                 else f"{metrics['commits']} (local only)"),
             "- Estimated electricity cost: "
             + (f"{metrics['currency']}{cost:.2f} ({metrics['energy_source']})" if cost is not None else UNAVAILABLE)]
    if seconds := metrics.get("offload_seconds"):
        if spent := offload_lines({"seconds": seconds}):
            lines.extend(["", "### Where the time went", "", *spent])
    if badges := metrics.get("badges"):
        lines.extend(["", "Badges: " + ", ".join(f"**{BADGES[key][0]}**" for key in badges)])
    lines.extend(["", "### Benchmark", "",
                  "| Measure | Value |", "|---|---|",
                  f"| Test pass rate | {show(metrics['test_pass_percent'], '%')} |",
                  f"| Retry rate | {show(metrics['retry_rate_percent'], '%')} |",
                  f"| Attempts | {metrics['attempts']} |",
                  f"| Failures: model / environment | {metrics['model_failures']} / {metrics['environment_failures']} |",
                  f"| Code generation errors | {metrics['code_generation_errors']} |",
                  f"| Failed acceptance tests | {metrics['failed_acceptance_tests']} |",
                  f"| Invalid architect responses | {metrics['invalid_model_responses']} |",
                  f"| Architect calls (corrective) | {metrics['architect_calls']} ({metrics['corrective_interventions']}) |",
                  f"| Done without correction | {show(metrics['without_correction_percent'], '%')} |",
                  f"| Architect handovers | {metrics['handovers']} |",
                  f"| Architect takeover attempts | {metrics.get('architect_takeovers', 0)} |",
                  *token_rows(metrics),
                  f"| Local inference time | {duration(metrics['local_inference_seconds'])} |",
                  f"| Architect time | {duration(metrics['architect_seconds'])} |",
                  f"| Retry time | {duration(metrics['retry_seconds'])} |",
                  f"| Idle time | {duration(metrics['idle_seconds'])} |",
                  f"| Average per finished step | {duration(metrics['average_successful_subtask_seconds'])} |",
                  f"| Tokens per second | {show(metrics['tokens_per_second'])} |",
                  f"| Peak memory in use | {show(metrics['peak_memory_gb'], ' GB')} |",
                  f"| Context window | {show(settings.get('context_window'))} |",
                  f"| Energy | {show(metrics['energy_wh'], ' Wh')} |",
                  f"| Premium tokens | {UNAVAILABLE} |"])
    lines.extend(["", "### Recommendations for the next shift", "",
                  *(f"- {tip}" for tip in recommendations(metrics, settings))])
    return redact("\n".join(lines)) + "\n"


def render_decisions(tasks: list) -> str:
    """The architects' review notes: what was decided and why, step by step."""
    lines = []
    for task in tasks:
        for index, step in enumerate(task.report.get("steps", []), 1):
            if step.get("review"):
                lines.append(f"- {' '.join(step['description'].split())} ({step.get('architect')}): "
                             f"{' '.join(step['review'].split())[:400]}")
        if not task.report.get("steps") and task.report.get("review"):
            lines.append(f"- {' '.join(task.description.split())} ({task.architect}): "
                         f"{' '.join(task.report['review'].split())[:400]}")
    return redact("\n".join(["## Architect decisions", "", *lines])) + "\n" if lines else ""


# ---- history ----------------------------------------------------------------------------

CSV_FIELDS = [
    ("shift", lambda s: s["id"]), ("kind", lambda s: s["kind"]), ("benchmark", lambda s: s.get("benchmark") or ""),
    ("started_at", lambda s: s["started_at"]), ("status", lambda s: s["status"]),
    ("model", lambda s: s["settings"].get("model")), ("quantization", lambda s: s["settings"].get("quantization")),
    ("context_window", lambda s: s["settings"].get("context_window")),
    ("architects", lambda s: "+".join(s["settings"].get("architects", []))),
    ("os", lambda s: s["hardware"].get("os")), ("cpu", lambda s: s["hardware"].get("cpu")),
    ("gpu", lambda s: "; ".join(gpu["name"] for gpu in s["hardware"].get("gpus", []))),
    ("memory_gb", lambda s: s["hardware"].get("memory_gb")),
    ("duration_seconds", lambda s: s["metrics"].get("duration_seconds")),
    ("tasks_assigned", lambda s: s["metrics"].get("tasks", {}).get("assigned")),
    ("tasks_completed", lambda s: s["metrics"].get("tasks", {}).get("completed")),
    ("subtasks_assigned", lambda s: s["metrics"].get("subtasks", {}).get("assigned")),
    ("subtasks_completed", lambda s: s["metrics"].get("subtasks", {}).get("completed")),
    *((key, (lambda key: lambda s: s["metrics"].get(key))(key)) for key in (
        "completion_percent", "first_pass_percent", "local_utilisation_percent", "local_steps_percent",
        "test_pass_percent", "commits", "pushed_commits",
        "attempts", "retries", "retry_rate_percent", "model_failures", "environment_failures",
        "architect_calls", "corrective_interventions", "handovers", "local_inference_seconds",
        "architect_seconds", "retry_seconds", "idle_seconds", "tokens_per_second", "peak_memory_gb",
        "energy_wh", "electricity_cost")),
    ("badges", lambda s: "+".join(s["metrics"].get("badges", []))),
]


def history_csv(shifts: list[dict]) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([name for name, _ in CSV_FIELDS])
    for shift in shifts:
        writer.writerow(["" if (value := read(shift)) is None else value for _, read in CSV_FIELDS])
    return output.getvalue()


GROUPS = {
    "model": lambda s: s["settings"].get("model") or "unknown",
    "quantization": lambda s: f"{s['settings'].get('model')} · {s['settings'].get('quantization') or 'unknown'}",
    "context": lambda s: f"{s['settings'].get('model')} · {s['settings'].get('context_window') or 'unknown'} ctx",
    "architect": lambda s: architect_label(s["settings"]),
    "hardware": lambda s: hardware.summary(s["hardware"]),
    "combination": lambda s: f"{s['settings'].get('model')} + {architect_label(s['settings'])} on "
                             f"{hardware.summary(s['hardware'])}",
}


def compare(shifts: list[dict], by: str = "model", kind: str | None = None) -> list[dict]:
    """Average results per model, architect, hardware... Only finished shifts count."""
    rows = {}
    for shift in shifts:
        if shift["status"] not in {"finished", "stopped"} or not shift["metrics"]:
            continue
        if kind and shift["kind"] != kind:
            continue
        rows.setdefault(GROUPS[by](shift), []).append(shift["metrics"])

    def average(items, key):
        values = [item[key] for item in items if item.get(key) is not None]
        return round(mean(values), 1) if values else None

    return [{"group": group, "shifts": len(items),
             **{key: average(items, key) for key in ("completion_percent", "first_pass_percent", "retry_rate_percent",
                                                     "local_utilisation_percent",
                                                     "tokens_per_second", "corrective_interventions",
                                                     "average_successful_subtask_seconds", "electricity_cost")}}
            for group, items in sorted(rows.items())]


def share_summary(shift: dict) -> dict:
    """Only anonymous numbers and names: no repository, paths, tasks, prompts, usernames or commits."""
    metrics, settings = shift["metrics"], shift["settings"]
    return {
        "model": model_label(settings),
        "hardware": hardware.summary(shift["hardware"]),
        "architect": architect_label(settings),
        "duration": duration(metrics.get("duration_seconds")),
        "completion": show(metrics.get("completion_percent"), "%"),
        "first_pass": show(metrics.get("first_pass_percent"), "%"),
        "retry_rate": show(metrics.get("retry_rate_percent"), "%"),
        "local_share": show(metrics.get("local_utilisation_percent"), "%"),
        "interventions": show(metrics.get("corrective_interventions")),
        "tokens_per_second": show(metrics.get("tokens_per_second")),
        "tasks": f"{metrics.get('subtasks', {}).get('completed', 0)}/{metrics.get('subtasks', {}).get('assigned', 0)}",
        "badges": [BADGES[key][0] for key in metrics.get("badges", [])],
        "kind": shift["kind"],
    }
