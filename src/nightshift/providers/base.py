from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

# The most files one plan may list.
MAX_PLAN_FILES = 24
# The most file operations (copy, move, delete) one plan may ask NightShift to carry out.
MAX_OPERATIONS = 300


@dataclass(frozen=True)
class Plan:
    summary: str
    instructions: str
    files: list[str]
    # Copies, moves and deletions NightShift carries out itself before the writer edits `files`:
    # [{"action": "copy" | "move" | "delete", "from": path, "to": path or ""}], file or folder paths.
    operations: list[dict] = field(default_factory=list)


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
    # Pictures attached to the task, video frames included: (label, local path). Adapters that can
    # show images send them; the prompt names them either way.
    images: list[tuple[str, str]] = field(default_factory=list)
    # How much the local model can hold, so plans fit it: limits and the larger files' sizes.
    local_model: dict = field(default_factory=dict)
    # True on a task's first plan when it has no steps yet: the architect may split it.
    can_split: bool = False
    # True when the current step has proven big: the architect may resize what's left of it into
    # smaller steps instead of carrying on with it as it is.
    can_resplit: bool = False
    # The task this call belongs to: architects that keep a session per task resume it.
    session: str = ""
    # Files the architect asked to read in full during this call, by path, as they are now.
    files_read: dict[str, str] = field(default_factory=dict)
    # The checks NightShift runs from the repository root after every attempt.
    checks: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Decision:
    status: Literal["implement", "completed", "failed", "blocked"]
    summary: str
    plan: Plan | None = None
    # Smaller steps the architect split the task into; its plan is then for the first.
    steps: list[str] = field(default_factory=list)
    # Guesses the architect made where the task was unclear, for the user to check in the morning.
    assumptions: list[str] = field(default_factory=list)
    # Files the architect wants to read in full before it answers; the rest of the answer then waits.
    read_files: list[str] = field(default_factory=list)


class Architect(ABC):
    # Tokens the last call used: uncached input, cached reads, cache writes, output, reasoning
    # (included in output), and total; None when the tool doesn't report them.
    last_tokens: dict | None = None

    @abstractmethod
    def decide(self, request: ArchitectRequest) -> Decision:
        """Plan, repair, or review a task using the supplied context."""

    def complete(self, prompt: str, schema: dict, images: list[tuple[str, str]] = ()) -> object:
        """Answer one prompt with a JSON object matching schema, in the same locked-down session
        decide uses. Architects that can't take free-form requests say so."""
        from ..errors import NightShiftError
        raise NightShiftError(f"{type(self).__name__} can't take planning requests.", "dependency")


@dataclass(frozen=True)
class ArchitectConnection:
    name: str
    adapter: Architect
    remaining_percent: Callable[[], float | None] | None = None
    # Returns why the architect's plan should be left alone now (its reserve is reached), or ''.
    reserve_reached: Callable[[], str] | None = None
