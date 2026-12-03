from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal


@dataclass(frozen=True)
class Plan:
    summary: str
    instructions: str
    files: list[str]


@dataclass(frozen=True)
class ArchitectRequest:
    task: str
    attempt: int
    files: list[str]
    excerpts: dict[str, str]
    previous_plan: Plan | None = None
    feedback: dict = field(default_factory=dict)
    handovers: list[dict] = field(default_factory=list)
    ledger: str = ""
    step: int | None = None
    brief: str = ""


@dataclass(frozen=True)
class Decision:
    status: Literal["implement", "completed", "failed", "blocked"]
    summary: str
    plan: Plan | None = None


class Architect(ABC):
    @abstractmethod
    def decide(self, request: ArchitectRequest) -> Decision:
        """Plan, repair, or review a task using the supplied context."""


@dataclass(frozen=True)
class ArchitectConnection:
    name: str
    adapter: Architect
    remaining_percent: Callable[[], float | None] | None = None
