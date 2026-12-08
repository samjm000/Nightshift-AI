"""Which command checks this project? Guessed from the files a project's tools leave at its top.

Test suites come first; where a project has none, a build or syntax check at least catches broken
code. Each guess is only a candidate: NightShift runs it on the untouched project and offers the
first that passes, so a wrong guess is never saved.
"""
import json
import re
from dataclasses import dataclass
from pathlib import Path

NPM_PLACEHOLDER = "no test specified"


@dataclass
class Candidate:
    command: list[str]
    label: str
    kind: str = "tests"  # tests, or build: catches broken code but not wrong behaviour


def read(path: Path, limit: int = 200_000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:limit] if path.is_file() else ""
    except OSError:
        return ""


def candidates(repo: Path, tracked: list[str], installed: Path | None = None) -> list[Candidate]:
    """Likely checks for the files in repo. installed is where the project's own environment
    lives (a .venv), when that's a different checkout of the same project."""
    installed = installed or repo
    names = set(tracked)
    top = {name.split("/", 1)[0] for name in tracked}
    found: list[Candidate] = []

    def has(*patterns: str) -> bool:
        return any(re.fullmatch(pattern, name) for pattern in patterns for name in tracked)

    # JavaScript and TypeScript
    if "package.json" in names:
        try:
            scripts = json.loads(read(repo / "package.json")).get("scripts") or {}
        except (ValueError, AttributeError):
            scripts = {}
        runner = ("pnpm" if "pnpm-lock.yaml" in names else "yarn" if "yarn.lock" in names
                  else "bun" if {"bun.lockb", "bun.lock"} & names else "npm")
        test = scripts.get("test") if isinstance(scripts, dict) else None
        if isinstance(test, str) and test.strip() and NPM_PLACEHOLDER not in test:
            found.append(Candidate([runner, "test"] if runner != "bun" else ["bun", "run", "test"],
                                   f"{runner} test"))
        if isinstance(scripts, dict) and isinstance(scripts.get("build"), str):
            found.append(Candidate([runner, "run", "build"], f"{runner} run build", "build"))
        elif "tsconfig.json" in names:
            found.append(Candidate(["npx", "--no-install", "tsc", "--noEmit"], "TypeScript type check", "build"))

    # Python: the project's own environment when it has one, so its packages are there.
    if any(name.endswith(".py") for name in tracked):
        python = next((str(installed / folder / "bin" / "python") for folder in (".venv", "venv", "env")
                       if (installed / folder / "bin" / "python").is_file()), "python3")
        pyproject = read(repo / "pyproject.toml")
        uses_pytest = ("pytest.ini" in names or "conftest.py" in names or "[tool.pytest" in pyproject
                       or "[tool:pytest]" in read(repo / "setup.cfg") or "pytest" in pyproject
                       or any("pytest" in read(repo / name) for name in names
                              if re.fullmatch(r"requirements[\w.-]*\.txt", name)))
        test_files = [name for name in tracked if re.search(r"(^|/)(test_[^/]*|[^/]*_test)\.py$", name)]
        if uses_pytest:
            found.append(Candidate([python, "-m", "pytest", "-q", "-p", "no:cacheprovider"], "pytest"))
        if test_files:
            folders = sorted({name.split("/", 1)[0] for name in test_files if "/" in name}
                             & {"tests", "test"}) or ["."]
            found.append(Candidate([python, "-m", "unittest", "discover", "-s", folders[0]], "unittest"))
        found.append(Candidate(["nightshift:python-syntax"], "Python syntax check", "build"))

    # Godot
    if "project.godot" in names:
        if has(r"(tests?)/test_[^/]*\.gd", r"addons/gut/gut_cmdln\.gd"):
            found.append(Candidate(["nightshift:godot-tests"], "Godot tests"))
        found.append(Candidate(["nightshift:godot-check"], "Godot script check", "build"))

    # Compiled languages with a standard test command
    if "Cargo.toml" in names:
        found.append(Candidate(["cargo", "test"], "cargo test"))
    if "go.mod" in names:
        found.append(Candidate(["go", "test", "./..."], "go test"))
    if "Package.swift" in names:
        found.append(Candidate(["swift", "test"] if "Tests" in top else ["swift", "build"],
                               "swift test" if "Tests" in top else "swift build",
                               "tests" if "Tests" in top else "build"))
    projects = [name for name in tracked if name.endswith((".csproj", ".fsproj"))]
    if projects:
        tested = any("Microsoft.NET.Test.Sdk" in read(repo / name) for name in projects)
        found.append(Candidate(["dotnet", "test"] if tested else ["dotnet", "build"],
                               "dotnet test" if tested else "dotnet build", "tests" if tested else "build"))
    # Scripts in the project go through a program on the PATH: a relative program name is looked up
    # from NightShift's own folder, not the project.
    if "gradlew" in names:
        found.append(Candidate(["sh", "gradlew", "test"], "Gradle tests"))
    elif {"build.gradle", "build.gradle.kts"} & names:
        found.append(Candidate(["gradle", "test"], "Gradle tests"))
    if "pom.xml" in names:
        found.append(Candidate(["mvn", "-q", "test"], "Maven tests"))
    if "Gemfile" in names and "spec" in top:
        found.append(Candidate(["bundle", "exec", "rspec"], "RSpec"))
    if "composer.json" in names and "phpunit" in read(repo / "composer.json"):
        found.append(Candidate(["php", "vendor/bin/phpunit"], "PHPUnit"))
    if "Makefile" in names and re.search(r"^test\s*:", read(repo / "Makefile"), re.MULTILINE):
        found.append(Candidate(["make", "test"], "make test"))

    # Tests before build checks, keeping each group's order.
    return [item for item in found if item.kind == "tests"] + [item for item in found if item.kind == "build"]
