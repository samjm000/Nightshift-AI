from abc import ABC, abstractmethod
from pathlib import Path

from ..process import Result
from ..providers.base import Plan


class Executor(ABC):
    @abstractmethod
    def implement(self, plan: Plan, worktree: Path) -> Result:
        """Apply the plan to the designated worktree and return the process outcome."""

    def too_large(self, plan: Plan, worktree: Path) -> str:
        """Why this plan can't fit in the model's context, or "" when it can (or nobody knows)."""
        return ""
