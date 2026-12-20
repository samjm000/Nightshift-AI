import re
from dataclasses import asdict, replace
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from time import monotonic

from .briefs import night_branch
from .config import Config
from .database import Database, timestamp
from . import attachments, indentation, usage
from .file_operations import apply_operations, describe as describe_operations
from .errors import NightShiftError
from .executors.aider import AiderExecutor
from .executors.local import local_executor
from .executors.architect import editor_for
from .executors.base import Executor
from .executors.mock import MockExecutor
from .git_manager import Git, safe_path, shareable
from .process import Result, Runner, redact
from .providers.base import MAX_PLAN_FILES, Architect, ArchitectConnection, ArchitectRequest, Decision, Plan
from .providers.contract import MAX_READ_ROUNDS
from .providers.mock import MockArchitect
from .providers.registry import architect_for
from .reporting import executor_tokens, render_ledger, write_ledger
from .tasks import ACTIVE, State, Task
from .test_runner import error_lines, validate


# Stops that would hit every task, not just this one.
STOPS_NIGHT = {"authentication", "rate_limit", "dependency", "inference", "configuration", "transient", "runtime",
               "interrupted"}
FAILURES_IN_A_ROW = 3
# The most original file text shown to a takeover editor.
ORIGINALS_LIMIT = 300_000
# The most steps an architect may split one task into.
MAX_SPLIT = 8
# Passing-but-unfinished increments kept on one step before it is given up, in every arm alike.
MAX_INCREMENTS = 15
# The most steps a task may have once architects resize steps that proved too big.
MAX_STEPS = 24
# Resizing a step that has no passed work yet may go this many levels below the first plan's steps.
MAX_RESPLIT_DEPTH = 2
# Text an architect may read in full: one file, and all the files of one round.
READ_FILE_LIMIT = 80_000
READ_BUDGET = 240_000
# Passes a local writer gets, within the same attempt, at fixing what made the checks fail, shown
# their errors, before the architect is asked to plan again: each new plan and review costs the
# architect far more than another pass costs the local model.
LOCAL_REPAIRS = 1
# A local writer whose first go at a plan fails gets one more go at the same plan before the
# architect plans again.
SAME_PLAN_RETRY = True
RETRY_NOTE = ("Your last go at these instructions didn't pass; its edits are still in the files, which "
              "you see as they are now. Finish the instructions and fix what went wrong:\n")


def retry_notes(feedback: dict) -> str:
    """What went wrong with a failed attempt, for its writer's second go at the same plan."""
    parts = []
    executor = feedback.get("executor") or {}
    if executor.get("returncode"):
        parts.append((executor.get("stderr") or executor.get("stdout") or "").strip()[-1500:])
    for test in feedback.get("tests", []):
        if test.get("returncode"):
            errors = test.get("errors") or [(test.get("stdout", "") + "\n" + test.get("stderr", "")).strip()[-1500:]]
            parts.append("\n".join(errors)[-2500:])
    return "\n".join(part for part in parts if part)


REPAIR_NOTE = ("Your change above was applied, but the checks then failed. Fix the files so the checks "
               "pass, keeping to the instructions above. The errors:\n")
NOT_SENT = "(not sent:"


def session_key(task: Task) -> str:
    """One architect session per task, across its checklist steps: a new step is a short message in
    a session that already knows the task, not a full briefing (written to the cache afresh) each
    time. A session that has run long starts over with the full briefing (see MAX_TURNS)."""
    return task.id


class Supervisor:
    def __init__(self, db: Database, config: Config, home: Path, *,
                 architect: Architect | None = None, executor: Executor | None = None,
                 architects: list[ArchitectConnection] | None = None, branch_name: str = "",
                 editors: dict[str, Executor] | None = None):
        self.db = db
        # Every task this run starts commits, in order, to one overnight branch.
        self.named_branch = bool(branch_name.strip())
        self.night_branch = night_branch(branch_name)
        self.config = config
        self.home = home
        self.runner = Runner(monotonic() + config.execution.max_runtime_minutes * 60)
        self.git = Git(self.runner)
        if architects is not None:
            connections = architects
        elif architect is not None:
            connections = [ArchitectConnection(config.architect.provider, architect)]
        else:
            connections = []
            for name in config.architect.preferred():
                adapter = architect_for(name, config.architect, self.runner, home)
                if hasattr(adapter, "on_usage"):
                    # Claude reports its plan limits on every call: keep the latest reading.
                    adapter.on_usage = lambda snapshot, name=name: usage.record(home, name, snapshot, "call")
                connections.append(ArchitectConnection(
                    name, adapter, reserve_reached=usage.guard(
                        home, config, name, self.runner, config.architect.for_provider(name).executable)))
        self.architects = {connection.name: connection for connection in connections}
        if not connections or len(self.architects) != len(connections) or any(not name for name in self.architects):
            raise ValueError("Provide at least one architect with a unique name.")
        self.executor = executor or (MockExecutor() if config.executor.provider == "mock"
                                     else local_executor(config.executor, self.runner))
        # Takeover editors by architect name; tests may supply their own.
        self.editors: dict[str, Executor | None] = dict(editors or {})

    def skip_architects(self, names: set[str]) -> None:
        """Leave signed-out architects out of tonight's queue, as long as one remains."""
        kept = {name: connection for name, connection in self.architects.items() if name not in names}
        if kept:
            self.architects = kept

    def allow(self, task: Task) -> None:
        project = self.config.project
        if not project.repository or (task.repository, task.protected_branch) != (
            project.repository, project.protected_branch,
        ):
            raise NightShiftError("Task repository and protected branch must match the registered project.", "permission")
        repo = Path(task.repository)
        if not repo.is_absolute() or repo.resolve() != repo or self.home.is_relative_to(repo):
            raise NightShiftError("Repository path changed or contains the NightShift data directory.", "permission")

    def pinned_base(self, repo: Path, task: Task) -> str | None:
        """A controlled benchmark starts every run from the same recorded commit."""
        if not (pinned := task.report.get("pinned_base")):
            return None
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", pinned):
            raise NightShiftError("Invalid benchmark starting commit.", "configuration")
        return self.git.run(repo, "rev-parse", "--verify", f"{pinned}^{{commit}}").strip()

    def worktree_path(self, task: Task) -> Path:
        path = self.home / "worktrees" / task.id
        if path.parent.is_symlink() or path.is_symlink() or (task.worktree and Path(task.worktree) != path):
            raise NightShiftError("Unexpected worktree path.", "permission")
        return path

    def update(self, task: Task, state: State | None = None, **changes) -> Task:
        task = self.db.update(task, state, **changes)
        write_ledger(self.home, task)
        return task

    def recover(self) -> None:
        for task in self.db.recover():
            write_ledger(self.home, task)
        for task in self.db.list(State.INTERRUPTED):
            if task.checkpoint is None:
                continue
            try:
                self.allow(task)
                self.finish(task, self.worktree_path(task))
            except (NightShiftError, OSError) as exc:
                self.record_error(task, exc, State.INTERRUPTED)

    def run(self, limit: int) -> list[Task]:
        self.recover()
        self.refresh_source()
        completed = []
        pending = self.db.list(State.PENDING)
        # A requeued task resumes the night it belongs to unless this run names a branch, or that
        # night's work has already been merged: then it joins tonight's branch, which has it.
        if (pending and not self.named_branch and (branch := pending[0].report.get("branch"))
                and not self.merged(pending[0])):
            self.night_branch = branch
        ran = set()
        while len(completed) < limit:
            # Read the queue afresh each time, so tasks moved or removed during the night count.
            task = next((item for item in self.db.list(State.PENDING) if item.id not in ran), None)
            if task is None:
                break
            try:
                self.runner.remaining(60)
            except NightShiftError:
                break
            ran.add(task.id)
            if self.merged(task):
                task = self.rehome(task)
            try:
                completed.append(self.run_task(task))
            finally:
                self.end_sessions(task.id)
            if self.stops_night(completed):
                break
        return completed

    def end_sessions(self, task_id: str) -> None:
        """Close the sessions architects and editors kept for a task that has left the run."""
        adapters = [connection.adapter for connection in self.architects.values()]
        for holder in [*adapters, *(editor for editor in self.editors.values() if editor is not None)]:
            if end := getattr(holder, "end_task", None):
                try:
                    end(task_id)
                except OSError:
                    pass

    @staticmethod
    def stops_night(run: list[Task]) -> bool:
        """A task that fails on its own commits nothing, so the next one starts from the last good
        commit and the night carries on. A problem every task would hit (signed out, the model
        server down, a missing tool) ends it, and so do three failures in a row: something
        is wrong that more tasks won't fix."""
        last = run[-1]
        if last.status == State.COMPLETED:
            return False
        if last.status == State.INTERRUPTED or last.checkpoint:
            return True
        if last.report.get("error", {}).get("kind") in STOPS_NIGHT:
            return True
        return len(run) >= FAILURES_IN_A_ROW and all(
            task.status != State.COMPLETED for task in run[-FAILURES_IN_A_ROW:])

    def preflight_overnight(self) -> None:
        project = self.config.project
        if not project.repository:
            raise NightShiftError("Connect a project before starting an overnight run.", "configuration")
        real_architect = any(name != "mock" for name in self.config.architect.preferred())
        if (real_architect or self.config.executor.provider != "mock") and not self.config.validation.commands:
            raise NightShiftError("Set a validation command before starting an overnight run with real tools.",
                                  "configuration")
        if real_architect and self.config.executor.provider == "mock":
            raise NightShiftError("Select LM Studio rather than the mock executor for an overnight run with real architects.",
                                  "configuration")
        if real_architect and not any(
            name != "mock" and which(self.config.architect.for_provider(name).executable)
            for name in self.config.architect.preferred()
        ):
            raise NightShiftError("Install at least one architect from the preferred queue before starting.",
                                  "dependency")
        repo = self.git.repository(Path(project.repository), project.protected_branch)
        if self.config.execution.auto_commit:
            try:
                self.git.run(repo, "var", "GIT_AUTHOR_IDENT")
                self.git.run(repo, "var", "GIT_COMMITTER_IDENT")
            except NightShiftError as exc:
                raise NightShiftError(f"Configure a Git name and email for the project before the run. {exc}",
                                      "configuration") from exc
        if isinstance(self.executor, AiderExecutor):
            with TemporaryDirectory(prefix="nightshift-preflight-") as directory:
                self.executor.check(Path(directory))
            self.executor.check_model()

    def run_task(self, task: Task) -> Task:
        try:
            self.allow(task)
            if not self.config.validation.commands and (
                any(name != "mock" for name in self.config.architect.preferred())
                or self.config.executor.provider != "mock"
            ):
                raise NightShiftError("Configure at least one validation command for real adapters.", "configuration")
            selected = task.architect if task.architect in self.architects else next(iter(self.architects))
            task = self.update(task, State.PLANNING, architect=selected,
                                  executor=self.config.executor.provider)
            return self.execute(task)
        except KeyboardInterrupt:
            current = self.db.get(task.id)
            if current.status in ACTIVE:
                self.record_error(current, NightShiftError("Run interrupted.", "interrupted"), State.INTERRUPTED)
            raise
        except (NightShiftError, OSError) as exc:
            current = self.db.get(task.id)
            kind = getattr(exc, "kind", "permission")
            if current.status in {State.PENDING, *ACTIVE}:
                state = State.FAILED
                if current.status == State.PENDING or kind == "permission" or getattr(exc, "blocks", False):
                    state = State.BLOCKED
                if current.checkpoint or kind == "runtime":
                    state = State.INTERRUPTED
                return self.record_error(current, exc, state)
            raise

    def record_error(self, task: Task, exc: Exception, state: State) -> Task:
        report = task.report
        report["error"] = {"kind": getattr(exc, "kind", "permission"), "message": str(exc)}
        if result := getattr(exc, "result", None):
            report["attempts"][-1]["executor"] = asdict(result)
        if (attempts := report.get("attempts")) and "finished_at" not in attempts[-1]:
            attempts[-1]["finished_at"] = timestamp()
        return self.update(task, state if state != task.status else None, report=redact(report))

    def refresh_source(self) -> None:
        """Start from GitHub's latest: a pull request merged since the last night is then part of
        tonight's starting point, and tasks from its branch move to tonight's. Offline, the night
        starts from what it last saw."""
        project = self.config.project
        if not project.repository or not (project.source_ref or "").startswith("refs/remotes/origin/"):
            return
        try:
            Git(self.runner, self.home).fetch_origin(Path(project.repository))
        except NightShiftError as exc:
            self.fetch_problem = str(exc)

    def merged(self, task: Task) -> bool:
        """The task belongs to an earlier night's branch whose work is all in the source branch now
        (its pull request was merged, or the branch was deleted afterwards). A branch that still has
        unmerged commits keeps its tasks, since they build on those commits."""
        branch = task.report.get("branch")
        if not branch or branch == self.night_branch or task.checkpoint or task.status != State.PENDING:
            return False
        repo = Path(task.repository)
        try:
            source = (self.git.resolve_base(repo, task.base_ref) if task.base_ref
                      else self.git.base(repo, task.protected_branch))
            tip = self.git.tip(repo, branch)
            return tip is None or self.git.is_ancestor(repo, tip, source)
        except NightShiftError:
            return False

    def rehome(self, task: Task) -> Task:
        """Move a task off a merged branch onto tonight's: its finished steps are in tonight's
        starting point already, so it carries on from its next step in a fresh worktree."""
        old = task.report["branch"]
        if task.worktree:
            try:
                self.git.run(Path(task.repository), "worktree", "remove", "--force", task.worktree)
            except NightShiftError:
                pass
        report = task.report
        report["branch"] = self.night_branch
        report["rebase_steps"] = True
        report["moved_branch"] = [*report.get("moved_branch", []),
                                  {"from": old, "to": self.night_branch, "time": timestamp()}]
        note = (f"Its earlier branch {old} has been merged, so it now continues on tonight's branch "
                f"{self.night_branch}, which already has its finished steps.")
        report["requeued"] = f"{report.get('requeued', '')} {note}".strip()
        return self.update(task, worktree=None, base_commit=None, report=redact(report))

    def execute(self, task: Task) -> Task:
        root = self.worktree_path(task)
        root.parent.mkdir(parents=True, exist_ok=True)
        if task.worktree is None:
            repo = Path(task.repository)
            branch = task.report.get("branch") or self.night_branch
            self.git.run(repo, "check-ref-format", f"refs/heads/{branch}")
            # Build on the night's earlier work; the first task starts from the selected source.
            base = self.git.tip(repo, branch) or self.pinned_base(repo, task) or (
                self.git.resolve_base(repo, task.base_ref) if task.base_ref
                else self.git.base(repo, task.protected_branch))
            report = task.report
            report["branch"] = branch
            if report.pop("rebase_steps", False):
                # Moved from a merged branch: its finished steps now stand on tonight's base.
                completed = [step for step in report.get("steps", []) if step.get("completed_at")]
                if completed:
                    completed[-1]["tree"] = self.git.run(repo, "rev-parse", f"{base}^{{tree}}").strip()
            task = self.update(task, worktree=str(root), base_commit=base, report=report)
        if not root.exists():
            self.git.create(task, root)
        self.git.link_dependencies(Path(task.repository), root)
        task = self.catch_up(task, root)
        self.git.guard(task, root)
        while task.status == State.PLANNING:
            task = self.execute_step(task, root)
        return task

    def catch_up(self, task: Task, root: Path) -> Task:
        """A retried task whose night branch has moved on, because later tasks committed while it
        waited, continues from the branch's latest commit; otherwise it could never commit."""
        repo = Path(task.repository)
        tip = self.git.tip(repo, task.branch)
        base = task.base_commit
        if (task.checkpoint or not tip or not base or tip == base or self.git.head(root) != base
                or not self.git.is_ancestor(repo, base, tip)):
            return task
        kept = self.git.move_onto(root, tip)
        report = task.report
        # Trees recorded against the old base no longer describe the worktree.
        for attempt in report.get("attempts", []):
            attempt.pop("validated_tree", None)
            attempt.pop("kept_tree", None)
        completed = [step for step in report.get("steps", []) if step.get("completed_at")]
        if completed:
            completed[-1]["tree"] = self.git.run(root, "rev-parse", f"{tip}^{{tree}}").strip()
        note = ("Other tasks committed to the night branch while this one waited, so it now continues "
                "from the branch's latest commit"
                + (", with its unfinished changes carried across." if kept else
                   "; its unfinished changes didn't apply there and were dropped, so plan from the files as they are."))
        report["requeued"] = f"{report.get('requeued', '')} {note}".strip()
        return self.update(task, base_commit=tip, report=redact(report))

    def execute_step(self, task: Task, root: Path) -> Task:
        previous = task.step_attempts
        completed = [step for step in task.report.get("steps", []) if step.get("completed_at")]
        accepted_tree = completed[-1]["tree"] if completed else task.base_commit
        accepted_paths = {name for step in completed for name in step["files"]}
        if not previous and completed and self.git.stage(root, accepted_paths, editable=set()) != accepted_tree:
            raise NightShiftError("Completed checklist work changed before the next step.", "permission")
        if previous and previous[-1].get("validated_tree"):
            task = self.update(task, State.VALIDATING)
            return self.review(task, root, accepted_tree, accepted_paths)
        previous_plan = Plan(**previous[-1]["plan"]) if previous else None
        feedback = self.feedback(previous[-1]) if previous else {}
        if note := task.report.get("requeued"):
            feedback["requeued"] = note
        local_limit = self.config.execution.max_attempts
        if task.report.get("local_attempts") == 0 and self.config.execution.architect_takeover:
            # The night plan judged this task beyond the local model: the architect writes it
            # (when takeovers are off, the local model still gets its attempts).
            local_limit = 0
        takeovers = self.config.execution.architect_takeover
        limit = local_limit + takeovers
        # Local attempts in a row that changed nothing or ran out of time: another would likely do the same.
        idle = 0
        untouched = self.git.run(root, "rev-parse", f"{accepted_tree}^{{tree}}").strip()
        # Work the architect found unfinished stays in place, so the next attempt builds on it.
        kept = [item["kept_tree"] for item in previous if item.get("kept_tree")]
        kept_files = {name for item in previous if item.get("kept_tree")
                      for name in item.get("scope") or item["plan"]["files"]}
        if kept:
            untouched = kept[-1]
        # Files earlier attempts' file operations copied, moved or deleted stay in scope: the operations
        # are done once, and a later plan needn't repeat them.
        operated = {name for item in previous for name in item.get("operation_paths", [])}
        # Earlier runs' attempts stay in the handover, but a retry gets the full number again.
        for attempt_number in range(len(task.counted_attempts) + 1, limit + 1):
            # The local model gets the first attempts; after that the architect writes the change itself.
            takeover = attempt_number > local_limit
            # With rotation on, each written attempt that fails passes to the next architect that can
            # edit; otherwise the same one keeps the step and builds on what it learned.
            written = (sum(item.get("by", "").startswith("architect:") and not item.get("no_writer")
                       for item in task.counted_attempts)
                       if self.config.execution.rotate_writers else 0)
            writer = self.takeover_by(task.architect, written) if takeover else None
            if takeover and writer is None and local_limit == 0:
                raise NightShiftError("Architects only needs an architect that can edit files in the list: "
                                      "Claude Code, Codex, or a recent Antigravity.", "configuration")
            if takeover and writer is None:
                raise NightShiftError(
                    f"The local model used all {local_limit} attempts, and none of tonight's architects can "
                    f"take over (only Claude Code and Codex can edit files). Add one of them to the architect list.",
                    "attempt_limit")
            number = task.attempts + 1
            # A task's first plan may split it into steps, each planned to fit the local model.
            # Benchmark and experiment tasks may be split too: the architect's plan is part of what
            # they measure. Steps a task arrives with are kept as given.
            can_split = ((not takeover or local_limit == 0) and not previous and attempt_number == 1
                         and not task.report.get("steps"))
            # Two failed attempts in a row on this step: the architect may resize it rather than retry.
            failed_in_row = len(task.counted_attempts)
            can_resplit = failed_in_row >= 2 and self.can_resplit(task, progress=bool(kept))
            if can_resplit:
                feedback = {**feedback, "step_progress": self.step_progress(task)}
            request = self.request(task, root, number, previous_plan, {**feedback, "takeover": takeover}
                                   if takeover else feedback, can_split=can_split, can_resplit=can_resplit)
            ready, ready_kind = (None, "") if takeover else self.ready_decision(task, previous_plan, feedback)
            if ready is not None:
                # Already planned: by a review that found the passing change unfinished, or the last
                # plan again for a local writer whose first go at it failed. No architect call.
                decision = ready
            else:
                task, decision = self.ask_architect(task, request)
            if decision.status == "blocked" or (decision.status == "failed" and not previous):
                # Nobody can answer overnight: once more, asking for a best guess unless a guess can't help.
                # Giving up before anything was tried gets the same second chance.
                task = self.record_assumptions(task, decision)
                task, decision = self.ask_architect(task, replace(request, feedback={
                    **request.feedback, "outcome": "blocked_once", "detail": decision.summary,
                }))
            task = self.record_assumptions(task, decision)
            if can_resplit and self.resize_steps(decision) and self.fresh_steps(task, decision.steps):
                return self.resplit_after_failures(task, root, decision, untouched, kept_files,
                                                   accepted_tree, accepted_paths)
            task = self.take_steps(task, decision, can_split)
            if decision.status == "completed" and kept:
                # The architect judges the step done with the passing work kept on it: that work is
                # the step, so commit it rather than treat the verdict as a refusal to plan.
                return self.close_with_kept(task, root, decision.summary, untouched, kept_files,
                                            accepted_tree, accepted_paths)
            if decision.status == "completed" and task.next_step is not None and not self.git.changed_paths(root):
                # The architect found this step already done by the code as it is: nothing to change.
                return self.skip_step(task, root, decision)
            task, plan, planned_by = self.planned(task, request, decision, can_split, root, previous_plan,
                                                  accepted_tree, kept_files | operated, planned_by=ready_kind)
            too_large = "" if takeover else self.executor.too_large(plan, root)
            if too_large:
                # One more plan, told it didn't fit, before the architect writes it instead.
                task, decision = self.ask_architect(task, replace(request, feedback={
                    **request.feedback, "outcome": "too_large", "detail": too_large, "plan": asdict(plan),
                }))
                task = self.record_assumptions(task, decision)
                task = self.take_steps(task, decision, can_split)
                task, plan, planned_by = self.planned(task, request, decision, can_split, root, previous_plan,
                                                      accepted_tree, kept_files | operated)
                too_large = self.executor.too_large(plan, root)
            skipped = too_large or ("The local model changed nothing or ran out of time in its last two "
                                    "attempts." if idle >= 2 and not takeover else "")
            if skipped:
                # Another local attempt would only spend the attempt, so the architect writes this one.
                writer = self.takeover_by(task.architect, written)
                if writer is None:
                    raise NightShiftError(f"{skipped} None of tonight's architects can take over (only Claude "
                                          f"Code and Codex can edit files).", "attempt_limit")
                takeover = True
            used = sum(item.get("by", "").startswith("architect:") and not item.get("no_writer")
                       for item in task.counted_attempts)
            if takeover and used >= takeovers:
                raise NightShiftError(f"{skipped or ('Architects only.' if not local_limit else 'The local model used all its attempts.')} The architect has "
                                      f"already written {used} attempts on this step.", "attempt_limit")
            report = task.report
            attempts = report.setdefault("attempts", [])
            attempt = {"number": number, "step": task.next_step, "run": task.run, "started_at": timestamp(),
                       "plan": asdict(plan),
                       "by": f"architect:{writer}" if takeover else "local"}
            # Files kept increments changed stay in scope and are committed with the step, but the
            # plan (and the file limit, and what the writer is handed) is only what's left to do.
            scope = set(plan.files) | kept_files | operated
            # Edits earlier attempts on the step left standing (a plan of file operations alone keeps
            # them) are still the step's work, so they stay in scope rather than counting as strays.
            scope |= {name for item in task.step_attempts
                      for name in item.get("scope") or item["plan"]["files"]} & self.git.changed_paths(root)
            if scope != set(plan.files):
                attempt["scope"] = sorted(scope)
            if skipped:
                attempt["skipped_local"] = skipped
            if planned_by:
                attempt["planned_by"] = planned_by
            attempt["plan_kb"] = self.plan_kb(root, plan)
            attempts.append(attempt)
            report.pop("requeued", None)
            task = self.update(task, State.IMPLEMENTING, attempts=number, report=redact(report))
            # The files as this attempt finds them: its own lines, and its operations', count from here.
            attempt["start_tree"] = self.stage_step(root, scope, accepted_tree, accepted_paths)
            # Copies, moves and deletions are NightShift's to do, not the writer's: done exactly, first.
            operations_failed, writer_plan = None, plan
            if plan.operations:
                touched, problems = apply_operations(root, plan.operations,
                                                     lambda folder: self.git.files_under(root, folder), shareable,
                                                     done=operated & self.git.changed_paths(root))
                if problems:
                    operations_failed = Result(["nightshift", "file operations"], 1, "",
                                               "No file operations were carried out:\n" + "\n".join(problems),
                                               False, 0.0)
                else:
                    scope |= touched
                    operated |= touched
                    if forced := self.git.keep_tracked(root, touched):
                        attempt["kept_where_ignored"] = forced
                    attempt["operation_paths"] = sorted(touched)
                    attempt["scope"] = sorted(scope)
                    attempt["operations_tree"] = self.stage_step(root, scope, accepted_tree, accepted_paths)
                    attempt["operation_lines"] = self.lines_between(root, attempt["start_tree"],
                                                                    attempt["operations_tree"])
                    writer_plan = replace(plan, instructions=plan.instructions.rstrip() + "\n\n"
                                          + describe_operations(plan.operations))
                task = self.update(task, report=redact(report))
            if operations_failed or not plan.files:
                # Nothing for a writer to do: the operations were the whole plan, or couldn't be done.
                result = operations_failed or Result(["nightshift", "file operations"], 0,
                                                     "NightShift carried out the file operations.", "", False, 0.0)
                attempt["no_writer"] = True
            elif takeover:
                editor = self.editor(writer)
                editor.feedback = {**feedback, "originals": self.originals(root, plan, accepted_tree)}
                editor.last_tokens = None
                editor.session = session_key(task)
                try:
                    result = editor.implement(writer_plan, root)
                except NightShiftError as exc:
                    attempt["architect_tokens"] = editor.last_tokens
                    attempt["architect_outcome"] = "failed"
                    attempt["architect_error_kind"] = exc.kind
                    attempt["finished_at"] = timestamp()
                    task = self.update(task, report=redact(report))
                    raise
                if editor.last_tokens:
                    attempt["architect_tokens"] = editor.last_tokens
            else:
                before_edit = self.plan_originals(root, plan, accepted_tree)
                # One time limit for the local attempt, its editor's retries and repair pass included.
                self.executor.deadline = monotonic() + self.config.executor.timeout_seconds
                self.executor.applied = set()
                result = self.executor.implement(writer_plan, root)
                # Small models write spaces into tab-indented files, which then don't parse.
                if repaired := indentation.repair_files(root, before_edit):
                    attempt["indentation_repaired"] = repaired
            attempt["executor"] = asdict(result)
            # Edits outside the plan are undone rather than ending the task; the next plan hears which.
            if stray := sorted(self.git.changed_paths(root) - scope - accepted_paths):
                for name in stray:
                    self.git.restore(root, accepted_tree, name)
                attempt["outside_plan"] = stray
            # Count before redaction, which masks the "Tokens: …" lines.
            if not takeover and any(executor_tokens(result.stdout)):
                sent, received = executor_tokens(result.stdout)
                attempt["tokens"] = {"sent": sent, "received": received}
            task = self.update(task, State.VALIDATING, report=redact(report))
            self.git.guard(task, root)
            tree = self.stage_step(root, scope, accepted_tree, accepted_paths)
            # Nothing to check when the step is still untouched: the reply explains why, for the next plan.
            changed = tree != untouched
            idle = idle + 1 if not takeover and (result.timed_out or (result.ok and not changed)) else 0
            passed = False
            if result.ok and changed:
                before = self.git.untracked(root)
                tests = validate(self.runner, root, self.config.validation.commands, self.config.validation.timeout_seconds)
                self.git.remove_new(root, before)
                attempt["tests"] = [asdict(test) for test in tests]
                task = self.update(task, report=redact(report))
                self.git.guard(task, root)
                if self.stage_step(root, scope, accepted_tree, accepted_paths) != tree:
                    raise NightShiftError("Validation changed the proposed files.", "permission")
                passed = all(test.ok for test in tests)
            repairable = not takeover and not attempt.get("no_writer") and result.ok and changed and not passed
            for _ in range(LOCAL_REPAIRS if repairable else 0):
                # The local writer sees the errors and fixes its own change: no architect round trip.
                errors = [line for test in tests if not test.ok
                          for line in error_lines(test.stdout + "\n" + test.stderr)]
                # No recognisable error lines: the end of the failing check's output says what happened.
                errors = errors or [(test.stdout + "\n" + test.stderr).strip()[-1800:]
                                    for test in tests if not test.ok]
                repair_plan = replace(writer_plan, instructions=writer_plan.instructions.rstrip() + "\n\n"
                                      + REPAIR_NOTE + "\n".join(errors))
                before_edit = self.plan_originals(root, plan, accepted_tree)
                # The checks' time isn't the writer's: the pass gets it back on the attempt's clock.
                if getattr(self.executor, "deadline", None):
                    self.executor.deadline += sum(test.duration_seconds for test in tests)
                fix = self.executor.implement(repair_plan, root)
                if repaired := indentation.repair_files(root, before_edit):
                    attempt.setdefault("indentation_repaired", {}).update(repaired)
                if stray := sorted(self.git.changed_paths(root) - scope - accepted_paths):
                    for name in stray:
                        self.git.restore(root, accepted_tree, name)
                    attempt["outside_plan"] = sorted({*attempt.get("outside_plan", []), *stray})
                # One attempt, one record: the pass's time and tokens add to the attempt's. The checks
                # a re-run replaces move to the repair record (below), so their time still counts once.
                attempt["repair"] = {"executor": asdict(fix), "tests": []}
                merged = attempt["executor"]
                merged["duration_seconds"] = (merged.get("duration_seconds") or 0) + fix.duration_seconds
                if any(executor_tokens(fix.stdout)):
                    sent, received = executor_tokens(fix.stdout)
                    tokens = attempt.setdefault("tokens", {"sent": 0, "received": 0})
                    tokens.update(sent=tokens["sent"] + sent, received=tokens["received"] + received)
                task = self.update(task, report=redact(report))
                self.git.guard(task, root)
                tried, tree = tree, self.stage_step(root, scope, accepted_tree, accepted_paths)
                changed = tree != untouched
                if fix.ok and tree == tried:
                    break  # The pass changed nothing: the checks already ran on these files.
                if not fix.ok or not changed:
                    # The attempt stays what it was (its change failed the checks): the pass's partial
                    # edits are undone, so the files are the ones the checks ran on, and what went wrong
                    # with the pass is kept with it for the next plan.
                    for name in self.git.run(root, "diff", "--name-only", "--no-renames", "-z",
                                             tried, tree).split("\0"):
                        if name:
                            self.git.restore(root, tried, name)
                    tree = self.stage_step(root, scope, accepted_tree, accepted_paths)
                    changed = tree != untouched
                    attempt["repair"]["undone"] = True
                    break
                before = self.git.untracked(root)
                tests = validate(self.runner, root, self.config.validation.commands,
                                 self.config.validation.timeout_seconds)
                self.git.remove_new(root, before)
                attempt["repair"]["tests"] = attempt.get("tests", [])
                attempt["tests"] = [asdict(test) for test in tests]
                task = self.update(task, report=redact(report))
                self.git.guard(task, root)
                if self.stage_step(root, scope, accepted_tree, accepted_paths) != tree:
                    raise NightShiftError("Validation changed the proposed files.", "permission")
                passed = all(test.ok for test in tests)
            self.executor.deadline = self.executor.applied = None
            attempt["outcome"] = "passed" if passed else "failed" if changed or not result.ok else "no_changes"
            attempt["finished_at"] = timestamp()
            if not passed and changed:
                # What the failed attempt leaves in place for the next plan to build on.
                attempt["standing"] = self.standing_changes(root, untouched, tree)
                # And what it wrote itself, file by file, credited to its writer if the step keeps it.
                attempt["own_base"] = self.line_base(report, attempt, accepted_tree)
                attempt["end_tree"] = tree
                attempt["own_lines"] = self.lines_by_file(root, attempt["own_base"], tree)
            if passed:
                attempt["validated_tree"] = tree
            task = self.update(task, report=redact(report))
            if passed:
                return self.review(task, root, accepted_tree, accepted_paths)
            previous_plan, feedback = plan, self.feedback(attempt)
            if attempt_number < limit:
                task = self.update(task, State.PLANNING)
        raise NightShiftError("Attempt limit exhausted; inspect the attempt results.", "attempt_limit")

    def plan_originals(self, root: Path, plan: Plan, accepted_tree: str) -> dict[str, str]:
        """The plan's files as the attempt finds them, for the indentation repair."""
        found = {}
        for name in plan.files:
            path = root / name
            try:
                if path.is_file() and not path.is_symlink() and path.stat().st_size <= 2_000_000:
                    found[name] = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
        return found

    @staticmethod
    def plan_kb(root: Path, plan: Plan) -> int:
        """How much file text a plan hands its writer, as the files stand before it."""
        size = 0
        for name in plan.files:
            try:
                path = safe_path(root, name)
                size += path.stat().st_size if path.is_file() else 0
            except (NightShiftError, OSError):
                continue
        return round(size / 1024)

    def ready_decision(self, task: Task, previous_plan: Plan | None, feedback: dict) -> tuple[Decision | None, str]:
        """A plan for the next local attempt that needs no architect call, or None.

        A review that found a passing change unfinished already planned what's left: that plan is
        the next one. And a local writer whose first go at a plan failed its checks (not one that ran
        out of time, which says the plan is too big) gets a second go at the same plan, with what went
        wrong, before the architect plans again: the architect's planning is the expensive part."""
        previous = task.step_attempts
        if not previous or previous_plan is None:
            return None, ""
        last = previous[-1]
        if last.get("outcome") == "incomplete" and last.get("kept_tree") and (ahead := last.get("next_plan")):
            return Decision("implement", last.get("review", ""), Plan(**ahead)), "review"
        if (SAME_PLAN_RETRY and last.get("by") == "local" and last.get("outcome") == "failed"
                and last.get("planned_by") != "same_plan" and not self.writer_timed_out(last)
                and not last.get("no_writer") and previous_plan.files):
            notes = retry_notes(feedback)
            if notes:
                return Decision("implement", "The same plan again, with what went wrong.", replace(
                    previous_plan, operations=[],
                    instructions=previous_plan.instructions.rstrip() + "\n\n" + RETRY_NOTE + notes)), "same_plan"
        return None, ""

    def originals(self, root: Path, plan: Plan, accepted_tree: str) -> dict[str, str]:
        """The plan's files as they were before this step's attempts, where those attempts changed
        them: a takeover editor can only see the files as the local model left them, so without
        these it can't put back what an attempt deleted."""
        kept, budget = {}, ORIGINALS_LIMIT
        for name in plan.files:
            try:
                text = self.git.run(root, "show", f"{accepted_tree}:{name}", output_limit=budget + 1)
            except NightShiftError:
                continue  # new in this step
            path = root / name
            current = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None
            if text == current or len(text) > budget:
                continue
            kept[name] = text
            budget -= len(text)
        return kept

    def record_assumptions(self, task: Task, decision: Decision) -> Task:
        """Keep the architect's guesses about an unclear task, for the morning report."""
        report = task.report
        kept = report.setdefault("assumptions", [])
        new = [{"step": task.next_step, "text": text} for text in decision.assumptions
               if text not in {item["text"] for item in kept}]
        if not new:
            return task
        kept.extend(new)
        return self.update(task, report=redact(report))

    def take_steps(self, task: Task, decision: Decision, can_split: bool) -> Task:
        """Record the steps an architect split a task into; its plan is for the first of them."""
        steps = decision.steps
        if not (can_split and decision.status == "implement" and 2 <= len(steps) <= MAX_SPLIT
                and all(len(step) <= 1000 for step in steps)) or task.report.get("steps"):
            return task
        report = task.report
        report["steps"] = [{"description": step} for step in steps]
        report["split_by"] = task.architect
        return self.update(task, report=redact(report))

    @staticmethod
    def resize_steps(decision: Decision) -> bool:
        steps = decision.steps
        return (decision.status == "implement" and 2 <= len(steps) <= MAX_SPLIT
                and all(len(step) <= 1000 for step in steps))

    @staticmethod
    def step_progress(task: Task) -> dict:
        """How the current step has gone, for an architect deciding whether to resize it."""
        return {"passing_increments_kept": task.increments, "increment_limit": MAX_INCREMENTS,
                "failed_attempts_in_a_row": len(task.counted_attempts),
                "steps_so_far": len(task.report.get("steps", [])) or 1, "step_limit": MAX_STEPS}

    @staticmethod
    def can_resplit(task: Task, *, progress: bool) -> bool:
        """Whether the current step may be resized: room for more steps, and, when nothing on it
        has passed yet, not already resized too many levels down (which could otherwise go on forever)."""
        steps = task.report.get("steps", [])
        if (len(steps) or 1) + 2 > MAX_STEPS:
            return False
        if steps and not task.report.get("split_by"):
            # Steps the task arrived with (a suite's or the user's) are kept as given.
            return False
        depth = steps[task.next_step - 1].get("depth", 0) if steps and task.next_step else 0
        return progress or depth < MAX_RESPLIT_DEPTH

    @staticmethod
    def fresh_steps(task: Task, new: list[str]) -> list[str]:
        """The proposed smaller steps that aren't already waiting later on the checklist. An
        architect resizing a step sometimes sends back the rest of the checklist as it stands;
        inserting it again would make every remaining step run twice."""
        def key(text: str) -> str:
            text = re.sub(r"^\s*step\s*\d+\s*[:.)-]\s*", "", text, flags=re.I)
            return " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())
        steps = task.report.get("steps", [])
        waiting = {key(step["description"]) for step in steps[task.next_step or 0:]
                   if not step.get("completed_at")}
        return [step for step in new if key(step) not in waiting]

    def insert_steps(self, task: Task, new: list[str], *, progress: bool) -> Task:
        """Put the architect's smaller steps right after the current one, which then ends with the
        work it has. A task that wasn't split yet becomes step 1 of its own checklist first."""
        report = task.report
        new = new[:max(0, MAX_STEPS - (len(report.get("steps", [])) or 1))]
        if not report.get("steps"):
            report["steps"] = [{"description": task.description}]
            report["split_by"] = task.architect
            for attempt in report.get("attempts", []):
                if attempt.get("step") is None and attempt.get("run", 0) == task.run:
                    attempt["step"] = 1
            task = self.update(task, report=redact(report))
            report = task.report
        index = task.next_step
        current = report["steps"][index - 1]
        depth = current.get("depth", 0) + 1
        current["resized_into"] = len(new)
        current["resized_with_progress"] = progress
        report["steps"][index:index] = [{"description": step, "depth": depth, "resized_from": index}
                                        for step in new]
        report.setdefault("resizes", []).append({"step": index, "into": len(new), "progress": progress,
                                                 "by": task.architect, "at": timestamp()})
        return self.update(task, report=redact(report))

    def resplit_after_failures(self, task: Task, root: Path, decision: Decision, kept_tree: str,
                               kept_files: set[str], accepted_tree: str, accepted_paths: set[str]) -> Task:
        """The architect resized a step after failed attempts: undo the failed edits, keep any passed
        increments as this step's part, and go on to the first smaller step."""
        task = self.insert_steps(task, self.fresh_steps(task, decision.steps), progress=bool(kept_files))
        return self.close_with_kept(task, root, f"Resized into smaller steps: {decision.summary}", kept_tree,
                                    kept_files, accepted_tree, accepted_paths)

    def restore_kept(self, root: Path, kept_tree: str, kept_files: set[str], accepted_tree: str,
                     accepted_paths: set[str]) -> str:
        """Undo failed edits since the step's kept work, leaving that work staged."""
        for name in sorted(self.git.changed_paths(root) | self.git.staged_paths_since(root, kept_tree)):
            self.git.restore(root, kept_tree, name)
        tree = self.stage_step(root, kept_files, accepted_tree, accepted_paths)
        if tree != kept_tree:
            raise NightShiftError("The step's kept work couldn't be restored.", "attempt_limit")
        return tree

    def close_with_kept(self, task: Task, root: Path, review: str, kept_tree: str, kept_files: set[str],
                        accepted_tree: str, accepted_paths: set[str]) -> Task:
        """End the current step (or the unsplit task) with the passing work kept on it, failed edits
        since undone, and commit it."""
        tree = self.restore_kept(root, kept_tree, kept_files, accepted_tree, accepted_paths)
        progress = bool(kept_files)
        report = task.report
        step = task.next_step
        if step is not None:
            sizes = {}
            for name in sorted(kept_files):
                path = root / name
                sizes[name] = path.stat().st_size if path.is_file() else None
            report["steps"][step - 1].update(
                completed_at=timestamp(), architect=task.architect, files=sorted(kept_files), file_sizes=sizes,
                tree=tree, review=review, unchanged=not progress,
            )
        else:
            report["review"] = review
        checkpoint = {"tree": tree, "auto_commit": self.config.execution.auto_commit, "step": step}
        task = self.update(task, State.VALIDATING, checkpoint=checkpoint, report=redact(report))
        return self.finish(task, root)

    def takeover_by(self, lead: str | None, turn: int = 0) -> str | None:
        """Who writes a takeover change: the leading architect if it can edit files, otherwise the
        first after it in your order that can (Grok, and Antigravity before its edit mode, only plan).
        Later turns on the same step go round the editing architects in order."""
        names = list(self.architects)
        start = names.index(lead) if lead in names else 0
        editors = [name for name in names[start:] + names[:start] if self.editor(name) is not None]
        return editors[turn % len(editors)] if editors else None

    def editor(self, name: str | None) -> Executor | None:
        """The architect's own file editor for a takeover, if it has one."""
        if name in self.editors:
            return self.editors[name]
        connection = self.architects.get(name or "")
        if connection is None:
            return None
        if isinstance(connection.adapter, MockArchitect):
            editor = MockExecutor()
        else:
            editor = editor_for(name, self.config.architect, self.runner)
        self.editors[name] = editor
        return editor

    def stage_step(self, root: Path, paths: set[str], accepted_tree: str,
                   accepted_paths: set[str]) -> str:
        tree = self.git.stage(root, paths | accepted_paths, editable=paths)
        if accepted_paths and self.git.staged_paths_since(root, accepted_tree) - paths:
            raise NightShiftError("Changes outside the current checklist step's plan.", "permission")
        return tree

    def review(self, task: Task, root: Path, accepted_tree: str, accepted_paths: set[str]) -> Task:
        report = task.report
        attempt = report["attempts"][-1]
        plan, tree = Plan(**attempt["plan"]), attempt["validated_tree"]
        scope = set(attempt.get("scope") or plan.files)
        if self.stage_step(root, scope, accepted_tree, accepted_paths) != tree:
            raise NightShiftError("Validated files changed before review.", "permission")
        attempt["lines"] = self.lines_changed(root, report, attempt, accepted_tree, tree)
        self.credit_standing(report, attempt, root, tree)
        report["diff_stat"] = self.git.run(root, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--stat")
        report["patch"] = self.git.run(root, "diff", "--cached", "--no-ext-diff", "--no-textconv", output_limit=32_000)
        patch = (self.git.run(root, "diff", "--cached", "--no-ext-diff", "--no-textconv",
                              accepted_tree, "--", output_limit=12_000)
                 if accepted_paths else report["patch"][:12_000])
        task = self.update(task, report=redact(report))
        can_resplit = self.can_resplit(task, progress=True)
        request = self.request(task, root, task.attempts, plan, {
            **self.feedback(attempt), "patch": redact(patch),
            **({"step_progress": self.step_progress(task)} if can_resplit else {}),
        }, can_resplit=can_resplit)
        task, review = self.ask_architect(task, request)
        if review.status == "blocked":
            # As with a plan, once more for a best judgement: a review that can't confirm everything
            # (it sees the change and the files it reads, not the whole repository) shouldn't end a
            # task whose change passed its checks.
            task = self.record_assumptions(task, review)
            task, review = self.ask_architect(task, replace(request, feedback={
                **request.feedback, "blocked_once": review.summary}))
        task = self.record_assumptions(task, review)
        report = task.report
        resized = can_resplit and review.status == "implement" and self.resize_steps(review)
        fresh = self.fresh_steps(task, review.steps) if resized else []
        if resized and not fresh:
            # The "smaller steps" were only the rest of the checklist: the step is done as it is.
            review = replace(review, status="completed")
            resized = False
        if resized:
            # The passed work is this step's part; what's left becomes smaller steps after it.
            task = self.insert_steps(task, fresh, progress=True)
            report = task.report
        elif review.status in {"implement", "failed"} and task.increments >= MAX_INCREMENTS:
            raise NightShiftError(f"The step was still unfinished after {MAX_INCREMENTS} passing increments.",
                                  "attempt_limit")
        if review.status in {"implement", "failed"} and not resized:
            # Passing but unfinished or not right yet: keep the work and plan what's left, rather than
            # throwing away a change that passed its checks.
            latest = report["attempts"][-1]
            latest.pop("validated_tree")
            latest.update(outcome="incomplete", review=review.summary, kept_tree=tree)
            if review.status == "implement" and review.plan and review.plan.instructions.strip() \
                    and (review.plan.files or review.plan.operations):
                # The review planned what's left: the next attempt carries it out without asking again.
                latest["next_plan"] = asdict(review.plan)
            return self.update(task, State.PLANNING, report=redact(report))
        if review.status != "completed" and not resized:
            raise self.decision_error(review, "Architect declined validation results.")
        report["review"] = review.summary
        auto_commit = self.config.execution.auto_commit
        step = task.next_step
        if step is not None:
            steps = report["steps"]
            accepted_at = timestamp()
            paths = sorted(scope)
            sizes = {}
            for name in paths:
                path = root / name
                try:
                    sizes[name] = path.stat().st_size if path.is_file() else None
                except OSError:
                    sizes[name] = None
            steps[step - 1].update(
                completed_at=accepted_at, architect=task.architect, files=paths, file_sizes=sizes,
                tree=tree, review=review.summary, validation_commands=len(attempt.get("tests", [])),
            )
            if step < len(steps) and not auto_commit:
                return self.update(task, State.PLANNING, report=redact(report))
        # The checkpoint lets a restart finish the commit (and push) without redoing the work.
        checkpoint = {"tree": tree, "auto_commit": auto_commit, "step": step}
        task = self.update(task, checkpoint=checkpoint, report=redact(report))
        return self.finish(task, root)

    def lines_changed(self, root: Path, report: dict, attempt: dict, accepted_tree: str, tree: str) -> dict | None:
        """Lines this attempt itself added and removed, counted from the work kept before it on this
        step, so the local model and the architect are each credited only with what they wrote."""
        return self.lines_between(root, self.line_base(report, attempt, accepted_tree), tree)

    @staticmethod
    def line_base(report: dict, attempt: dict, accepted_tree: str) -> str:
        """Where the attempt's own lines are counted from: the step's kept work, or the files as
        NightShift's file operations left them, whichever came last, so copies and moves are credited
        to nobody."""
        if attempt.get("operations_tree"):
            return attempt["operations_tree"]
        if attempt.get("start_tree"):
            # Earlier failed attempts' edits stand in it: they're credited to their own writers.
            return attempt["start_tree"]
        for earlier in reversed(report["attempts"][:-1]):
            if earlier.get("step") != attempt.get("step") or earlier.get("run", 0) != attempt.get("run", 0):
                continue
            if earlier.get("kept_tree"):
                return earlier["kept_tree"]
            if earlier.get("operations_tree"):
                return earlier["operations_tree"]
        return accepted_tree

    def standing_changes(self, root: Path, base: str, tree: str, limit: int = 80) -> list[str]:
        """Each file the step's failed attempts have changed so far, with its lines added and removed."""
        try:
            numstat = self.git.run(root, "diff", "--numstat", "--no-renames", "--no-ext-diff",
                                   "--no-textconv", base, tree)
        except NightShiftError:
            return []
        changes = []
        for line in numstat.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                changes.append(f"{parts[2]} (+{parts[0]} -{parts[1]})")
        return changes[:limit] + ([f"... and {len(changes) - limit} more"] if len(changes) > limit else [])

    def credit_standing(self, report: dict, attempt: dict, root: Path | None = None, final: str | None = None) -> None:
        """Credit the edits failed attempts left standing, which the attempt that passed built on, to
        whoever wrote them: the attempts since the step's last kept work, for files no later attempt
        dropped (a file left out of a plan is put back, so its edits don't stand), and only the lines
        that are still so in the passed files (a later attempt may have rewritten them)."""
        same = [item for item in report["attempts"]
                if item.get("step") == attempt.get("step") and item.get("run", 0) == attempt.get("run", 0)]
        since = []
        for item in reversed(same[:-1]):
            if item.get("kept_tree"):
                break
            since.insert(0, item)
        for index, earlier in enumerate(since):
            if earlier.get("outcome") != "failed" or not earlier.get("own_lines"):
                continue
            later = [*since[index + 1:], attempt]
            stood = set(earlier["own_lines"])
            for item in later:
                stood &= {*(item.get("scope") or item["plan"]["files"]), *item.get("operation_paths", [])}
            if not stood:
                continue
            if root is not None and final and earlier.get("own_base") and earlier.get("end_tree"):
                lines = self.surviving_lines(root, earlier["own_base"], earlier["end_tree"], final, stood)
            else:
                lines = {"added": sum(earlier["own_lines"][name][0] for name in stood),
                         "removed": sum(earlier["own_lines"][name][1] for name in stood)}
            if lines["added"] or lines["removed"]:
                earlier["lines"] = lines
                earlier["standing_kept"] = True

    def surviving_lines(self, root: Path, base: str, end: str, final: str, names: set[str]) -> dict:
        """Of the lines an attempt added and removed (base to end), those still added or still gone
        in the final files."""
        from collections import Counter
        added = removed = 0
        for name in sorted(names):
            try:
                diff = self.git.run(root, "diff", "-U0", "--no-renames", "--no-ext-diff", "--no-textconv",
                                    base, end, "--", f":(literal){name}")
            except NightShiftError:
                continue
            try:
                text = self.git.run(root, "show", f"{final}:{name}")
            except NightShiftError:
                text = ""
            have, still = Counter(text.splitlines()), Counter(text.splitlines())
            for line in diff.splitlines():
                if line.startswith("+") and not line.startswith("+++"):
                    if have[line[1:]] > 0:
                        have[line[1:]] -= 1
                        added += 1
                elif line.startswith("-") and not line.startswith("---"):
                    if still[line[1:]] > 0:
                        still[line[1:]] -= 1
                    else:
                        removed += 1
        return {"added": added, "removed": removed}

    def lines_by_file(self, root: Path, base: str, tree: str) -> dict[str, list[int]]:
        try:
            numstat = self.git.run(root, "diff", "--numstat", "--no-renames", "--no-ext-diff", "--no-textconv",
                                   base, tree)
        except NightShiftError:
            return {}
        found = {}
        for line in numstat.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
                found[parts[2]] = [int(parts[0]), int(parts[1])]
        return found

    def lines_between(self, root: Path, base: str, tree: str) -> dict | None:
        try:
            numstat = self.git.run(root, "diff", "--numstat", "--no-ext-diff", "--no-textconv", base, tree)
        except NightShiftError:
            return None
        added = removed = 0
        for line in numstat.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():  # binary files show "-"
                added, removed = added + int(parts[0]), removed + int(parts[1])
        return {"added": added, "removed": removed}

    def skip_step(self, task: Task, root: Path, decision: Decision) -> Task:
        """Mark a step the code already satisfies as done, with no change and no commit."""
        report = task.report
        step = task.next_step
        tree = self.git.run(root, "write-tree").strip()
        report["steps"][step - 1].update(
            completed_at=timestamp(), architect=task.architect, files=[], tree=tree,
            review=decision.summary, unchanged=True,
        )
        checkpoint = {"tree": tree, "auto_commit": self.config.execution.auto_commit, "step": step}
        task = self.update(task, State.VALIDATING, checkpoint=checkpoint, report=redact(report))
        return self.finish(task, root)

    def finish(self, task: Task, root: Path) -> Task:
        """Commit the reviewed step (or whole task), push it, and move on to the next step or finish."""
        checkpoint = task.checkpoint
        step = checkpoint.get("step")
        self.git.guard(task, root, check_head=not checkpoint["auto_commit"])
        if not checkpoint["auto_commit"] and self.git.run(root, "write-tree").strip() != checkpoint["tree"]:
            raise NightShiftError("Validated index changed before completion.", "permission")
        commit = self.git.commit(task, root, checkpoint["tree"], step) if checkpoint["auto_commit"] else None
        committed_at = timestamp() if commit else None
        report = task.report
        report.pop("error", None)
        steps = report.get("steps", [])
        if step is not None and steps:
            steps[step - 1]["commit"] = commit
        commits = report.setdefault("commits", [])
        if commit and commit not in commits:
            commits.append(commit)
        if commit:
            report.setdefault("accepted_commits", []).append({"sha": commit, "time": committed_at, "step": step})
        if step is not None and steps:
            steps[step - 1]["commit_at"] = committed_at
        if step is not None and step < len(steps):
            # The next step builds on this commit; the worktree's HEAD already points at it.
            state = State.PLANNING if task.status in ACTIVE else State.PENDING
            task = self.update(task, state, base_commit=commit or task.base_commit, checkpoint=None,
                               report=report)
            return self.publish_progress(task)
        task = self.update(task, State.COMPLETED, commit_sha=commits[-1] if commits else None,
                           checkpoint=None, report=report)
        return self.publish_progress(task)

    def publish_progress(self, task: Task) -> Task:
        """Push the night's branch after every commit, so green on the dashboard means GitHub has it."""
        execution = self.config.execution
        commits = task.report.get("commits", [])
        if not (execution.auto_commit and execution.auto_push and commits):
            return task
        latest = commits[-1]
        if task.report.get("pushed_commit") == latest:
            return task
        from .publishing import publish
        from .reporting import render_progress
        branch = task.branch
        night = [item for item in self.db.list() if item.branch == branch]
        done = sum(item.status == State.COMPLETED for item in night)
        title = f"NightShift {branch.removeprefix('nightshift/')}: {done} of {len(night)} tasks done"
        result = publish(self.home, Path(task.repository), branch, task.protected_branch, title,
                         render_progress(night, branch), pull_request=execution.pull_request)
        report = task.report
        github = report.setdefault("github", {})
        github["checked_at"] = timestamp()
        if result.pushed:
            report["pushed_commit"] = latest
            github.pop("problem", None)
            for step in report.get("steps", []):
                if step.get("commit") and step["commit"] in commits[:commits.index(latest) + 1]:
                    step["pushed"] = True
        if result.pull_request:
            github["pull_request"] = result.pull_request
        if result.problem:
            github["problem"] = result.problem
        return self.update(task, report=redact(report))

    @staticmethod
    def decision_error(decision: Decision, fallback: str) -> NightShiftError:
        return NightShiftError(decision.summary or fallback, "permission" if decision.status == "blocked" else "architect")

    def ask_architect(self, task: Task, request: ArchitectRequest) -> tuple[Task, Decision]:
        names = list(self.architects)
        selected = names.index(task.architect)
        for index in range(selected, len(names)):
            connection = self.architects[names[index]]
            self.runner.remaining(60)
            try:
                remaining = connection.remaining_percent() if connection.remaining_percent else None
            except NightShiftError:
                remaining = None
            if remaining is not None and not 0 <= remaining <= 100:
                remaining = None
            try:
                reserved = connection.reserve_reached() if connection.reserve_reached else ""
            except (NightShiftError, OSError):
                reserved = ""
            if remaining is not None and 0 <= remaining < 5:
                reason = "low_quota"
                failure = NightShiftError(f"{connection.name} has less than 5% remaining.", "rate_limit")
            elif reserved:
                reason = "reserve"
                failure = NightShiftError(f"{connection.name}: {reserved}.", "rate_limit")
            else:
                def record_call(tokens, error, retry_index, call_started_at, call_started):
                    nonlocal task
                    report = task.report
                    finished_at = timestamp()
                    elapsed = max(0.0, monotonic() - call_started)
                    output_tokens = (tokens or {}).get("output")
                    call = {
                        "architect": connection.name, "phase": task.status.value, "step": request.step,
                        "attempt": request.attempt, "started_at": call_started_at,
                        "finished_at": finished_at, "seconds": round(elapsed, 3),
                        "corrective": request.feedback.get("outcome") in {"failed", "no_changes"}
                        and task.status == State.PLANNING,
                        "time": finished_at, "tokens": tokens,
                        "outcome": "failed" if error else "success",
                        "error_kind": getattr(error, "kind", "unexpected") if error else None,
                        "error": str(error)[:400] if error else None,
                        "retry_index": retry_index,
                        "output_tokens_per_second": round(output_tokens / elapsed, 2)
                        if output_tokens and elapsed > 0 else None,
                    }
                    report.setdefault("architect_calls", []).append(call)
                    task = self.update(task, report=redact(report))

                try:
                    asked = replace(request, handovers=task.report.get("handovers", []), ledger=render_ledger(task))
                    for retry_index in range(2):
                        connection.adapter.last_tokens = None
                        call_started_at, started = timestamp(), monotonic()
                        try:
                            decision = connection.adapter.decide(asked)
                        except Exception as exc:
                            record_call(getattr(connection.adapter, "last_tokens", None), exc,
                                        retry_index, call_started_at, started)
                            # A garbled reply is usually a one-off: ask the same architect once more
                            # before handing the task to the next one. A hung or dropped call is asked
                            # again too when no other architect could take the task over.
                            if isinstance(exc, NightShiftError) and retry_index == 0 and (
                                    exc.kind == "protocol" or (exc.kind in {"timeout", "transient"}
                                                               and index + 1 == len(names))):
                                continue
                            raise
                        record_call(getattr(connection.adapter, "last_tokens", None), None,
                                    retry_index, call_started_at, started)
                        break
                    # The architect asked to read files in full: send them and ask again.
                    for _ in range(MAX_READ_ROUNDS):
                        if not decision.read_files or not task.worktree:
                            break
                        asked = replace(asked, files_read={**asked.files_read, **self.files_for_architect(
                            Path(task.worktree), decision.read_files, asked.files_read)})
                        report = task.report
                        report["architect_files_read"] = len(asked.files_read)
                        connection.adapter.last_tokens = None
                        call_started_at, started = timestamp(), monotonic()
                        try:
                            decision = connection.adapter.decide(asked)
                        except Exception as exc:
                            record_call(getattr(connection.adapter, "last_tokens", None), exc, 0,
                                        call_started_at, started)
                            raise
                        record_call(getattr(connection.adapter, "last_tokens", None), None, 0,
                                    call_started_at, started)
                    return task, decision
                except NightShiftError as exc:
                    if exc.kind not in {"rate_limit", "authentication", "dependency", "transient", "timeout",
                                        "protocol"}:
                        raise
                    failure = exc
                    reason = exc.kind
            if index + 1 == len(names):
                raise failure
            successor = names[index + 1]
            report = task.report
            report.setdefault("handovers", []).append({
                "from": connection.name, "to": successor, "reason": reason,
                "remaining_percent": remaining, "phase": task.status.value,
                "attempt": request.attempt, "step": request.step, "time": timestamp(),
                "previous_plan": asdict(request.previous_plan) if request.previous_plan else None,
                "outcome": request.feedback.get("outcome"),
            })
            task = self.update(task, architect=successor, report=redact(report))
        raise AssertionError("Architect selection did not terminate")

    def planned(self, task: Task, request: ArchitectRequest, decision: Decision, can_split: bool,
                root: Path, previous: Plan | None, accepted_tree: str,
                kept: set[str] = frozenset(), *, planned_by: str = "") -> tuple[Task, Plan, str]:
        """The decision's plan, checked. A plan that breaks the rules (no instructions, no files or
        too many) goes back to the architect once, told why, before the task fails."""
        try:
            return task, self.plan(decision, root, previous, accepted_tree, kept), planned_by
        except NightShiftError as exc:
            if exc.kind != "protocol":
                raise
            task, decision = self.ask_architect(task, replace(request, feedback={
                **request.feedback, "outcome": "invalid_plan", "detail": str(exc),
            }))
            task = self.record_assumptions(task, decision)
            task = self.take_steps(task, decision, can_split)
            return task, self.plan(decision, root, previous, accepted_tree, kept), ""

    def plan(self, decision: Decision, root: Path, previous: Plan | None, accepted_tree: str,
             kept: set[str] = frozenset()) -> Plan:
        plan = decision.plan
        if decision.status != "implement" or plan is None:
            raise self.decision_error(decision, "Architect did not provide an implementation plan.")
        least = 0 if plan.operations else 1
        if not plan.instructions.strip() or not least <= len(plan.files) <= MAX_PLAN_FILES:
            raise NightShiftError(f"Plan must specify instructions and 1–{MAX_PLAN_FILES} file paths, or "
                                  f"file operations (it listed {len(plan.files)} files).", "protocol")
        for name in plan.files:
            try:
                safe_path(root, name)
            except NightShiftError as exc:
                # A folder, or a path written wrongly: the plan is at fault, so it can be asked for again.
                raise NightShiftError(f"Plan files must be file paths relative to the repository root; "
                                      f"{exc}", "protocol") from exc
            if not shareable(name):
                raise NightShiftError(f"Restricted plan path: {name!r}", "permission")
        # A repair plan that drops a file an earlier attempt edited doesn't want those edits:
        # put the file back as it was before the step, so nothing sits outside the plan. A plan of
        # file operations alone edits nothing, so it drops nothing: earlier edits stay.
        if previous and plan.files:
            # Files kept increments changed are progress on this step, not edits to undo.
            for name in sorted((set(previous.files) - set(plan.files) - kept) & self.git.changed_paths(root)):
                self.git.restore(root, accepted_tree, name)
        return plan

    def request(self, task: Task, root: Path, number: int, previous: Plan | None,
                feedback: dict, *, can_split: bool = False, can_resplit: bool = False) -> ArchitectRequest:
        step = task.next_step
        description = task.report["steps"][step - 1]["description"] if step is not None else task.description
        # The task's attachments go with every plan and review for it, each step included.
        attached_text, images = attachments.for_prompt(self.home, task.id, task.report.get("attachments", []))
        brief = "\n\n".join(part for part in (task.report.get("brief", ""), attached_text) if part)
        images = [(label, str(path)) for label, path in images]
        if all(isinstance(connection.adapter, MockArchitect) for connection in self.architects.values()):
            return ArchitectRequest(description, number, [], {}, previous, feedback, step=step,
                                    brief=brief, images=images, can_split=can_split, can_resplit=can_resplit,
                                    session=session_key(task))
        tracked = [name for name in self.git.tracked(root) if shareable(name)]
        needles = set(description.lower().split())
        tracked.sort(key=lambda name: (
            name not in (previous.files if previous else []),
            not any(word in name.lower() for word in needles if len(word) > 3),
            not Path(name).name.lower().startswith("readme"),
            name,
        ))
        excerpts = {}
        budget = 24_000
        for name in tracked[:60]:
            try:
                path = safe_path(root, name)
                if not path.is_file():
                    continue
                with path.open("rb") as file:
                    data = file.read(min(3000, budget))
                if b"\0" in data:
                    continue
                excerpts[name] = data.decode("utf-8")
                budget -= len(data)
                if budget <= 0:
                    break
            except (NightShiftError, OSError, UnicodeError):
                continue
        # The checks as the architect reads them: the interpreter by name, not its path on this computer.
        checks = [" ".join([Path(command[0]).name, *command[1:]]) for command in self.config.validation.commands
                  if command]
        return ArchitectRequest(redact(description), number, tracked[:600], redact(excerpts),
                                previous, redact(feedback), step=step, brief=redact(brief), images=images,
                                local_model=self.local_model(root, tracked, task), can_split=can_split,
                                can_resplit=can_resplit,
                                session=session_key(task), checks=redact(checks))

    @staticmethod
    def files_for_architect(root: Path, names: list[str], already: dict[str, str]) -> dict[str, str]:
        """The files an architect asked to read, as they are now in the task's worktree and nowhere
        else: the experiment's hidden tests and the user's other files stay out of reach."""
        found, budget = {}, READ_BUDGET
        for name in names:
            if name in found or (name in already and not already[name].startswith(NOT_SENT)):
                continue
            if budget <= 0:
                found[name] = f"{NOT_SENT} this round's reading allowance is used up; ask for it again)"
                continue
            try:
                path = safe_path(root, name)
                if not shareable(name):
                    found[name] = "(not available: restricted path)"
                    continue
                if not path.is_file():
                    found[name] = "(no such file in the repository)"
                    continue
                with path.open("rb") as file:
                    data = file.read(min(READ_FILE_LIMIT, budget) + 1)
            except NightShiftError:
                found[name] = "(not available: not a file path inside the repository)"
                continue
            except OSError:
                found[name] = "(could not be read)"
                continue
            if b"\0" in data[:8000]:
                found[name] = "(binary file)"
                continue
            limit = min(READ_FILE_LIMIT, budget)
            text = data[:limit].decode("utf-8", errors="replace")
            if len(data) > limit:
                text += "\n… (cut here: the file is longer than one read allows)"
            found[name] = redact(text)
            budget -= min(len(data), limit)
        return found

    def local_model(self, root: Path, tracked: list[str], task: Task | None = None) -> dict:
        """What the local model can hold, for plans that fit it: the limit and the larger files; and
        how its plans have gone on this task so far, for steps sized to what it manages."""
        limit = self.executor.plan_limit_bytes()
        if not limit:
            return {}
        sizes = []
        for name in tracked:
            path = root / name
            if path.is_file() and not path.is_symlink():
                sizes.append((path.stat().st_size, name))
        sizes.sort(reverse=True)
        larger = {name: round(size / 1024) for size, name in sizes[:40] if size >= max(4096, limit // 8)}
        model = {"model": self.config.executor.model, "plan_files_limit_kb": limit // 1024,
                 "larger_files_kb": larger}
        if styles := indentation.by_extension(root, tracked):
            model["indentation"] = styles
        if task is not None and (record := self.track_record(task)):
            model["track_record"] = record
        return model

    @staticmethod
    def writer_timed_out(attempt: dict) -> bool:
        executor = attempt.get("executor") or {}
        repair = (attempt.get("repair") or {}).get("executor") or {}
        return bool(executor.get("timed_out") or repair.get("timed_out"))

    @staticmethod
    def track_record(task: Task, recent: int = 12) -> dict:
        """The local writer's plans on this task: how many passed their checks on its first go, and
        the latest plans' sizes and outcomes."""
        local = [item for item in task.report.get("attempts", [])
                 if item.get("by") == "local" and not item.get("no_writer") and item.get("outcome")]
        firsts = [item for item in local if item.get("planned_by") != "same_plan"]
        if not firsts:
            return {}
        passing = {"passed", "incomplete"}
        return {
            "plans": len(firsts),
            "passed_first_go": sum(item["outcome"] in passing for item in firsts),
            "passed_on_second_go": sum(item["outcome"] in passing for item in local
                                       if item.get("planned_by") == "same_plan"),
            "timed_out": sum(Supervisor.writer_timed_out(item) for item in local),
            "latest": [{"step": item.get("step"), "files": len(item["plan"]["files"]),
                        "kb": item.get("plan_kb"), "outcome": item["outcome"]} for item in local[-recent:]],
        }

    @staticmethod
    def feedback(attempt: dict) -> dict:
        def compact(result: dict) -> dict:
            short = {**result, "stdout": result["stdout"][-1800:], "stderr": result["stderr"][-1800:]}
            if result.get("returncode") and (errors := error_lines(result["stdout"] + "\n" + result["stderr"])):
                short["errors"] = errors
            return short

        executor = attempt.get("executor")
        feedback = {
            "outcome": attempt.get("outcome", "interrupted"),
            "executor": compact(executor) if executor else None,
            "tests": [compact(test) for test in attempt.get("tests", [])],
        }
        if attempt.get("review"):
            feedback["review"] = attempt["review"]
        if attempt.get("outside_plan"):
            feedback["reverted_outside_plan"] = attempt["outside_plan"]
        if attempt.get("standing"):
            feedback["standing_changes"] = attempt["standing"]
        repair = (attempt.get("repair") or {}).get("executor") or {}
        if repair:
            # The writer's own pass at the failed checks, and how it went.
            if attempt.get("outcome") == "passed":
                feedback["repair_pass"] = "it fixed the failing checks; the checks shown are from after it"
            elif attempt["repair"].get("undone"):
                feedback["repair_pass"] = ("it failed and its edits were undone; the checks shown are from "
                                           "before it: " + (repair.get("stderr") or "")[-1500:])
            elif attempt["repair"].get("tests"):
                feedback["repair_pass"] = "it changed the files, but the checks shown, from after it, still fail"
            else:
                feedback["repair_pass"] = "it changed nothing; the checks shown are from before it"
        return feedback

