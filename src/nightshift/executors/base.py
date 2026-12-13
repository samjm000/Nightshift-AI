from abc import ABC, abstractmethod
from pathlib import Path

from ..process import Result
from ..providers.base import Plan


class Executor(ABC):
    # Tokens an architect editor's last attempt used, in the shared token categories; local models: None.
    last_tokens: dict | None = None
    # The task an architect editor is working on, for editors that keep a session per task.
    session: str = ""

    @abstractmethod
    def implement(self, plan: Plan, worktree: Path) -> Result:
        """Apply the plan to the designated worktree and return the process outcome."""

    def too_large(self, plan: Plan, worktree: Path) -> str:
        """Why this plan can't fit in the model's context, or "" when it can (or nobody knows)."""
        return ""

    def plan_limit_bytes(self) -> int:
        """The most file text one plan can hand this executor, or 0 when there's no known limit."""
        return 0
