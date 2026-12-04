import re
from datetime import date
from pathlib import Path

from .errors import NightShiftError

MAX_BRIEF_BYTES = 24_000
LIST_ITEM = re.compile(r"^(?:[-*+] |\d+[.)] )(?:(\[[ xX]\])\s+)?(.+)$")


def read_note(path: Path) -> str:
    if not path.is_file() or path.suffix.lower() not in {".txt", ".md", ".markdown"}:
        raise NightShiftError("Choose a UTF-8 Markdown or text file.", "configuration")
    with path.open("rb") as file:
        raw = file.read(MAX_BRIEF_BYTES + 1)
    if len(raw) > MAX_BRIEF_BYTES:
        raise NightShiftError("Task notes must be 24 KB or smaller.", "configuration")
    try:
        return validate_brief(raw.decode("utf-8-sig"))
    except UnicodeError as exc:
        raise NightShiftError("Task notes must use UTF-8 text.", "configuration") from exc


def validate_brief(text: str) -> str:
    if "\0" in text or len(text.encode("utf-8")) > MAX_BRIEF_BYTES:
        raise NightShiftError("Task notes must be plain text and 24 KB or smaller.", "configuration")
    return text.strip()


def note_steps(note: str) -> list[str]:
    steps = []
    marker = None
    checked = False
    for line in note.splitlines():
        stripped = line.lstrip()
        if marker:
            if stripped.startswith(marker):
                marker = None
            continue
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            continue
        if item := LIST_ITEM.fullmatch(line):
            if item.group(1) in {"[x]", "[X]"}:
                checked = True
            else:
                steps.append(item.group(2).strip())
    if checked and not steps:
        raise NightShiftError("The note has no unchecked checklist items.", "configuration")
    return steps


def branch_label(value: str) -> str:
    if not value.strip():
        return ""
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:48].rstrip("-")
    if not slug:
        raise NightShiftError("The overnight branch name needs at least one letter or digit.", "configuration")
    return slug


def night_branch(name: str = "", today: date | None = None) -> str:
    """One branch per overnight run: nightshift/<name>, or nightshift/<local date>."""
    label = branch_label(name) or (today or date.today()).strftime("%d-%m-%Y")
    return f"nightshift/{label}"
