from pathlib import Path

from .process import Result, Runner


def validate(runner: Runner, worktree: Path, commands: list[list[str]], timeout: int) -> list[Result]:
    results = []
    for command in commands:
        result = runner.run(command, worktree, timeout)
        results.append(result)
        if not result.ok:
            break
    return results
