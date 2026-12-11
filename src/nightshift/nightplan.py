"""The night plan: before a night starts, the architect reviews the whole queue for the local model.

It may keep a task, reword it so a small model can follow it, set its steps in advance, give it
to the architect from the start, move it to the backlog with a note, and set the order so work
that builds on other work runs after it. The user's wording stays on record, every change is
listed in the morning handover, and a task is never dropped: at worst it waits in the backlog.
"""
from __future__ import annotations

import json
from pathlib import Path

from .database import timestamp
from .errors import NightShiftError
from .process import redact
from .providers.contract import NIGHT_SCHEMA, build_night_prompt, parse_night_plan
from .tasks import ACTIVE, State, Task

MODES = ("auto", "off")
ASSET_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".wav", ".ogg", ".mp3", ".flac",
                  ".ttf", ".otf", ".woff", ".woff2", ".import", ".mp4", ".webm", ".psd", ".blend", ".glb", ".fbx"}
ACTION_LABELS = {"keep": "Kept", "reword": "Reworded", "steps": "Split into steps",
                 "architect": "Given to the architect", "backlog": "Moved to the backlog"}


def reviewed(task: Task) -> bool:
    """Set up by an earlier night plan, and unchanged since."""
    plan = task.report.get("night_plan") or {}
    return plan.get("reviewed_description") == task.description


def track_record(db, model: str) -> dict:
    """How this local model has done in this project, from the shift records and tasks."""
    shifts = [shift for shift in db.shifts(limit=60)
              if shift["kind"] == "shift" and shift["settings"].get("model") == model and shift["metrics"]]
    nights = [{
        "started": shift["started_at"][:10],
        "steps_done": f"{shift['metrics'].get('subtasks', {}).get('completed', 0)}/"
                      f"{shift['metrics'].get('subtasks', {}).get('assigned', 0)}",
        "local_code_percent": shift["metrics"].get("local_utilisation_percent"),
        "tokens_per_second": shift["metrics"].get("tokens_per_second"),
    } for shift in shifts[:8]]
    struggled = []
    for task in sorted(db.list(), key=lambda item: item.updated_at, reverse=True):
        if task.status in {State.FAILED, State.BLOCKED} and task.report.get("error"):
            struggled.append({"task": task.description.splitlines()[0][:160],
                              "why": str(task.report["error"].get("message", ""))[:240]})
        if len(struggled) >= 6:
            break
    return {"recent_nights": nights, "recent_failures": struggled}


def project_view(supervisor, branches: set[str]) -> tuple[list[str], dict, dict]:
    """Files, the local model's limits and each branch's state, as of tonight's starting point
    (not whatever the clone has checked out): the files and sizes the night will really work on."""
    from .supervisor import shareable
    config, git = supervisor.config, supervisor.git
    repo = Path(config.project.repository)
    project = config.project
    source = (git.resolve_base(repo, project.source_ref) if project.source_ref
              else git.base(repo, project.protected_branch))
    start = git.tip(repo, supervisor.night_branch) or source
    sizes = {}
    for line in git.run(repo, "ls-tree", "-r", "-l", "--full-tree", start).splitlines():
        meta, _, name = line.partition("\t")
        parts = meta.split()
        if len(parts) == 4 and parts[1] == "blob" and parts[3].isdigit() and shareable(name):
            sizes[name] = int(parts[3])
    limit = supervisor.executor.plan_limit_bytes()
    local_model = {"model": config.executor.model}
    if limit:
        larger = sorted(((size, name) for name, size in sizes.items() if size >= max(4096, limit // 8)), reverse=True)
        local_model.update(plan_files_limit_kb=limit // 1024,
                           larger_files_kb={name: round(size / 1024) for size, name in larger[:40]})
    state = {}
    for branch in sorted(branches):
        tip = git.tip(repo, branch)
        if tip is None:
            state[branch] = "not started"
            continue
        ahead = int(git.run(repo, "rev-list", "--count", f"{source}..{tip}").strip() or 0)
        state[branch] = ("merged into the source branch" if not ahead
                         else f"{ahead} commit{'s' if ahead != 1 else ''} not yet in the source branch")
    # Code and text first: they're what plans name, and big projects have far more assets.
    names = sorted(sizes, key=lambda name: (Path(name).suffix.lower() in ASSET_SUFFIXES, name))
    return names, local_model, state


def request_data(supervisor, pending: list[Task]) -> dict:
    config, db = supervisor.config, supervisor.db
    branches = {supervisor.night_branch, *(task.branch for task in db.list() if task.branch)}
    try:
        tracked, local_model, branch_state = project_view(supervisor, branches)
    except (NightShiftError, OSError):
        tracked, local_model, branch_state = [], {"model": config.executor.model}, {}
    recent = [{"task": task.description.splitlines()[0][:160], "status": task.status.value,
               "branch": task.branch}
              for task in sorted(db.list(), key=lambda item: item.updated_at, reverse=True)
              if task.status not in {State.PENDING, *ACTIVE}][:20]
    return redact({
        "tonight_branch": supervisor.night_branch,
        "local_model": local_model,
        "branches": branch_state,
        "track_record": track_record(db, config.executor.model),
        "tasks": [{
            "id": task.id,
            "description": task.description[:6000],
            "steps": [step["description"] for step in task.report.get("steps", [])],
            "brief": task.report.get("brief", "")[:3000],
            "attachments": [item.get("name", "") for item in task.report.get("attachments", [])],
            "editable": db.editable(task),
            "reviewed": reviewed(task),
            "branch": task.report.get("branch") or supervisor.night_branch,
        } for task in pending],
        "recent_work": recent,
        "files": tracked[:1500],
    })


def ask(supervisor, data: dict) -> tuple[str, dict]:
    """The first architect in the queue that has room and can take a planning request answers."""
    ids = {task["id"]: task["editable"] for task in data["tasks"]}
    prompt = build_night_prompt(data)
    problems = []
    for name, connection in supervisor.architects.items():
        try:
            if connection.reserve_reached and (reason := connection.reserve_reached()):
                problems.append(f"{name}: {reason}")
                continue
            return name, parse_night_plan(connection.adapter.complete(prompt, NIGHT_SCHEMA), ids)
        except (NightShiftError, OSError, ValueError, TypeError) as exc:
            problems.append(f"{name}: {exc}")
    raise NightShiftError("No architect could plan the night (" + "; ".join(problems) + ").", "architect")


def review(supervisor, *, apply: bool = True) -> dict | None:
    """Plan tonight's queue. Returns the plan, or None when there was nothing new to plan."""
    pending = supervisor.db.list(State.PENDING)
    if not pending or all(reviewed(task) for task in pending):
        return None
    data = request_data(supervisor, pending)
    architect, plan = ask(supervisor, data)
    plan["architect"] = architect
    if apply:
        plan["applied"] = apply_plan(supervisor.db, plan)
    return plan


def apply_plan(db, plan: dict) -> list[dict]:
    """Make the plan's changes, keeping the user's wording on record. Returns what changed."""
    changes = []
    now = timestamp()
    for task_id, entry in plan["tasks"].items():
        try:
            task = db.get(task_id)
        except NightShiftError:
            continue
        if task.status != State.PENDING:
            continue
        record = {"action": entry["action"], "reason": entry["reason"], "time": now,
                  "by": plan.get("architect", ""), "original": task.description,
                  "original_steps": [step["description"] for step in task.report.get("steps", [])]}
        action = entry["action"]
        try:
            if action in {"reword", "steps"} and db.editable(task):
                task = db.edit(task.id, entry["description"] or task.description, entry["steps"])
            elif action in {"reword", "steps"}:
                record["action"] = action = "keep"
            report = dict(task.report)
            if action == "architect":
                # No local attempts: the architect writes each step itself from the start.
                report["local_attempts"] = 0
            record["reviewed_description"] = task.description
            report["night_plan"] = record
            if action == "backlog":
                report["moves"] = [*report.get("moves", []), {"to": "backlog", "from": "pending", "time": now,
                                                              "by": "night plan"}]
                db.update(task, State.BACKLOG, report=report)
            else:
                db.update(task, report=report)
        except NightShiftError:
            continue
        if action != "keep":
            changes.append({"id": task.id, "action": action, "reason": entry["reason"],
                            "title": task.description.splitlines()[0][:160],
                            "original": record["original"].splitlines()[0][:160]})
    waiting = [task.id for task in db.list(State.PENDING)]
    order = [task_id for task_id in plan["order"] if task_id in waiting]
    order += [task_id for task_id in waiting if task_id not in order]
    if order != waiting:
        db.reorder(order)
        changes.append({"id": "", "action": "order", "reason": "", "title": "", "original": ""})
    return changes


def describe(plan: dict, db) -> str:
    """The plan as text, for `nightshift plan` and the night's log."""
    lines = [f"Night plan by {plan.get('architect', 'the architect')}: {plan['summary'] or 'no summary.'}"]
    titles = {}
    for task_id in plan["tasks"]:
        try:
            titles[task_id] = db.get(task_id).description.splitlines()[0][:90]
        except NightShiftError:
            titles[task_id] = task_id
    for task_id, entry in plan["tasks"].items():
        lines.append(f"  {task_id}  {ACTION_LABELS[entry['action']]:22}  {titles[task_id]}")
        if entry["reason"]:
            lines.append(f"      {entry['reason']}")
        if entry["action"] == "reword":
            lines.append(f"      New wording: {entry['description'][:300]}")
        for number, step in enumerate(entry["steps"], 1):
            lines.append(f"      {number}. {step[:200]}")
    if plan["order"]:
        lines.append("  Order: " + " → ".join(plan["order"]))
    return redact("\n".join(lines))


def handover_section(tasks: list[Task], since: str) -> str:
    """What tonight's plan changed, for the morning handover."""
    changed = [task for task in tasks if (record := task.report.get("night_plan")) and record.get("time", "") >= since
               and record.get("action") != "keep"]
    if not changed:
        return ""
    lines = ["## The architect's night plan", "",
             "Before the night started, the architect set these tasks up for the local model. "
             "Your original wording is kept in each task's record.", ""]
    for task in changed:
        record = task.report["night_plan"]
        lines.append(f"- **{ACTION_LABELS[record['action']]}:** {task.description.splitlines()[0][:160]}"
                     + (f" — {record['reason']}" if record.get("reason") else ""))
        if record["action"] == "reword":
            lines.append(f"  - You wrote: {record['original'].splitlines()[0][:200]}")
    return redact("\n".join(lines)) + "\n"


def as_json(plan: dict) -> str:
    return json.dumps(redact(plan), indent=2)
