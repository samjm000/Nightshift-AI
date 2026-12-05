from dataclasses import dataclass
from enum import StrEnum


class State(StrEnum):
    PENDING = "pending"
    PLANNING = "planning"
    IMPLEMENTING = "implementing"
    VALIDATING = "validating"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    INTERRUPTED = "interrupted"


ACTIVE = {State.PLANNING, State.IMPLEMENTING, State.VALIDATING}
TRANSITIONS = {
    State.PENDING: {State.PLANNING, State.BLOCKED},
    State.PLANNING: {State.IMPLEMENTING, State.VALIDATING},
    State.IMPLEMENTING: {State.VALIDATING},
    State.VALIDATING: {State.PLANNING, State.COMPLETED},
    State.BLOCKED: {State.PENDING},
    # A failed task can be tried again once you've changed something, like a blocked one.
    State.FAILED: {State.PENDING},
    State.INTERRUPTED: {State.PENDING, State.COMPLETED},
}
for state in ACTIVE:
    TRANSITIONS[state].update({State.FAILED, State.BLOCKED, State.INTERRUPTED})


@dataclass
class Task:
    id: str
    description: str
    repository: str
    protected_branch: str
    status: State
    attempts: int
    architect: str | None
    executor: str | None
    worktree: str | None
    base_commit: str | None
    commit_sha: str | None
    checkpoint: dict | None
    report: dict
    created_at: str
    updated_at: str
    base_ref: str | None = None

    @property
    def branch(self) -> str:
        """The overnight branch this task commits to; empty until a run picks it up."""
        if branch := self.report.get("branch"):
            return branch
        if self.worktree is None:
            return ""
        # Tasks started before overnight branches each had their own branch.
        label = self.report.get("branch_label")
        return f"nightshift/{label}-{self.id}" if label else f"nightshift/{self.id}"

    @property
    def next_step(self) -> int | None:
        return next((index for index, step in enumerate(self.report.get("steps", []), 1)
                     if not step.get("completed_at")), None)

    @property
    def step_attempts(self) -> list[dict]:
        step = self.next_step
        return [attempt for attempt in self.report.get("attempts", [])
                if attempt.get("step") == step]

    @property
    def run(self) -> int:
        """How many times the user has retried the task: each retry starts a fresh run."""
        return len(self.report.get("previous_runs", []))

    @property
    def run_attempts(self) -> list[dict]:
        """This run's attempts on the current step; these are what its attempt limits count."""
        return [attempt for attempt in self.step_attempts if attempt.get("run", 0) == self.run]
