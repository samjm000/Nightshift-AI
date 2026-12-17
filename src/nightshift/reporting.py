import json
import re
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
                      task.description, f"Branch: {task.branch or 'not started'}"])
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


STEP_PREFIX = re.compile(r"^(?:step\s+\d+\s*[:.\-–]\s*)+", re.IGNORECASE)
FAILURE_LINE = re.compile(r"FAIL|ERROR|Error|Traceback|assert", re.IGNORECASE)


def assumption_lines(task: Task, indent: str = "") -> list[str]:
    """The guesses the architect made where the task was unclear, by step."""
    lines = []
    for item in task.report.get("assumptions", []):
        where = f"Step {item['step']}: " if item.get("step") else ""
        text = STEP_PREFIX.sub("", " ".join(item["text"].split())) if item.get("step") else " ".join(item["text"].split())
        lines.append(f"{indent}- {where}{text}")
    return lines


def failure_excerpt(output: str, limit: int = 400) -> str:
    """The lines of a check's output that say what failed, not the passing lines after them."""
    wanted = [line.rstrip() for line in output.splitlines()
              if FAILURE_LINE.search(line) and not line.lstrip().startswith(("passed", "PASS"))]
    if not wanted:
        return output.strip()[-limit:]
    excerpt = "\n".join(wanted)
    return excerpt if len(excerpt) <= limit else excerpt[:limit].rstrip() + " …"


OUTCOMES = {"passed": "passed", "failed": "failed", "no_changes": "no changes", "incomplete": "kept, unfinished"}
STOP_LABELS = {"attempt_limit": "out of attempts", "runtime": "night's time limit reached", "protocol": "unreadable architect reply",
               "interrupted": "interrupted", "authentication": "signed out", "rate_limit": "usage limit",
               "timeout": "timed out", "inference": "local model unavailable"}
# Lines in a check's output that say what went wrong: Godot parse and script errors, failing tests, tracebacks.
PROBLEM = re.compile(r"(Parse Error|SCRIPT ERROR|ERROR:|^FAIL|FAILED|Error:|Traceback|AssertionError|Exception)")


def outcome_label(attempt: dict) -> str:
    if (attempt.get("executor") or {}).get("timed_out") and attempt.get("outcome") != "passed":
        return "timed out"
    return OUTCOMES.get(attempt.get("outcome"), attempt.get("outcome") or "in progress")


def attempt_writer(attempt: dict) -> str:
    by = attempt.get("by", "local")
    return "local model" if by == "local" else f"architect ({by.split(':', 1)[1]})"


def attempt_time(attempt: dict) -> str:
    seconds = (attempt.get("executor") or {}).get("duration_seconds")
    return f" · {format_elapsed(seconds)}" if seconds else ""


def failing_lines(attempt: dict, limit: int = 8) -> list[str]:
    """The few output lines that say why validation failed, without repeats."""
    found = []
    for test in attempt.get("tests", []):
        if test.get("returncode") == 0 and not test.get("timed_out"):
            continue
        for line in (test.get("stdout", "") + "\n" + test.get("stderr", "")).splitlines():
            line = " ".join(line.split())[:240]
            if line and PROBLEM.search(line) and line not in found:
                found.append(line)
                if len(found) == limit:
                    return found
    return found


def attempt_cause(attempt: dict) -> str:
    if attempt.get("outcome") in {"passed", None}:
        return ""
    if attempt.get("outcome") == "incomplete":
        return ""
    if (attempt.get("executor") or {}).get("timed_out"):
        return "ran out of time"
    if attempt.get("outcome") == "no_changes":
        return "edited nothing"
    problems = failing_lines(attempt, 20)
    specific = next((line for line in problems if re.search(r"Parse Error|SCRIPT ERROR|^FAIL:", line)), None)
    return (specific or (problems[0] if problems else ""))[:160]


def render_ledger(task: Task) -> str:
    lines = [
        f"# NightShift ledger · {task.id}",
        "",
        task.description,
        "",
        f"Branch: {task.branch or 'assigned when the run starts'}",
        f"Source: {task.base_ref or 'refs/heads/' + task.protected_branch}",
        f"State: {task.status}",
        f"Architect: {task.architect or 'unassigned'}",
        f"Updated (UTC): {task.updated_at}",
        f"Run time: {format_elapsed(task.report.get('elapsed_seconds', 0))}",
    ]
    from .metrics import utilisation, utilisation_line  # metrics imports this module
    if used := utilisation_line(utilisation([task])):
        lines.append(f"Local model: {used}")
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
                verification = (f"{checks} validation command{'s' * (checks != 1)} passed" if checks
                                else "no validation commands configured")
                lines.append(f"  - Reviewed by {step['architect']} at {step['completed_at']} ({verification}).")
                lines.append(f"  - Files: {', '.join(step['files'])}")
                lines.append(f"  - Review: {' '.join(step['review'].split())[:500]}")
    if guesses := assumption_lines(task):
        lines.extend(["", "## Assumptions made for you", "",
                      "The task was unclear here, so the architect went with its best guess:", "", *guesses])
    attempts = [attempt for attempt in task.report.get("attempts", []) if attempt.get("run", 0) == task.run]
    if attempts:
        ran = [item for item in attempts if item.get("run", 0) == task.run]
        if len(ran) > 1:
            lines.extend(["", "## Attempts this run", ""])
            for item in ran:
                lines.append(f"- Attempt {item['number']} · {attempt_writer(item)} · {outcome_label(item)}"
                             f"{attempt_time(item)}" + (f" · {cause}" if (cause := attempt_cause(item)) else ""))
        lines.extend(["", "## Latest attempt", ""])
        attempt = attempts[-1]
        by = attempt.get("by", "local")
        writer = "the local model" if by == "local" else f"written by the architect ({by.split(':', 1)[1]}) after the local model's attempts"
        lines.append(f"Attempt {attempt['number']}: {outcome_label(attempt)} · {writer}")
        lines.append(attempt["plan"]["summary"][:1000])
        if (attempt.get("executor") or {}).get("timed_out"):
            lines.append("- Ran out of time before finishing its edit.")
        for test in attempt.get("tests", []):
            lines.append(f"- Validation: exit {test['returncode']}" + (" (timeout)" if test["timed_out"] else ""))
        if problems := failing_lines(attempt):
            lines.extend(["", "Failing checks:", "", *("    " + line for line in problems), ""])
        if review := attempt.get("review"):
            lines.append(f"- Review: kept, but unfinished. {' '.join(review.split())[:1000]}")
    if handovers := task.report.get("handovers"):
        lines.extend(["", "## Architect handovers", ""])
        for event in handovers:
            lines.append(f"- {event['time']}: {event['from']} → {event['to']} ({event['reason']})")
    if error := task.report.get("error"):
        lines.extend(["", "## Why it stopped", "", f"Stopped: {STOP_LABELS.get(error['kind'], error['kind'])} · "
                      f"{error['message'][:1000]}"])
    if runs := task.report.get("previous_runs"):
        lines.extend(["", "## Previous runs", "",
                      "Retried by you. Their attempts are kept for the architect, and this run starts afresh.", ""])
        for index, run in enumerate(runs, 1):
            outcomes = ", ".join(run["outcomes"]) or "no attempts"
            lines.append(f"- Run {index}: {run['status']} at {run['ended_at']} · {run['attempts']} "
                         f"attempt{'s' * (run['attempts'] != 1)} ({outcomes})")
            if error := run.get("error"):
                lines.append(f"  - {error['kind']}: {' '.join(error['message'].split())[:600]}")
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


AIDER_TOKENS = re.compile(r"Tokens: ([\d.]+)(k?) sent, ([\d.]+)(k?) received", re.IGNORECASE)
SLOW_TOKENS_PER_SECOND = 8.0
# Below this many generated tokens, Aider's own start-up time dominates the measurement.
MEASURABLE_TOKENS = 400


def executor_tokens(stdout: str) -> tuple[int, int]:
    """Total (sent, received) tokens from Aider's per-request "Tokens: …" lines."""
    sent = received = 0
    for match in AIDER_TOKENS.finditer(stdout):
        sent += round(float(match.group(1)) * (1000 if match.group(2) else 1))
        received += round(float(match.group(3)) * (1000 if match.group(4) else 1))
    return sent, received


def task_tokens(task: Task) -> dict | None:
    """Local model throughput: tokens received per second of executor time."""
    sent = received = 0
    seconds = 0.0
    for attempt in task.report.get("attempts", []):
        if (tokens := attempt.get("tokens")) and tokens.get("received") and (result := attempt.get("executor")):
            sent, received = sent + tokens["sent"], received + tokens["received"]
            seconds += result.get("duration_seconds", 0)
    if not received or seconds <= 0:
        return None
    return {"sent": sent, "received": received, "per_second": received / seconds}


def check_runs(attempt: dict) -> list[dict]:
    """Every run of the checks an attempt made: the last, and any a local repair pass replaced."""
    return [*(attempt.get("repair") or {}).get("tests", []), *attempt.get("tests", [])]


def task_timing(task: Task) -> dict[str, float]:
    """Split a task's active time into executor, validation, and architect (the remainder)."""
    attempts = task.report.get("attempts", [])
    # Time the architect spent writing a takeover change counts as architect time, not local model time.
    executor = sum((attempt.get("executor") or {}).get("duration_seconds", 0) for attempt in attempts
                   if attempt.get("by", "local") == "local")
    validation = sum(test.get("duration_seconds", 0) for attempt in attempts for test in check_runs(attempt))
    total = task.report.get("elapsed_seconds", 0)
    return {"total": total, "executor": executor, "validation": validation,
            "architect": max(0.0, total - executor - validation)}


def render_handover(run: list[Task], waiting: list[Task], branch: str, started: str, finished: str,
                    ahead: int | None = None, stopped: str = "", published=None) -> str:
    """The end-of-night handover: what was done, what went wrong, and where the time went."""
    done = [task for task in run if task.status == "completed"]
    # The night stopped early only if the last task failed with others still waiting; otherwise it carried on.
    blocker = run[-1] if run and run[-1].status != "completed" and waiting else None
    span = (datetime.fromisoformat(finished) - datetime.fromisoformat(started)).total_seconds()
    lines = ["# NightShift over", "",
             f"Branch: `{branch}`" + (f" · {ahead} commit{'s' * (ahead != 1)} to review" if ahead is not None else ""),
             f"Started: {started[:16].replace('T', ' ')} UTC",
             f"Finished: {finished[:16].replace('T', ' ')} UTC · {format_elapsed(span)}",
             f"Result: {len(done)} of {len(run)} task{'s' * (len(run) != 1)} completed"
             + (f", stopped at \"{' '.join(blocker.description.split())}\"" if blocker else "")]
    if waiting:
        lines.append(f"Still queued: {len(waiting)} task{'s' * (len(waiting) != 1)}")
    if published is not None and published.summary():
        lines.append(f"GitHub: {published.summary()}")
    lines.extend(["", "## Tasks", ""])
    if not run:
        lines.append("No tasks ran." + (f" {stopped}" if stopped else ""))
    for index, task in enumerate(run, 1):
        mark = "✓" if task.status == "completed" else "✗"
        commit = f" · `{task.commit_sha[:7]}`" if task.commit_sha else ""
        lines.append(f"{index}. {mark} {' '.join(task.description.split())} — {task.status}{commit}"
                     f" · {format_elapsed(task.report.get('elapsed_seconds', 0))}"
                     f" · {task.attempts} attempt{'s' * (task.attempts != 1)}"
                     f" · {task.architect or 'no architect'}")
    problems = []
    for task in run:
        name = " ".join(task.description.split())
        if error := task.report.get("error"):
            problems.append(f"- **{name}** ({error['kind']}): {' '.join(error['message'].split())[:600]}")
            attempt = (task.report.get("attempts") or [{}])[-1]
            for test in attempt.get("tests", []):
                if test["returncode"] != 0 or test["timed_out"]:
                    tail = failure_excerpt(f"{test['stdout']}\n{test['stderr']}")
                    problems.append(f"  - Validation `{' '.join(test['argv'])}` exited {test['returncode']}"
                                    + (" (timed out)" if test["timed_out"] else "")
                                    + (f":\n\n    " + tail.replace("\n", "\n    ") if tail else ""))
                    break
            if (result := attempt.get("executor")) and (result["returncode"] != 0 or result["timed_out"]):
                problems.append(f"  - Executor exited {result['returncode']}"
                                + (" (timed out)" if result["timed_out"] else ""))
        retries = task.attempts - len({attempt.get("step") for attempt in task.report.get("attempts", [])})
        if task.status == "completed" and retries:
            problems.append(f"- **{name}** needed {retries} repair attempt{'s' * (retries != 1)} before passing.")
        for event in task.report.get("handovers", []):
            problems.append(f"- **{name}**: architect handover {event['from']} → {event['to']} ({event['reason']})")
        if ((tokens := task_tokens(task)) and tokens["received"] >= MEASURABLE_TOKENS
                and tokens["per_second"] < SLOW_TOKENS_PER_SECOND):
            problems.append(f"- **{name}**: the local model was slow, {tokens['per_second']:.1f} tokens/s "
                            f"(under {SLOW_TOKENS_PER_SECOND:g}). Try a smaller model or more GPU offload.")
    if stopped and run:
        problems.append(f"- Run stopped: {stopped}")
    if published is not None and published.problem:
        problems.append(f"- **GitHub**: {published.problem} The branch is still on this computer.")
    if waiting and blocker:
        problems.append(f"- Not started, because the night stopped at the task above: "
                        + "; ".join(" ".join(task.description.split()) for task in waiting[:10]))
    lines.extend(["", "## Problems", "", *(problems or ["None."])])
    guessed = [(task, lines_) for task in run if (lines_ := assumption_lines(task, "  "))]
    if guessed:
        lines.extend(["", "## Assumptions to check", "",
                      "Where a task was unclear, the architect made its best guess instead of stopping:", ""])
        for task, items in guessed:
            lines.extend([f"- **{' '.join(task.description.split())}**", *items])
    lines.extend(["", "## Where the time went", "",
                  "| Task | Total | Architect | Executor | Validation | Tokens/s |", "|---|---|---|---|---|---|"])
    measured = []
    for task in run:
        timing = task_timing(task)
        tokens = task_tokens(task)
        if tokens:
            measured.append(tokens)
        speed = f"{tokens['per_second']:.1f}" if tokens else "—"
        times = " | ".join(format_elapsed(timing[key]) for key in ("total", "architect", "executor", "validation"))
        lines.append(f"| {' '.join(task.description.split())[:60]} | {times} | {speed} |")
    if measured:
        received = sum(item["received"] for item in measured)
        seconds = sum(item["received"] / item["per_second"] for item in measured)
        caveat = (" Too few tokens to judge the model's speed: Aider's start-up dominates short runs."
                  if received < MEASURABLE_TOKENS else "")
        lines.extend(["", f"Local model: {received:,} tokens generated at {received / seconds:.1f} tokens/s "
                          f"({sum(item['sent'] for item in measured):,} sent), measured over each whole Aider run "
                          f"including start-up and prompt processing.{caveat}"])
    else:
        lines.extend(["", "Token speed: no local model tokens were reported this run."])
    return redact("\n".join(lines)) + "\n"


def write_handover(output: Path, content: str, finished: str) -> Path:
    path = output / "handover.md"
    atomic_write(path, content)
    atomic_write(output / "handovers" / f"{finished[:19].replace(':', '')}.md", content)
    return path


LIGHTS = {"grey": "Queued", "red": "Working", "amber": "Completed",
          "green": "On GitHub", "blocked": "Failed or blocked", "parked": "Backlog", "off": "Written off"}


def task_light(task: Task, pushing: bool) -> str:
    """The dashboard light. Green only when GitHub has the task's last commit, never on a model's say-so."""
    status = task.status
    if status == "backlog":
        return "parked"
    if status == "written_off":
        return "off"
    if status in {"failed", "blocked", "interrupted"}:
        return "blocked"
    if status in {"planning", "implementing", "validating"}:
        return "red"
    if status == "completed":
        if task.checkpoint:
            return "amber"
        commits = task.report.get("commits", [])
        if pushing and commits and task.report.get("pushed_commit") == commits[-1]:
            return "green"
        return "amber"
    return "grey"


def step_lights(task: Task, pushing: bool) -> list[dict]:
    lights = []
    active = task.next_step if task.status in {"planning", "implementing", "validating"} else None
    for index, step in enumerate(task.report.get("steps", []), 1):
        if step.get("completed_at"):
            if step.get("commit"):
                light = "green" if pushing and step.get("pushed") else "amber"
            else:  # nothing to commit for this step: it is as safe as the task's last push
                commits = task.report.get("commits", [])
                light = "green" if pushing and (not commits or task.report.get("pushed_commit") == commits[-1]) \
                    else "amber"
        elif index == active:
            light = "red"
        elif index == task.next_step and task.status in {"failed", "blocked", "interrupted"}:
            light = "blocked"
        else:
            light = "grey"
        lights.append({"description": " ".join(step["description"].split())[:200], "light": light,
                       "commit": (step.get("commit") or "")[:7]})
    return lights


def render_progress(tasks: list[Task], branch: str) -> str:
    """The draft pull request body while the night is still running."""
    lines = ["# NightShift in progress", "", f"Branch: `{branch}`",
             f"Updated: {datetime.now(UTC).isoformat(timespec='minutes').replace('T', ' ')} UTC", "", "## Tasks", ""]
    for task in tasks:
        light = task_light(task, True)
        lines.append(f"- **{LIGHTS[light]}** · {' '.join(task.description.split())}")
        for step in step_lights(task, True):
            commit = f" `{step['commit']}`" if step["commit"] else ""
            lines.append(f"  - {LIGHTS[step['light']]} · {step['description']}{commit}")
        if guesses := assumption_lines(task, "  "):
            lines.append("  - Assumptions to check:")
            lines.extend("  " + line for line in guesses)
    lines.extend(["", "Opened as a draft by NightShift AI. Nothing is merged automatically."])
    return redact("\n".join(lines)) + "\n"
