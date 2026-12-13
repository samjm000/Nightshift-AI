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
    # Kept for later: never picked up by a night until moved back to the queue.
    BACKLOG = "backlog"
    # Given up on: kept on record, out of the queue.
    WRITTEN_OFF = "written_off"


ACTIVE = {State.PLANNING, State.IMPLEMENTING, State.VALIDATING}
TRANSITIONS = {
    State.PENDING: {State.PLANNING, State.BLOCKED, State.BACKLOG, State.WRITTEN_OFF},
    State.PLANNING: {State.IMPLEMENTING, State.VALIDATING},
    State.IMPLEMENTING: {State.VALIDATING},
    State.VALIDATING: {State.PLANNING, State.COMPLETED},
    State.BLOCKED: {State.PENDING, State.BACKLOG, State.WRITTEN_OFF},
    # A failed task can be tried again once you've changed something, like a blocked one.
    State.FAILED: {State.PENDING, State.BACKLOG, State.WRITTEN_OFF},
    State.INTERRUPTED: {State.PENDING, State.COMPLETED, State.BACKLOG, State.WRITTEN_OFF},
    State.BACKLOG: {State.PENDING, State.WRITTEN_OFF},
    State.WRITTEN_OFF: {State.PENDING, State.BACKLOG},
}
# Work that stopped before finishing: it can go to the next night, the backlog, or be written off.
UNFINISHED = {State.BLOCKED, State.FAILED, State.INTERRUPTED}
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

    @property
    def counted_attempts(self) -> list[dict]:
        """The attempts the limits count: this run's attempts on the current step since its last
        increment. An increment is an attempt that passed the checks and that the architect kept
        as progress while planning what's left ("incomplete"); like a finished step, it starts a
        fresh round of attempts instead of using one up."""
        attempts = self.run_attempts
        last = max((index for index, item in enumerate(attempts) if item.get("outcome") == "incomplete"),
                   default=-1)
        return attempts[last + 1:]

    @property
    def increments(self) -> int:
        """Passing, unfinished attempts kept as progress on the current step in this run."""
        return sum(item.get("outcome") == "incomplete" for item in self.run_attempts)

    @property
    def finished_at(self) -> str:
        """When the task last completed, or '' if it hasn't."""
        if self.status != State.COMPLETED:
            return ""
        return next((event["time"] for event in reversed(self.report.get("timeline", []))
                     if event.get("state") == State.COMPLETED), self.updated_at)

    def earlier(self, cutoff: str) -> bool:
        """Finished before the list's cutoff: History keeps it, and the task list leaves it out.
        Unfinished work always stays on the list until someone decides what to do with it."""
        return bool(cutoff) and self.status == State.COMPLETED and self.finished_at < cutoff
