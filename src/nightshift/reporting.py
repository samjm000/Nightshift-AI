import json
import tempfile
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from .process import redact
from .tasks import Task


def elapsed_seconds(task: Task) -> float:
    elapsed = task.report.get("elapsed_seconds", 0)
    if started := task.report.get("active_since"):
        elapsed += max(0, (datetime.now(UTC) - datetime.fromisoformat(started)).total_seconds())
    return elapsed


def format_elapsed(seconds: float) -> str:
    minutes, remainder = divmod(seconds, 60)
    return f"{int(minutes)}m {remainder:.1f}s" if minutes >= 1 else f"{seconds:.1f}s"


def render_activity(tasks: list[Task]) -> str:
    lines = []
    for task in tasks:
        attempts = task.report.get("attempts", [])
        timeline = task.report.get("timeline", [])
        handovers = task.report.get("handovers", [])
        if not (attempts or timeline or handovers):
            continue
        groups = {attempt.get("step") for attempt in attempts}
        retries = len(attempts) - len(groups)
        lines.extend([f"{task.id}  {task.status.upper()}  {format_elapsed(elapsed_seconds(task))}"
                      f"  ·  {task.attempts} attempts  ·  {retries} retries",
                      task.description, f"Branch: {task.branch}"])
        for item in sorted([*timeline, *handovers], key=lambda event: event["time"]):
            when = item["time"].replace("T", " ", 1)
            if "state" in item:
                lines.append(f"  {when}  {item['state']}")
                if error := item.get("error"):
                    lines.append(f"    {error['kind']}: {error['message'][:500]}")
            else:
                lines.append(f"  {when}  {item['from']} → {item['to']} ({item['reason']})")
        for attempt in attempts:
            step = f" · step {attempt['step']}" if attempt.get("step") else ""
            started = attempt.get("started_at")
            finished = attempt.get("finished_at")
            elapsed = ""
            if started and finished:
                seconds = (datetime.fromisoformat(finished) - datetime.fromisoformat(started)).total_seconds()
                elapsed = f" · {format_elapsed(max(0, seconds))}"
            lines.append(f"  Attempt {attempt['number']}{step}: {attempt.get('outcome', 'no outcome recorded')}{elapsed}")
            for result in [attempt.get("executor"), *attempt.get("tests", [])]:
                if result and (result["returncode"] != 0 or result["timed_out"]):
                    output = result["stderr"] or result["stdout"]
                    command = result["argv"][0]
                    lines.append(f"    {command}: exit {result['returncode']}" + (" · timeout" if result["timed_out"] else ""))
                    if output.strip():
                        lines.append(f"    {output.strip()[-700:]}")
        if error := task.report.get("error"):
            if not timeline or timeline[-1].get("error") != error:
                lines.append(f"  {error['kind']}: {error['message'][:500]}")
        lines.append("")
    return redact("\n".join(lines)) if lines else "No execution activity yet.\n"


def record_overnight(home: Path, message: str) -> None:
    path = home / "overnight-runs.log"
    if path.is_symlink():
        raise OSError("Overnight run log must be a local file.")
    now = datetime.now(UTC).isoformat(timespec="seconds")
    with path.open("a", encoding="utf-8") as file:
        file.write(f"{now}  {' '.join(redact(message).split())[:1400]}\n")


def render_overnight(home: Path, tasks: list[Task]) -> str:
    path = home / "overnight-runs.log"
    if not path.is_file() or path.is_symlink():
        return render_activity(tasks)
    with path.open("rb") as file:
        length = file.seek(0, 2)
        file.seek(max(0, length - 32_000))
        if length > 32_000:
            file.readline()
        runs = file.read().decode("utf-8", errors="replace").strip()
    return f"OVERNIGHT BATCHES\n{runs}\n\nTASK ACTIVITY\n{render_activity(tasks)}"


def render_ledger(task: Task) -> str:
    lines = [
        f"# NightShift ledger · {task.id}",
        "",
        task.description,
        "",
        f"Branch: {task.branch}" + ("" if task.worktree else " (queued)"),
        f"Source: {task.base_ref or 'refs/heads/' + task.protected_branch}",
        f"State: {task.status}",
        f"Architect: {task.architect or 'unassigned'}",
        f"Updated (UTC): {task.updated_at}",
        f"Run time: {format_elapsed(task.report.get('elapsed_seconds', 0))}",
    ]
    if task.base_commit:
        lines.append(f"Base revision: {task.base_commit}")
    if task.commit_sha:
        lines.append(f"Commit: {task.commit_sha}")
    if steps := task.report.get("steps"):
        lines.extend(["", "## Checklist", ""])
        for index, step in enumerate(steps, 1):
            done = "x" if step.get("completed_at") else " "
            description = " ".join(step["description"].split())
            active = " (next)" if index == task.next_step else ""
            lines.append(f"- [{done}] {index}. {description}{active}")
            if done == "x":
                checks = step.get("validation_commands", 0)
                verification = f"{checks} validation commands passed" if checks else "no validation commands configured"
                lines.append(f"  - Reviewed by {step['architect']} at {step['completed_at']} ({verification}).")
                lines.append(f"  - Files: {', '.join(step['files'])}")
                lines.append(f"  - Review: {' '.join(step['review'].split())[:500]}")
    attempts = task.report.get("attempts", [])
    if attempts:
        lines.extend(["", "## Latest attempt", ""])
        attempt = attempts[-1]
        lines.append(f"Attempt {attempt['number']}: {attempt.get('outcome', 'in progress')}")
        lines.append(attempt["plan"]["summary"][:1000])
        for test in attempt.get("tests", []):
            lines.append(f"- Validation: exit {test['returncode']}" + (" (timeout)" if test["timed_out"] else ""))
    if handovers := task.report.get("handovers"):
        lines.extend(["", "## Architect handovers", ""])
        for event in handovers:
            lines.append(f"- {event['time']}: {event['from']} → {event['to']} ({event['reason']})")
    if error := task.report.get("error"):
        lines.extend(["", f"Blocked or interrupted work: {error['kind']} · {error['message'][:1000]}"])
    return redact("\n".join(lines)) + "\n"


def write_ledger(home: Path, task: Task) -> Path:
    directory = home / "ledgers"
    if directory.is_symlink():
        raise OSError("NightShift ledger directory must be a local directory, not a symlink.")
    path = directory / f"{task.id}.md"
    atomic_write(path, render_ledger(task))
    return path


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(content)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def markdown(task: Task) -> str:
    lines = [
        f"## Task {task.id} · {task.status}", "", redact(task.description), "",
        f"- Repository: `{task.repository}`",
        f"- Architect / executor: {task.architect or 'unassigned'} / {task.executor or 'unassigned'}",
        f"- Attempts: {task.attempts}",
        f"- Updated (UTC): {task.updated_at}",
    ]
    if task.worktree:
        lines.append(f"- Worktree: `{task.worktree}`")
    if task.commit_sha:
        lines.append(f"- Commit: `{task.commit_sha}`")
    if steps := task.report.get("steps"):
        lines.append(f"- Checklist: {sum(bool(step.get('completed_at')) for step in steps)}/{len(steps)} complete")
    if handovers := task.report.get("handovers"):
        lines.extend(["", "### Architect handovers", ""])
        for handover in handovers:
            remaining = handover["remaining_percent"]
            usage = f", {remaining:g}% remaining" if remaining is not None else ""
            lines.append(
                f"- {handover['from']} → {handover['to']} during {handover['phase']} "
                f"(attempt {handover['attempt']}, {handover['reason']}{usage})"
            )
    for attempt in task.report.get("attempts", []):
        lines.extend(["", f"### Attempt {attempt['number']}", "", attempt["plan"]["summary"]])
        if result := attempt.get("executor"):
            lines.append(f"- Executor exit {result['returncode']}{' (timed out)' if result['timed_out'] else ''}")
        for result in attempt.get("tests", []):
            command = " ".join(result["argv"])
            timeout = " (timed out)" if result["timed_out"] else ""
            lines.append(f"- Validation `{command}`: exit {result['returncode']}{timeout}")
    if summary := task.report.get("review"):
        lines.extend(["", summary])
    if error := task.report.get("error"):
        lines.extend(["", f"**{error['kind']}** — {error['message']}"])
    if diff := task.report.get("diff_stat"):
        lines.extend(["", "Changed files", "", *[f"    {line}" for line in diff.splitlines()]])
    return redact("\n".join(lines)) + "\n"


def write_reports(output: Path, tasks: list[Task]) -> Path:
    summary = output / "morning-report.md"
    parts = ["# NightShift report\n"]
    for task in tasks:
        atomic_write(output / f"{task.id}.json", json.dumps(redact(asdict(task)), indent=2) + "\n")
        parts.append(markdown(task))
    atomic_write(summary, "\n".join(parts))
    atomic_write(output / "overnight.log", render_activity(list(reversed(tasks))))
    return summary
