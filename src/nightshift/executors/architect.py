"""The architect takes over: after the local model has used its attempts, the premium architect
writes the change itself, so a step doesn't fail for want of a stronger model.

The architect gets file tools only: it can read and edit files in the task's worktree, and
cannot run commands, use the network or MCP servers. NightShift's own checks still apply
afterwards: only the plan's files may change, and the user's validation commands decide
whether the change is accepted.
"""
import json
import os
import re
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from ..config import ArchitectSettings
from ..errors import NightShiftError
from ..git_manager import safe_path, shareable
from ..process import Result, Runner, adapter_failure, require_flags
from ..providers.base import Plan
from ..providers.antigravity import WORKSPACE_EXTENSIONS, AntigravityArchitect, settings_profile
from ..providers.codex import DISABLED as CODEX_DISABLED
from ..providers.codex_settings import environment as codex_environment, needs_structured_edits, settings_info
from ..providers.contract import result_event
from .base import Executor

TAKEOVER_PROVIDERS = {"claude", "codex", "agy", "mock"}
CLAUDE_FLAGS = ["--print", "--output-format", "--tools", "--strict-mcp-config", "--mcp-config",
                "--setting-sources", "--permission-mode", "--no-session-persistence", "--disable-slash-commands"]


def takeover_prompt(plan: Plan, feedback: dict,
                    finish: str = "When the files are edited, reply with one short sentence describing the change.") -> str:
    lines = [
        "You are taking over a coding step that a smaller local model could not get right.",
        "Make the change yourself by editing files. Edit only the files listed below; do not create, "
        "rename or delete any other file. Do not try to run commands: the user's validation runs "
        "afterwards and decides whether the change is accepted.",
        "", "Files you may edit:", *(f"- {name}" for name in plan.files),
        "", "What to do:", plan.instructions.strip(),
    ]
    tests = [test for test in feedback.get("tests", []) if test.get("returncode") or test.get("timed_out")]
    if tests:
        lines += ["", "The last attempt failed validation:"]
        for test in tests[:3]:
            output = (test.get("stderr") or test.get("stdout") or "").strip()[-1500:]
            errors = test.get("errors") or []
            lines.append(f"$ {' '.join(test.get('argv', []))} (exit {test.get('returncode')})\n"
                         + (("Errors:\n" + "\n".join(errors) + "\n…\n") if errors else "") + output)
    elif (executor := feedback.get("executor")) and executor.get("returncode"):
        lines += ["", "The last attempt's editor failed:", (executor.get("stderr") or executor.get("stdout") or "")[-1500:]]
    if originals := feedback.get("originals"):
        lines += ["", "Earlier attempts on this step changed these files. Here they are as they were before "
                  "those attempts, so you can put back anything an attempt removed or broke:"]
        lines += [f"=== {name} (original) ===\n{text}" for name, text in originals.items()]
    lines += ["", finish]
    return "\n".join(lines)


def session_files(session, plan: Plan, worktree: Path) -> set[str]:
    """Plan files the session has already seen exactly as they are now."""
    from ..providers.codex_sessions import file_hash
    return {name for name in plan.files
            if session.seen.get(name) and session.seen[name] == file_hash(safe_path(worktree, name))}


def remember_files(session, plan: Plan, worktree: Path) -> None:
    """After a turn the session knows the plan's files as they now are, its own edits included."""
    from ..providers.codex_sessions import file_hash
    for name in plan.files:
        session.seen[name] = file_hash(safe_path(worktree, name))


# The most file text pasted into a prompt for an editor with no way to read files itself.
MAX_INLINE = 600_000
# Of that, the most given to files the instructions mention but the plan doesn't edit.
MAX_REFERENCES = 200_000
PATH_LIKE = re.compile(r"[\w.-]+(?:/[\w.-]+)*\.\w+")


def referenced_files(plan: Plan, worktree: Path) -> list[str]:
    """Files the instructions name, or that file operations copied or moved from, which exist and the
    plan doesn't edit: an editor that can't read files sees them, so it can copy from them or match them."""
    named = [*PATH_LIKE.findall(plan.instructions),
             *(item["from"] for item in plan.operations if item.get("action") != "delete")]
    found = []
    for name in dict.fromkeys(named):
        if name in plan.files or not shareable(name):
            continue
        try:
            if safe_path(worktree, name).is_file():
                found.append(name)
        except NightShiftError:
            continue
    return found


def with_files(prompt: str, plan: Plan, worktree: Path,
               how: str = "You can't read files in this session, so here they are as they are now. Edit them "
                          "with apply_patch.", unchanged: set[str] = frozenset(), references: bool = True) -> str:
    """The prompt followed by the plan's files as they are now, for an editor that can patch
    files but not read them (Codex with its shell off)."""
    parts, budget = [], MAX_INLINE
    shown, room = [], MAX_REFERENCES
    for name in referenced_files(plan, worktree) if references else []:
        path = safe_path(worktree, name)
        try:
            if path.stat().st_size > room:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\0" in data[:1024]:
            continue  # Binary: nothing an editor can read.
        text = data.decode("utf-8", errors="replace")
        if len(text) > room:
            continue
        room -= len(text)
        shown.append(f"=== {name} (for reference only: read it, don't edit it) ===\n{text}")
    budget -= MAX_REFERENCES - room
    for name in plan.files:
        path = safe_path(worktree, name)
        if not path.is_file():
            parts.append(f"=== {name} (does not exist yet; create it) ===")
            continue
        if name in unchanged:
            parts.append(f"=== {name} (unchanged since you last saw it in this session) ===")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if len(text) > budget:
            parts.append(f"=== {name} (too long to include; leave it unchanged) ===")
            continue
        budget -= len(text)
        parts.append(f"=== {name} ===\n{text}")
    return prompt + "\n\n" + how + "\n\n" + "\n\n".join(parts + shown)


class ClaudeEditor(Executor):
    def __init__(self, settings: ArchitectSettings, runner: Runner):
        self.settings = settings
        self.runner = runner
        self.feedback: dict = {}

    def implement(self, plan: Plan, worktree: Path) -> Result:
        for name in plan.files:
            safe_path(worktree, name)
        require_flags(self.runner, self.settings.executable, worktree, CLAUDE_FLAGS)
        result = self.runner.run([
            self.settings.executable, "--print", "--output-format", "json",
            # File tools only: no shell, no web, no MCP, no project or user settings, no saved session.
            "--tools", "Read,Edit,Write", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--setting-sources", "", "--permission-mode", "acceptEdits", "--no-session-persistence",
            "--disable-slash-commands", *self.settings.args,
        ], worktree, self.settings.timeout_seconds, input_text=takeover_prompt(plan, self.feedback))
        if not result.ok:
            error = adapter_failure(result, "Claude")
            if error.blocks:
                raise error
            return result
        from ..tokens import from_claude
        self.last_tokens = from_claude(result.stdout)
        try:
            response = json.loads(result.stdout)
            failed = not isinstance(response, dict) or response.get("is_error")
        except ValueError:
            failed = True
        if failed:
            return Result(result.argv, 1, result.stdout, result.stderr or "Claude reported an error.",
                          False, result.duration_seconds)
        return result


def codex_messages(stdout: str) -> str:
    """What Codex said and which files it changed, from its --json events, as readable text."""
    lines = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item") if isinstance(event, dict) else None
        if event.get("type") != "item.completed" or not isinstance(item, dict):
            continue
        if item.get("type") == "agent_message" and item.get("text"):
            lines.append(str(item["text"]))
        elif item.get("type") == "file_change":
            changes = item.get("changes") or []
            lines.append("Changed: " + ", ".join(str(change.get("path", "")) for change in changes if isinstance(change, dict)))
    return "\n".join(lines) if lines else stdout


class CodexEditor(Executor):
    """Codex in a workspace-write sandbox with its shell tool disabled, editing through apply_patch.
    Without a shell it has no way to read files, so the prompt carries them."""

    def __init__(self, settings: ArchitectSettings, runner: Runner):
        from ..providers.codex import CodexArchitect
        self.settings = settings
        self.runner = runner
        self.feedback: dict = {}
        # Runs the kept editing sessions; its own planning sessions aren't used.
        self.planner = CodexArchitect(settings, runner)

    def implement(self, plan: Plan, worktree: Path) -> Result:
        settings_info(self.settings)
        for name in plan.files:
            safe_path(worktree, name)
        if self.session:
            return self.in_session(plan, worktree)
        with TemporaryDirectory(prefix="nightshift-codex-edit-") as directory:
            runtime = Path(directory)
            result = self.runner.run([
                self.settings.executable, "exec", "--sandbox", "workspace-write", "--ephemeral",
                "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check", "--color", "never",
                "--config", 'web_search="disabled"', "--config", 'approval_policy="never"',
                "--config", f"sqlite_home={json.dumps(str(runtime))}",
                "--config", f"log_dir={json.dumps(str(runtime))}",
                *(value for feature in CODEX_DISABLED for value in ("--disable", feature)),
                "--json", *self.settings.args, "-",
            ], worktree, self.settings.timeout_seconds,
                input_text=with_files(takeover_prompt(plan, self.feedback), plan, worktree),
                env=codex_environment(self.settings))
        from ..tokens import from_codex
        self.last_tokens = from_codex(result.stdout)
        result = replace(result, stdout=codex_messages(result.stdout))
        if not result.ok:
            error = adapter_failure(result, "Codex")
            if error.blocks:
                raise error
        return result

    def in_session(self, plan: Plan, worktree: Path) -> Result:
        """Edit in the task's editing session: later turns carry only the files that changed since
        the session last saw them."""
        sessions = self.planner.sessions
        key = f"{self.session}:edit"
        session = sessions.get(key)
        resumed = session is not None
        session = session or sessions.start(key)
        unchanged = session_files(session, plan, worktree) if resumed else set()
        prompt = with_files(takeover_prompt(plan, self.feedback), plan, worktree, unchanged=unchanged)
        result = self.planner.session_turn(prompt, None, (), session, "workspace-write", worktree)
        self.last_tokens = self.planner.last_tokens
        if not result.ok and resumed:
            # The kept session couldn't be resumed: once more in a fresh one, with every file.
            sessions.end(key)
            spent = self.last_tokens
            session = sessions.start(key)
            prompt = with_files(takeover_prompt(plan, self.feedback), plan, worktree)
            result = self.planner.session_turn(prompt, None, (), session, "workspace-write", worktree)
            from ..providers.codex import add_tokens
            self.last_tokens = add_tokens(spent, self.planner.last_tokens)
        remember_files(session, plan, worktree)
        result = replace(result, stdout=codex_messages(result.stdout))
        if not result.ok:
            sessions.end(key)
            error = adapter_failure(result, "Codex")
            if error.blocks:
                raise error
        return result

    def end_task(self, task_id: str) -> None:
        self.planner.sessions.end_task(task_id)


EDIT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["summary", "edits"],
    "properties": {
        "summary": {"type": "string"},
        "edits": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["path", "search", "replace"],
            "properties": {"path": {"type": "string"}, "search": {"type": "string"},
                           "replace": {"type": "string"}}}},
    },
}
EDIT_FINISH = (
    "Everything you need is in this message: the files to edit, and any file the instructions name, are "
    "included below. You can't read or open anything else and needn't try, so don't reply that you are "
    "reading a file: write the edits now. "
    "Return the change as edits, not prose. Each edit names one of the files above, a search text copied "
    "exactly from that file (whole lines, enough of them to appear exactly once), and the text to put in "
    "its place. To create a file, or to rewrite one completely, give an empty search and the whole new "
    "content as replace. Edits to the same file apply in order. Put one short sentence describing the "
    "change in summary.")


def loose_replace(text: str, search: str, new: str, given: list[str] | None = None) -> str | None:
    """Replace a search text copied with slips in whitespace: the same lines once each line's
    surrounding whitespace is ignored, found exactly once. The replacement is re-indented by the
    difference between the file's indentation and the search text's. None if no single match."""
    lines, wanted = text.splitlines(keepends=True), search.strip("\n").splitlines()
    if not wanted or not any(line.strip() for line in wanted):
        return None
    stripped = [line.strip() for line in wanted]
    starts = [index for index in range(len(lines) - len(wanted) + 1)
              if all(lines[index + offset].strip() == stripped[offset] for offset in range(len(wanted)))]
    if len(starts) != 1:
        return None
    start = starts[0]
    first = next(offset for offset, line in enumerate(wanted) if line.strip())
    have = lines[start + first][:len(lines[start + first]) - len(lines[start + first].lstrip())]
    reference = given if given is not None else wanted
    first_given = next((offset for offset, line in enumerate(reference) if line.strip()), 0)
    gave = reference[first_given][:len(reference[first_given]) - len(reference[first_given].lstrip())]
    replacement = []
    for line in new.splitlines():
        if line.strip() and line.startswith(gave):
            line = have + line[len(gave):]
        elif line.strip() and not gave:
            line = have + line
        replacement.append(line + "\n")
    end = lines[start + len(wanted) - 1]
    if replacement and not end.endswith("\n"):
        replacement[-1] = replacement[-1][:-1]
    return "".join(lines[:start] + replacement + lines[start + len(wanted):])


# How alike a search text and the file's lines must be for a close match, and by how much the best
# match must beat the next, so a slip in copying is forgiven but a guess at the wrong place isn't.
CLOSE_MATCH = 0.9
CLOSE_MARGIN = 0.05


def close_replace(text: str, search: str, new: str) -> str | None:
    """Replace a search text copied with small slips (a changed word, a missing comma): the one run
    of the file's lines, as many as the search has, that reads almost the same. Searches of at least
    three lines only, where a near match is unlikely to be chance. None if no clear match."""
    from difflib import SequenceMatcher
    lines, wanted = text.splitlines(keepends=True), search.strip("\n").splitlines()
    if sum(bool(line.strip()) for line in wanted) < 3 or len(lines) < len(wanted):
        return None
    target = "\n".join(line.strip() for line in wanted)
    scores = []
    for start in range(len(lines) - len(wanted) + 1):
        window = "\n".join(line.strip() for line in lines[start:start + len(wanted)])
        matcher = SequenceMatcher(None, target, window, autojunk=False)
        if matcher.real_quick_ratio() >= CLOSE_MATCH and matcher.quick_ratio() >= CLOSE_MATCH:
            scores.append((matcher.ratio(), start))
    scores.sort(reverse=True)
    if not scores or scores[0][0] < CLOSE_MATCH or (len(scores) > 1 and scores[1][0] > scores[0][0] - CLOSE_MARGIN):
        return None
    start = scores[0][1]
    exact = "".join(lines[start:start + len(wanted)])
    return loose_replace(text, exact, new, wanted)


NOT_APPLIED = "The edits that worked were applied; these need another go:\n"
# How many times an editor whose edits didn't all apply is shown the files as they now are and asked
# for the missing ones, within the same attempt, before the attempt is judged as it stands.
EDIT_RETRIES = 2


def retry_prompt(problems: list[str]) -> str:
    """Asks again for edits that didn't apply or left a file that doesn't parse, as a tool would that
    says at once a patch didn't fit."""
    return ("Some of your edits need another go; the rest are already in the files.\n" + "\n".join(problems)
            + "\n\nSend only the edits still needed, each search text copied exactly from the files as "
              "they are now (below), with enough lines to appear exactly once. Don't repeat edits already "
              "applied.")


def file_texts(worktree: Path, names) -> dict[str, str | None]:
    """The files as they are now (None for one that doesn't exist), to tell later which an edit broke."""
    found = {}
    for name in names:
        path = safe_path(worktree, name)
        try:
            found[name] = path.read_text(encoding="utf-8") if path.is_file() else None
        except (OSError, UnicodeError):
            found[name] = None
    return found


def syntax_problems(worktree: Path, before: dict[str, str | None], failed: dict[str, list[str]]) -> list[str]:
    """Python files the edits left unparseable, where they parsed before (or are new): caught here in
    a second, rather than by the whole test suite, so the writer can fix them within the attempt.
    A file that didn't parse before isn't blamed on the edits."""
    import ast
    from ..indentation import repair, style
    problems = []
    for name, original in before.items():
        if not name.endswith(".py"):
            continue
        path = safe_path(worktree, name)
        try:
            text = path.read_text(encoding="utf-8") if path.is_file() else None
        except (OSError, UnicodeError):
            continue
        if text is None or text == original:
            continue
        if original is not None:
            try:
                ast.parse(original, name)
            except (SyntaxError, ValueError):
                continue
        try:
            ast.parse(text, name)
        except (TabError, IndentationError) as error:
            if original is not None and style(original) == "tabs" and parses(repair(original, text)[0]):
                # Spaces in a tab-indented file that NightShift's indentation repair fixes after the edit.
                continue
            problems.append(syntax_report(name, text, error))
            failed.setdefault(name, []).append(problems[-1])
        except SyntaxError as error:
            problems.append(syntax_report(name, text, error))
            failed.setdefault(name, []).append(problems[-1])
        except ValueError as error:
            problem = f"{name} no longer parses: {error}"
            problems.append(problem)
            failed.setdefault(name, []).append(problem)
    return problems


OUTSIDE = "(files outside the plan)"


class EditRounds:
    """What an editor's rounds of edits still owe, across its in-attempt retries. Each missed edit
    stays owed until a later round applies a new edit to its file (an edit re-sent after it already
    applied doesn't count), and a file the edits broke stays owed until it parses, so an edit the
    model leaves out of its retry isn't forgotten. A retry is shown the edits that missed."""

    def __init__(self, plan: Plan, worktree: Path, applied: set[tuple[str, str, str]] | None = None):
        self.plan, self.worktree = plan, worktree
        self.before = file_texts(worktree, plan.files)
        self.misses: dict[str, list[tuple[str, dict]]] = {}
        self.broken: list[str] = []
        self.outside: list[str] = []
        # Edits applied so far in the attempt; shared with a repair pass, which may send them again.
        self.applied: set[tuple[str, str, str]] = set() if applied is None else applied
        self.skipped: list[str] = []
        self.broken_files: set[str] = set()

    def apply(self, edits: list[dict]) -> None:
        failed: dict[str, list[str]] = {}
        missed: list[dict] = []
        done: list[dict] = []
        problems = apply_edits(edits, self.plan, self.worktree, self.skipped, failed, missed,
                               already=self.applied, done=done)
        self.applied.update((edit.get("path", ""), edit.get("search", ""), edit.get("replace", "")) for edit in done)
        # Every edit named a file outside the plan: nothing applied, and the model should hear why.
        self.outside = [item for item in problems if not any(item in found for found in failed.values())]
        for edit in done:
            # A new edit applied to the file: it settles the oldest edit still owed there.
            if owed := self.misses.get(edit.get("path", "")):
                owed.pop(0)
        # problems lists the misses in edit order, as missed does.
        for edit, problem in zip(missed, [item for item in problems if item not in self.outside]):
            self.misses.setdefault(edit.get("path", ""), []).append((problem, edit))
        self.misses = {name: owed for name, owed in self.misses.items() if owed}
        broken: dict[str, list[str]] = {}
        syntax_problems(self.worktree, self.before, broken)
        self.broken = [item for name in sorted(broken) for item in broken[name]]
        self.broken_files = set(broken)

    @property
    def problems(self) -> list[str]:
        return ([problem for name in sorted(self.misses) for problem, _ in self.misses[name]]
                + self.broken + self.outside)

    @property
    def missed(self) -> list[dict]:
        return [edit for name in sorted(self.misses) for _, edit in self.misses[name]]

    def retry(self, instructions: str | None = None) -> str:
        """The retry request: the task when the model has no memory of it, what still needs doing,
        and the edits that missed, so the model knows what each problem refers to."""
        lines = [f"The task:\n{instructions.strip()}\n"] if instructions else []
        lines.append(retry_prompt(self.problems))
        if self.missed:
            lines.append("\nThe edits of yours that didn't apply:\n" + json.dumps(self.missed, indent=1)[:6000])
        return "\n".join(lines)

    @property
    def files(self) -> list[str]:
        return sorted(name for name in {*self.misses, *self.broken_files} if name in self.plan.files)


def unindented(text: str) -> str:
    """The text with each line's indentation dropped: an applied edit's lines may since have been
    re-indented (by the loose match, or the tab repair)."""
    return "\n".join(line.strip() for line in text.splitlines())


def parses(text: str) -> bool:
    import ast
    try:
        ast.parse(text)
    except (SyntaxError, ValueError):
        return False
    return True


def syntax_report(name: str, text: str, error: SyntaxError) -> str:
    lines = text.splitlines()
    where = error.lineno or 0
    shown = "\n".join(f"{number:>5}: {lines[number - 1]}"
                      for number in range(max(1, where - 3), min(len(lines), where + 2) + 1))
    return (f"{name} no longer parses: {type(error).__name__}: {error.msg} (line {where}). "
            f"Lines around it now:\n{shown}")


def problem_report(problems: list[str]) -> str:
    """The stderr of an editor whose edits still had problems after its retries."""
    return NOT_APPLIED + "\n".join(problems)


def apply_edits(edits: list[dict], plan: Plan, worktree: Path, skipped: list[str] | None = None,
                failed: dict[str, list[str]] | None = None, missed: list[dict] | None = None,
                already: set[tuple[str, str, str]] = frozenset(), done: list[dict] | None = None) -> list[str]:
    """Apply search-and-replace edits to the plan's files. Returns the edits that couldn't be applied;
    the rest are written, so a plan with one stale search text loses that edit, not all of them, and
    the next plan builds on what was done. Edits to files outside the plan are left out (the caller
    hears which through skipped)."""
    texts: dict[str, str] = {}
    applied: set[str] = set()
    problems = []
    skipped_edits = [] if skipped is None else skipped
    for number, edit in enumerate(edits, 1):
        name, search, new = edit.get("path", ""), edit.get("search", ""), edit.get("replace", "")
        if name not in plan.files:
            skipped_edits.append(f"Edit {number}: {name!r} is not one of the files this step may change, "
                                 "so it was left out.")
            continue
        path = safe_path(worktree, name)
        if name not in texts:
            texts[name] = path.read_text(encoding="utf-8") if path.is_file() else ""
        if not search:
            texts[name] = new
            applied.add(name)
            if done is not None:
                done.append(edit)
            continue
        found = texts[name].count(search)
        if (name, search, new) in already and unindented(new) in unindented(texts[name]):
            # Sent again on a retry after it already applied this attempt: applying it twice would
            # duplicate it (an insertion keeps its search text, so it would still be found).
            continue
        if found == 1:
            texts[name] = texts[name].replace(search, new, 1)
            applied.add(name)
            if done is not None:
                done.append(edit)
            continue
        if found == 0 and ((loose := loose_replace(texts[name], search, new)) is not None
                           or (loose := close_replace(texts[name], search, new)) is not None):
            texts[name] = loose
            applied.add(name)
            if done is not None:
                done.append(edit)
            continue
        problem = (f"Edit {number} to {name}: the search text appears {found} times, not once"
                   + (" (copy more surrounding lines to make it unique)." if found else
                      ": copy it exactly from the file as shown."))
        problems.append(problem)
        if failed is not None:
            failed.setdefault(name, []).append(problem)
        if missed is not None:
            missed.append(edit)
    if not problems and not texts and skipped_edits:
        problems = list(skipped_edits)
    for name in sorted(applied):
        path = safe_path(worktree, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(texts[name], encoding="utf-8")
    return problems


class StructuredEditor(Executor):
    """For models Codex has no editing tool for (ELM's open models): the model answers in Codex's
    read-only session with its edits as structured search-and-replace blocks, and NightShift applies
    them to the plan's files itself."""

    def __init__(self, settings: ArchitectSettings, runner: Runner):
        from ..providers.codex import CodexArchitect
        self.settings = settings
        self.feedback: dict = {}
        self.architect = CodexArchitect(settings, runner)

    def implement(self, plan: Plan, worktree: Path) -> Result:
        import time
        for name in plan.files:
            safe_path(worktree, name)
        started = time.monotonic()
        argv = [self.settings.executable, "exec", "(structured edits)"]
        sessions, key = self.architect.sessions, f"{self.session}:edit"
        session = sessions.get(key) if self.session else None
        if self.session and session is None:
            session = sessions.start(key)
        unchanged = session_files(session, plan, worktree) if session and session.turns else set()
        prompt = with_files(takeover_prompt(plan, self.feedback, EDIT_FINISH), plan, worktree,
                            "Here are the files as they are now.", unchanged)
        try:
            answer = self.architect.complete(prompt, EDIT_SCHEMA, session=session)
        except NightShiftError as error:
            if session is not None:
                sessions.end(key)
            if error.blocks:
                raise
            return Result(argv, 1, "", str(error), False, time.monotonic() - started)
        finally:
            self.last_tokens = self.architect.last_tokens
        seconds = time.monotonic() - started
        edits = answer.get("edits") if isinstance(answer, dict) else None
        if not isinstance(edits, list) or not all(isinstance(edit, dict) for edit in edits):
            return Result(argv, 1, "", "The model returned no edits.", False, seconds)
        rounds = EditRounds(plan, worktree)
        rounds.apply(edits)
        retries = 0
        while rounds.problems and retries < EDIT_RETRIES:
            # Like a tool that says at once a patch didn't fit: the same session sees the files as
            # they are now and sends the missing edits, before the attempt is judged.
            retries += 1
            spent = self.last_tokens
            # A session remembers the instructions; without one they are sent again.
            asked = rounds.retry() if session is not None else (
                takeover_prompt(plan, self.feedback, EDIT_FINISH) + "\n\n" + rounds.retry())
            retry = with_files(asked, replace(plan, files=rounds.files), worktree,
                               "Here are those files as they are now.", references=False)
            try:
                answer = self.architect.complete(retry, EDIT_SCHEMA, session=session)
            except NightShiftError as error:
                if error.blocks:
                    raise
                break
            finally:
                from ..providers.codex import add_tokens
                self.last_tokens = add_tokens(spent, self.architect.last_tokens)
            edits = answer.get("edits") if isinstance(answer, dict) else None
            if not edits or not isinstance(edits, list) or not all(isinstance(edit, dict) for edit in edits):
                break
            rounds.apply(edits)
        seconds = time.monotonic() - started
        if session is not None:
            remember_files(session, plan, worktree)
        if rounds.problems:
            return Result(argv, 1, "", problem_report(rounds.problems), False, seconds)
        note = ("\n" + "\n".join(rounds.skipped)) if rounds.skipped else ""
        return Result(argv, 0, str(answer.get("summary", "")) + note, "", False, seconds)

    def end_task(self, task_id: str) -> None:
        self.architect.sessions.end_task(task_id)



class AntigravityEditor(Executor):
    """Antigravity in accept-edits mode in the worktree. Its global rules (checked at every run) deny
    commands, web, MCP and unsandboxed actions; files outside the worktree ask, which headless refuses."""

    def __init__(self, settings: ArchitectSettings, runner: Runner):
        self.settings = settings
        self.runner = runner
        self.feedback: dict = {}
        self.planner = AntigravityArchitect(settings, runner)

    def ready(self) -> bool:
        return settings_profile() == "editing" and self.planner.edit_version_ok()

    def implement(self, plan: Plan, worktree: Path) -> Result:
        for name in plan.files:
            safe_path(worktree, name)
        if not self.ready():
            raise NightShiftError("Antigravity's settings no longer allow a safe takeover.", "permission")
        # Hooks, MCP servers and plugins in the repository would run outside the deny rules.
        if found := [name for name in WORKSPACE_EXTENSIONS if (worktree / name).exists()]:
            return Result(["agy"], 1, "", f"The repository has Antigravity extensions ({', '.join(found)}), "
                          "so Antigravity can't take over here.", False, 0)
        message = {"event": "user", "message": {"content": takeover_prompt(plan, self.feedback)}}
        keyring_env = {key: os.environ[key] for key in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR")
                       if key in os.environ}
        result = self.runner.run([
            self.settings.executable, "--mode", "accept-edits", "--sandbox",
            "--input-format", "stream-json", "--output-format", "stream-json", *self.settings.args,
        ], worktree, self.settings.timeout_seconds, input_text=json.dumps(message) + "\n", env=keyring_env)
        if not result.ok:
            error = adapter_failure(result, "Antigravity")
            if error.blocks:
                raise error
            return result
        try:
            status = result_event(result.stdout, "event")["result"]["status"]
        except (KeyError, TypeError, ValueError):
            status = ""
        if status != "SUCCESS":
            return Result(result.argv, 1, result.stdout, result.stderr or f"Antigravity finished with {status or 'no result'}.",
                          False, result.duration_seconds)
        return result


def editor_for(name: str, settings: ArchitectSettings, runner: Runner) -> Executor | None:
    """The architect's own editor, or None if this architect can't safely take over."""
    from .mock import MockExecutor
    match name:
        case "claude":
            return ClaudeEditor(settings.for_provider("claude"), runner)
        case "codex":
            codex = settings.for_provider("codex")
            if needs_structured_edits(codex):
                return StructuredEditor(codex, runner)
            return CodexEditor(codex, runner)
        case "agy":
            editor = AntigravityEditor(settings.for_provider("agy"), runner)
            return editor if editor.ready() else None
        case "mock":
            return MockExecutor()
    return None

