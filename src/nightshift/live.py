"""What a night is doing right now, for the window's dashboard and `nightshift status`."""
from datetime import UTC, datetime

from .config import ARCHITECT_LABELS
from .metrics import architect_tokens, utilisation
from .process import redact
from .tasks import ACTIVE, State, Task


def dashboard(tasks: list[Task], config, running: bool) -> dict:
    """The live figures for tonight: who is working, on what, and how it's going."""
    night = [task for task in tasks if task.report.get("branch")]
    branch = next((task.report["branch"] for task in reversed(night)
                   if task.status in ACTIVE), night[-1].report["branch"] if night else "")
    tonight = [task for task in night if task.report.get("branch") == branch]
    active = next((task for task in tonight if task.status in ACTIVE), None)
    attempts = [attempt for task in tonight for attempt in task.report.get("attempts", [])]
    attempted = {(task.id, attempt.get("step")) for task in tonight for attempt in task.report.get("attempts", [])}
    commits = [commit for task in tonight for commit in task.report.get("commits", [])]
    started = min((task.report["timeline"][0]["time"] for task in tonight if task.report.get("timeline")),
                  default=None)
    elapsed = None
    if started and running:
        elapsed = (datetime.now(UTC) - datetime.fromisoformat(started)).total_seconds()
    pull_request = next((task.report.get("github", {}).get("pull_request") for task in reversed(tonight)
                         if task.report.get("github", {}).get("pull_request")), "")
    architect = (active or (tonight[-1] if tonight else None))
    return {
        "branch": branch,
        "architect": ARCHITECT_LABELS.get(architect.architect, architect.architect) if architect and architect.architect
        else ARCHITECT_LABELS.get(config.architect.preferred()[0], ""),
        "model": config.executor.model if config.executor.provider == "aider" else "Mock",
        "active": redact(active.description.splitlines()[0]) if active else "",
        "active_status": active.status.value if active else "",
        "active_step": (active.next_step or 0) if active else 0,
        "active_steps": len(active.report.get("steps", [])) if active else 0,
        "elapsed_seconds": elapsed,
        "completed": sum(task.status == State.COMPLETED for task in tonight),
        "unfinished": sum(task.status in {State.FAILED, State.BLOCKED, State.INTERRUPTED} for task in tonight),
        "outstanding": sum(task.status not in {State.COMPLETED, State.BACKLOG, State.WRITTEN_OFF} for task in tasks
                           if task.status in {State.PENDING, *ACTIVE} or task in tonight),
        "waiting": sum(task.status == State.PENDING for task in tasks),
        "retries": max(0, len(attempts) - len(attempted)),
        "latest_commit": commits[-1][:7] if commits else "",
        "handovers": sum(len(task.report.get("handovers", [])) for task in tonight),
        "local_share": utilisation(tonight)["local_utilisation_percent"],
        "architect_tokens": architect_tokens(tonight, utilisation(tonight))["premium_tokens"],
        "pull_request": pull_request,
        "github_problem": next((task.report["github"]["problem"] for task in reversed(tonight)
                                if task.report.get("github", {}).get("problem")), ""),
    }


def duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes // 60} h {minutes % 60:02d} min" if minutes >= 60 else f"{minutes} min"


def status_text(tasks: list[Task], config, night: dict | None, cutoff: str) -> str:
    """A few lines on the night, for people who'd rather not keep the window open."""
    figures = dashboard(tasks, config, night is not None)
    lines = []
    if night:
        since = datetime.fromisoformat(night["started_at"])
        lines.append(f"NightShift is running (process {night['pid']}, "
                     f"{duration((datetime.now(UTC) - since).total_seconds())} so far).")
        if night.get("log"):
            lines.append(f"Log: {night['log']}")
    else:
        lines.append("No night is running.")
    if figures["branch"]:
        lines.append(f"Branch {figures['branch']} · architect {figures['architect'] or '—'} · "
                     f"local model {figures['model'] or '—'}")
    if figures["active"]:
        step = (f"step {figures['active_step']} of {figures['active_steps']}, "
                if figures["active_steps"] and figures["active_step"] else "")
        title = figures["active"] if len(figures["active"]) <= 100 else figures["active"][:99].rstrip() + "…"
        lines.append(f"Working on: {title} ({step}{figures['active_status']})")
    tonight = f"{figures['completed']} done, {figures['unfinished']} didn't finish" if figures["branch"] else ""
    lines.append(", ".join(part for part in (tonight, f"{figures['waiting']} waiting") if part) + ".")
    if figures["local_share"] not in (None, "unavailable"):
        lines.append(f"Local model's share of the accepted code: {figures['local_share']}%")
    if figures.get("architect_tokens"):
        lines.append(f"Architect tokens so far: {figures['architect_tokens']:,}")
    if figures["latest_commit"] or figures["pull_request"]:
        lines.append(" · ".join(part for part in (
            f"latest commit {figures['latest_commit']}" if figures["latest_commit"] else "",
            f"pull request {figures['pull_request']}" if figures["pull_request"] else "") if part))
    if figures["github_problem"]:
        lines.append(f"GitHub: {figures['github_problem']}")
    earlier = sum(task.earlier(cutoff) for task in tasks)
    if earlier:
        lines.append(f"{earlier} finished on earlier nights: see `nightshift history --tasks`.")
    return "\n".join(lines)
