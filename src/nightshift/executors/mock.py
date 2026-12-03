from pathlib import Path

from ..git_manager import safe_path
from ..process import Result
from ..providers.base import Plan
from .base import Executor


class MockExecutor(Executor):
    def implement(self, plan: Plan, worktree: Path) -> Result:
        path = safe_path(worktree, plan.files[0])
        path.write_text(plan.instructions.strip() + "\n", encoding="utf-8")
        return Result(["mock"], 0, f"Wrote {plan.files[0]}", "", False, 0)
