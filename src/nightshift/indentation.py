"""Keep a tab-indented file tab-indented when a small model edits it with spaces.

Small models tend to write four spaces where a file uses tabs. In languages that care (GDScript,
Python, Makefiles) a block that mixes the two doesn't parse, so one stray edit breaks the whole
file and every test that loads it. When a file was indented with tabs only before an attempt,
the lines the attempt indented with spaces are converted, before the tests run.
"""
from __future__ import annotations

from pathlib import Path

MIN_TAB_LINES = 3


def style(text: str) -> str:
    """'tabs' or 'spaces' when every indented line agrees (and there are a few), else ''."""
    tabs = spaces = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        if line.startswith("\t"):
            tabs += 1
        elif line.startswith(" "):
            spaces += 1
    if tabs >= MIN_TAB_LINES and not spaces:
        return "tabs"
    if spaces >= MIN_TAB_LINES and not tabs:
        return "spaces"
    return ""


def width(lines: list[str]) -> int:
    """The indent width the model used: the largest of 2, 4 or 8 that most of its space indents
    are multiples of (an aligned continuation line shouldn't decide it), 4 if unclear."""
    counts = [len(line) - len(line.lstrip(" ")) for line in lines]
    counts = [count for count in counts if count]
    for step in (8, 4, 2):
        if counts and sum(count % step == 0 for count in counts) >= 0.7 * len(counts):
            return step
    return 4


def repair(original: str, edited: str) -> tuple[str, int]:
    """The edited text with space indents turned into tabs, if the original used tabs only.
    Returns the text and how many lines changed."""
    if style(original) != "tabs":
        return edited, 0
    lines = edited.split("\n")
    # Leading whitespace after any tabs, so "\t    x" (a tab then spaces) counts too.
    spaced = [line.lstrip("\t") for line in lines if line.lstrip("\t").startswith(" ") and line.strip()]
    if not spaced:
        return edited, 0
    step = width(spaced)
    changed = 0
    for index, line in enumerate(lines):
        rest = line.lstrip("\t")
        if not line.strip() or not rest.startswith(" "):
            continue
        tabs = len(line) - len(rest)
        spaces = len(rest) - len(rest.lstrip(" "))
        if spaces % step:
            continue  # alignment, not indentation: leave it
        lines[index] = "\t" * (tabs + spaces // step) + rest.lstrip(" ")
        changed += 1
    return "\n".join(lines), changed


def repair_files(root: Path, originals: dict[str, str]) -> dict[str, int]:
    """Repair each edited file whose original is given; returns lines changed per file."""
    repaired = {}
    for name, original in originals.items():
        path = root / name
        if not path.is_file() or path.is_symlink():
            continue
        try:
            edited = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        fixed, count = repair(original, edited)
        if count:
            path.write_text(fixed, encoding="utf-8")
            repaired[name] = count
    return repaired


def by_extension(root: Path, names: list[str], limit: int = 400) -> dict[str, str]:
    """Which file types this project indents with tabs or spaces, from its files, for plans."""
    votes: dict[str, dict[str, int]] = {}
    for name in names[:limit]:
        suffix = Path(name).suffix.lower()
        path = root / name
        if not suffix or not path.is_file() or path.is_symlink():
            continue
        try:
            with path.open("rb") as file:
                text = file.read(16_000).decode("utf-8")
        except (OSError, UnicodeError):
            continue
        if found := style(text):
            votes.setdefault(suffix, {}).setdefault(found, 0)
            votes[suffix][found] += 1
    return {suffix: max(counts, key=counts.get) for suffix, counts in sorted(votes.items())
            if len(counts) == 1 or max(counts.values()) >= 3 * min(counts.values())}
