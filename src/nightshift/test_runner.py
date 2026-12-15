import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic

from .errors import NightShiftError
from .process import Result, Runner

# Validation commands that start with this run a check built into NightShift, the same on every computer.
BUILTIN = "nightshift:"
# Test runs that write caches next to the code would look like changes outside the plan.
QUIET = {"PYTHONDONTWRITEBYTECODE": "1"}
# Frames a Godot test script gets before it is stopped, if it never quits itself (several seconds).
GODOT_FRAMES = 1000
SKIPPED_FOLDERS = {".git", ".venv", "venv", "env", "node_modules", ".godot", "build", "dist", "addons"}


# Lines that say what went wrong, wherever they are in a long output: pytest's "E   ..." lines,
# and a Python error's last line ("ModuleNotFoundError: ...") from any other tool.
ERROR_LINE = re.compile(r"^(E {2,}\S.*|(?:[A-Za-z_][\w.]*)?(?:Error|Exception|Failed|Warning): .+)$", re.MULTILINE)


def error_lines(output: str, limit: int = 20, chars: int = 2_000) -> list[str]:
    """The distinct lines in a check's output that say what went wrong, in the order they first
    appear. The output's tail is often only a list of failing files; these are the reasons."""
    found, size = [], 0
    for line in dict.fromkeys(match.strip() for match in ERROR_LINE.findall(output)):
        if len(found) == limit or size + len(line) > chars:
            break
        found.append(line[:400])
        size += len(line)
    return found


def validate(runner: Runner, worktree: Path, commands: list[list[str]], timeout: int) -> list[Result]:
    results = []
    for command in commands:
        if command and command[0].startswith(BUILTIN):
            result = builtin(command[0].removeprefix(BUILTIN), runner, worktree, timeout)
        else:
            result = runner.run(command, worktree, timeout, env=QUIET)
        results.append(result)
        if not result.ok:
            break
    return results


def builtin(name: str, runner: Runner, worktree: Path, timeout: int) -> Result:
    checks = {"python-syntax": python_syntax, "godot-tests": godot_tests, "godot-check": godot_check}
    if name not in checks:
        raise NightShiftError(f"Unknown built-in check {BUILTIN}{name}.", "configuration")
    started = monotonic()
    try:
        ok, output = checks[name](runner, worktree, started + timeout)
    except NightShiftError as exc:
        if exc.kind != "timeout":
            raise
        # Out of time is a failed check the architect can plan around, not the end of the task.
        return Result([BUILTIN + name], 1, str(exc), "", True, monotonic() - started)
    timed_out = monotonic() - started > timeout
    return Result([BUILTIN + name], 0 if ok and not timed_out else 1, output, "", timed_out, monotonic() - started)


def source_files(worktree: Path, suffix: str) -> list[Path]:
    return sorted(path for path in worktree.rglob(f"*{suffix}")
                  if not SKIPPED_FOLDERS & set(path.relative_to(worktree).parts[:-1]) and path.is_file())


def python_syntax(runner: Runner, worktree: Path, deadline: float) -> tuple[bool, str]:
    """Compiles every Python file in memory, so nothing is written next to the code."""
    errors = []
    files = source_files(worktree, ".py")
    for path in files:
        try:
            compile(path.read_bytes(), str(path.relative_to(worktree)), "exec")
        except (SyntaxError, ValueError) as exc:
            errors.append(f"{path.relative_to(worktree)}: {exc}")
    if errors:
        return False, "\n".join(errors)
    return True, f"All {len(files)} Python files compile."


def godot() -> str:
    for name in ("godot", "godot4", "/Applications/Godot.app/Contents/MacOS/Godot"):
        if found := shutil.which(name):
            return found
    raise NightShiftError("Godot isn't installed or on the PATH (macOS: brew install --cask godot).", "dependency")


def godot_run(runner: Runner, worktree: Path, deadline: float, *args: str) -> Result:
    left = deadline - monotonic()
    if left <= 0:
        raise NightShiftError("The Godot check ran out of time.", "timeout")
    return runner.run([godot(), "--headless", "--path", ".", *args], worktree, left)


def godot_import(runner: Runner, worktree: Path, deadline: float) -> None:
    # A fresh checkout has no imported assets or class list yet; scripts can't load without them.
    godot_run(runner, worktree, deadline, "--editor", "--import")


def script_errors(result: Result) -> list[str]:
    """Scripts that can't load. Runtime errors are left to each test: projects decide what fails."""
    text = f"{result.stdout}\n{result.stderr}"
    return [line.strip() for line in text.splitlines() if re.search(r"Parse Error|Compile Error", line)]


def changed_scripts(runner: Runner, worktree: Path) -> list[str]:
    """GDScript files changed since the last commit, new ones included, in a Git worktree."""
    try:
        changed = runner.run(["git", "diff", "--name-only", "HEAD"], worktree, 30).stdout.splitlines()
        added = runner.run(["git", "ls-files", "--others", "--exclude-standard"], worktree, 30).stdout.splitlines()
    except NightShiftError:
        return []
    return sorted({name for name in changed + added if name.endswith(".gd") and (worktree / name).is_file()})


def parse_report(result: Result) -> list[str]:
    """Each parse error with the line Godot gives for it (the "at:" line after it)."""
    lines = f"{result.stdout}\n{result.stderr}".splitlines()
    found = []
    for index, line in enumerate(lines):
        if re.search(r"Parse Error|Compile Error", line):
            where = lines[index + 1].strip() if index + 1 < len(lines) and "at:" in lines[index + 1] else ""
            found.append(line.strip() + (f"  ({where})" if where else ""))
    return found


def broken_scripts(runner: Runner, worktree: Path, deadline: float) -> str:
    """Parse-check the scripts this change touched. A script that doesn't parse makes every test
    that loads it fail, often under another file's name (main.gd for a broken script it extends),
    so the real error is shown first and the full suite is skipped."""
    report = []
    for name in changed_scripts(runner, worktree)[:40]:
        if errors := parse_report(godot_run(runner, worktree, deadline, "--check-only", "--script", f"res://{name}")):
            report += [name, *(f"  {error}" for error in errors[:5])]
    if not report:
        return ""
    return ("These scripts changed in this attempt don't parse, so the tests weren't run. Fix them in "
            "these files; every test that loads them would fail too, often naming another file:\n"
            + "\n".join(report))


def godot_tests(runner: Runner, worktree: Path, deadline: float) -> tuple[bool, str]:
    """GUT when the project uses it; otherwise each tests/test_*.gd that runs as a SceneTree script
    and quits with a non-zero code on failure. Changed scripts are parse-checked first."""
    godot_import(runner, worktree, deadline)
    if broken := broken_scripts(runner, worktree, deadline):
        return False, broken
    if (worktree / "addons" / "gut" / "gut_cmdln.gd").is_file():
        args = ["-s", "res://addons/gut/gut_cmdln.gd", "-gexit"]
        if not (worktree / ".gutconfig.json").is_file():
            args += ["-gdir=res://test,res://tests", "-ginclude_subdirs"]
        result = godot_run(runner, worktree, deadline, *args)
        return result.ok, f"{result.stdout}\n{result.stderr}".strip()[-20_000:]
    tests = [path for folder in ("tests", "test") for path in sorted((worktree / folder).glob("test_*.gd"))
             if re.search(r"^extends\s+SceneTree", path.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)]
    if not tests:
        return False, "No tests/test_*.gd scripts that extend SceneTree."
    names = [path.relative_to(worktree).as_posix() for path in tests]
    # Tests that never call quit() end at the frame limit, so a few run side by side.
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda name: godot_run(runner, worktree, deadline, "--quit-after", str(GODOT_FRAMES),
                                                       "--script", f"res://{name}"), names))
    lines, failed = [], []
    for name, result in zip(names, results):
        if result.ok and not script_errors(result):
            lines.append(f"passed  {name}")
        else:
            failed.append(name)
            output = f"{result.stdout}\n{result.stderr}".strip().splitlines()
            lines += [f"FAILED  {name}", *output[-20:]]
    lines.append(f"Failed: {', '.join(failed)}" if failed else f"All {len(tests)} Godot tests passed.")
    return not failed, "\n".join(lines)


def godot_check(runner: Runner, worktree: Path, deadline: float) -> tuple[bool, str]:
    """Every script parses. Godot exits 0 even on a parse error, so its output decides."""
    godot_import(runner, worktree, deadline)
    scripts = source_files(worktree, ".gd")
    errors = []
    for path in scripts:
        name = path.relative_to(worktree).as_posix()
        if found := script_errors(godot_run(runner, worktree, deadline, "--check-only", "--script", f"res://{name}")):
            errors += [name, *found[:5]]
    if errors:
        return False, "\n".join(errors)
    return True, f"All {len(scripts)} scripts parse."
