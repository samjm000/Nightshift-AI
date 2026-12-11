"""The night review: after a night, find what kept going wrong and suggest what would stop it.

NightShift first groups the night's failed attempts by an error signature, without any model,
and remembers each night's signatures so a problem that comes back is seen as recurring. When
something cost several attempts or recurs, the architect reads the groups and suggests fixes:
a task for the project, a setting to change, or a report for NightShift's developers. Nothing
is applied or sent on its own; the user decides.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path, PurePosixPath

from .database import timestamp
from .errors import NightShiftError
from .process import Runner, redact
from .providers.contract import REVIEW_SCHEMA, build_review_prompt, parse_review
from .tasks import Task

HISTORY_KEY = "review:history"
LATEST_KEY = "review:latest"
HISTORY_NIGHTS = 30
# A problem is worth the architect's time once it has cost this many attempts tonight, or recurs.
WORTH_REVIEWING = 2
KIND_LABELS = {"project": "Fix in the project", "setting": "Change a setting", "nightshift": "For NightShift"}
ERROR_LINES = (
    re.compile(r"Parse Error: ([^\n]+)"),
    re.compile(r"SCRIPT ERROR: ([^\n]+)"),
    re.compile(r"^(\w+(?:Error|Exception)): ([^\n]*)", re.M),
    re.compile(r"(?:^|\s)error(?:\[\w+\])?: ([^\n]+)", re.M | re.I),
    re.compile(r"^FAILED ([^\n]+)", re.M),
    re.compile(r"^Failed: ([^\n]+)", re.M),
)


def normalise(text: str) -> str:
    text = re.sub(r"res://|/[\w./-]*/([\w.-]+)", r"\1", text)        # paths down to their file names
    text = re.sub(r"\b0x[0-9a-f]+\b|\b\d+(?:\.\d+)?\b", "N", text)    # numbers and addresses
    text = re.sub(r"\s+", " ", text).strip(" .:")
    return text[:140]


def file_near(output: str, start: int, end: int) -> str:
    """The file an error is about: Godot names it on the next line, Python just before."""
    if match := re.search(r"res://([^\s:)\"']+)", output[end:end + 300]):
        return PurePosixPath(match.group(1)).name
    if found := re.findall(r'File "([^"]+)", line', output[max(0, start - 2000):start]):
        return PurePosixPath(found[-1]).name
    return ""


def signature(attempt: dict) -> tuple[str, str]:
    """A short, stable description of why an attempt failed, and an excerpt showing it. Parse
    errors group by file, whatever the message, since they share one cause: the file no longer
    loads. Other errors group by their message."""
    executor = attempt.get("executor") or {}
    if attempt.get("outcome") == "no_changes":
        return "The model changed nothing", (executor.get("stdout") or "")[-300:]
    if executor.get("timed_out"):
        return "The model ran out of time", ""
    output = "\n".join((test.get("stdout") or "") + "\n" + (test.get("stderr") or "")
                       for test in attempt.get("tests") or [] if test.get("returncode"))
    if not output and not executor.get("returncode"):
        return "", ""
    output = output or (executor.get("stderr") or executor.get("stdout") or "")
    excerpt = lambda match: output[max(0, match.start() - 150):match.end() + 250].strip()
    if match := re.search(r"Parse Error: ([^\n]+)|SyntaxError: ([^\n]*)|IndentationError: ([^\n]*)", output):
        where = file_near(output, match.start(), match.end())
        return (f"Parse error in {where}" if where else "Parse error"), excerpt(match)
    for pattern in ERROR_LINES:
        if match := pattern.search(output):
            line = " ".join(group for group in match.groups() if group)
            where = file_near(output, match.start(), match.end())
            if pattern.pattern.startswith("^Failed") or pattern.pattern.startswith("^FAILED"):
                first = re.split(r"[,\s]+", line.strip())[0]
                return f"Tests failed: {PurePosixPath(first).name}", excerpt(match)
            return normalise(line) + (f" · {where}" if where else ""), excerpt(match)
    return "Checks failed without a recognisable error", output[-400:]


def groups(tasks: list[Task], since: str) -> list[dict]:
    """Tonight's failed attempts, grouped by signature, most costly first."""
    found: dict[str, dict] = {}
    for task in tasks:
        for attempt in task.report.get("attempts", []):
            if attempt.get("started_at", "") < since or attempt.get("outcome") not in {"failed", "no_changes"}:
                continue
            key, excerpt = signature(attempt)
            if not key:
                continue
            group = found.setdefault(key, {"signature": key, "attempts": 0, "local": 0, "architect": 0,
                                           "tasks": [], "files": Counter(), "excerpts": []})
            group["attempts"] += 1
            group["architect" if attempt.get("by", "local").startswith("architect") else "local"] += 1
            title = task.description.splitlines()[0][:120]
            if title not in group["tasks"]:
                group["tasks"].append(title)
            group["files"].update((attempt.get("plan") or {}).get("files", []))
            if excerpt and len(group["excerpts"]) < 2:
                group["excerpts"].append(excerpt.strip()[-700:])
    ordered = sorted(found.values(), key=lambda group: -group["attempts"])
    for group in ordered:
        group["files"] = [name for name, _ in group["files"].most_common(6)]
    return ordered


def remember(db, night: str, found: list[dict]) -> dict[str, int]:
    """Store tonight's signatures; returns how many earlier nights saw each of them."""
    try:
        history = json.loads(db.get_meta(HISTORY_KEY) or "[]")
    except ValueError:
        history = []
    earlier = [entry for entry in history if entry.get("night") != night]
    recurring = {group["signature"]: sum(group["signature"] in entry.get("signatures", {}) for entry in earlier)
                 for group in found}
    entry = {"night": night, "signatures": {group["signature"]: group["attempts"] for group in found}}
    db.set_meta(HISTORY_KEY, json.dumps((earlier + [entry])[-HISTORY_NIGHTS:]))
    return recurring


def architects(config, home: Path) -> list[tuple[str, object, object]]:
    """Fresh architect sessions for the review: the night's own have stopped at its time limit."""
    from . import usage
    from .providers.registry import architect_for
    runner = Runner()
    found = []
    for name in config.architect.preferred():
        if name == "mock":
            continue
        adapter = architect_for(name, config.architect, runner, home)
        found.append((name, adapter, usage.guard(home, config, name, runner,
                                                 config.architect.for_provider(name).executable)))
    return found


def review(db, config, home: Path, tasks: list[Task], since: str, night: str, local_model: dict | None = None,
           connections: list | None = None) -> dict | None:
    """Review tonight. Returns the review (also kept as the latest), or None when nothing needed one."""
    found = groups(tasks, since)
    recurring = remember(db, night, found)
    worth = [group for group in found if group["attempts"] >= WORTH_REVIEWING or recurring.get(group["signature"])]
    if not worth:
        return None
    data = redact({
        "local_model": local_model or {"model": config.executor.model},
        "failures": [{**group, "recurring": recurring.get(group["signature"], 0)} for group in worth[:12]],
    })
    prompt = build_review_prompt(data)
    problems = []
    for name, adapter, reserve in connections if connections is not None else architects(config, home):
        try:
            if reserve and (why := reserve()):
                problems.append(f"{name}: {why}")
                continue
            result = parse_review(adapter.complete(prompt, REVIEW_SCHEMA), {group["signature"] for group in worth})
        except (NightShiftError, OSError, ValueError, TypeError) as exc:
            problems.append(f"{name}: {exc}")
            continue
        for finding in result["findings"]:
            finding["recurring"] = recurring.get(finding["signature"], 0)
            finding["attempts"] = next((group["attempts"] for group in worth
                                        if group["signature"] == finding["signature"]), 0)
        result.update(architect=name, night=night, time=timestamp(), groups=data["failures"],
                      local_model=data["local_model"])
        db.set_meta(LATEST_KEY, json.dumps(redact(result)))
        return result
    raise NightShiftError("No architect could review the night (" + "; ".join(problems) + ").", "architect")


def latest(db) -> dict | None:
    try:
        return json.loads(db.get_meta(LATEST_KEY) or "null")
    except ValueError:
        return None


def handover_section(result: dict | None) -> str:
    if not result:
        return ""
    lines = ["## What kept going wrong", "", result["summary"] or "The architect reviewed tonight's failures.", ""]
    for number, finding in enumerate(result["findings"], 1):
        parts = []
        if finding.get("attempts"):
            parts.append(f"{finding['attempts']} attempts tonight")
        if finding.get("recurring"):
            parts.append(f"also on {finding['recurring']} earlier night{'s' if finding['recurring'] != 1 else ''}")
        cost = f" ({', '.join(parts)})" if parts else ""
        lines.append(f"{number}. **{finding['problem']}**{cost}")
        lines.append(f"   - {KIND_LABELS[finding['kind']]}: {finding['suggestion']}")
        if finding["task"]:
            lines.append(f"   - Add it as a task: `nightshift review --add {number}`")
        if finding["kind"] == "nightshift":
            lines.append(f"   - A report for NightShift's developers: `nightshift review --report {number}`")
    return redact("\n".join(lines)) + "\n"


def report(result: dict, number: int) -> str:
    """A bug report for NightShift's developers, with nothing private in it, ready to paste."""
    finding = result["findings"][number - 1]
    group = next((item for item in result.get("groups", []) if item["signature"] == finding["signature"]), {})
    model = (result.get("local_model") or {}).get("model", "")
    text = "\n".join([
        f"### {finding['problem']}",
        "",
        f"**Suggested change:** {finding['suggestion']}",
        "",
        f"**Error signature:** `{finding['signature'] or 'n/a'}`",
        f"**Cost:** {finding.get('attempts', 0)} attempts in one night"
        + (f"; also seen on {finding['recurring']} earlier nights" if finding.get("recurring") else ""),
        f"**File types involved:** {', '.join(sorted({PurePosixPath(name).suffix for name in group.get('files', []) if PurePosixPath(name).suffix})) or 'n/a'}",
        f"**Local model:** {model or 'n/a'}",
        f"**Confidence:** {finding['confidence']}",
        "",
        "_Found by NightShift's night review. It includes the error message and file names but no code "
        "or paths; read it before you share it._",
    ])
    return redact(text)
