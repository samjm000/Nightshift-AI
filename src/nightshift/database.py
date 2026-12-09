from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from .briefs import validate_brief
from .errors import NightShiftError
from .tasks import ACTIVE, TRANSITIONS, State, Task


def timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class Database:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connection(self):
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def init(self):
        with self.connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, description TEXT NOT NULL,
                    repository TEXT NOT NULL, protected_branch TEXT NOT NULL,
                    status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    architect TEXT, executor TEXT, worktree TEXT,
                    base_commit TEXT, commit_sha TEXT, checkpoint TEXT,
                    report TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, base_ref TEXT
                );
                CREATE INDEX IF NOT EXISTS task_queue ON tasks (status, created_at);
                CREATE TABLE IF NOT EXISTS shifts (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'shift', benchmark TEXT,
                    status TEXT NOT NULL, branch TEXT NOT NULL,
                    started_at TEXT NOT NULL, finished_at TEXT,
                    settings TEXT NOT NULL DEFAULT '{}', hardware TEXT NOT NULL DEFAULT '{}',
                    metrics TEXT NOT NULL DEFAULT '{}', task_ids TEXT NOT NULL DEFAULT '[]',
                    links TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS shift_time ON shifts (started_at);
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(tasks)")}
            if "base_ref" not in columns:
                connection.execute("ALTER TABLE tasks ADD COLUMN base_ref TEXT")

    @staticmethod
    def unpack(row) -> Task:
        values = dict(row)
        values["status"] = State(values["status"])
        values["report"] = json.loads(values["report"])
        if values["checkpoint"] is not None:
            values["checkpoint"] = json.loads(values["checkpoint"])
        return Task(**values)

    def add(self, description: str, repository: str, branch: str, steps: list[str] | None = None,
            *, base_ref: str | None = None, brief: str = "", extra: dict | None = None, first: bool = False) -> Task:
        if not description.strip():
            raise NightShiftError("Task description is empty.", "configuration")
        steps = steps or []
        if len(steps) > 24 or any(not step.strip() or len(step) > 1000 for step in steps):
            raise NightShiftError("Use up to 24 nonempty steps with at most 1,000 characters each.", "configuration")
        report = {"steps": [{"description": step.strip()} for step in steps]} if steps else {}
        if brief := validate_brief(brief):
            report["brief"] = brief
        report.update(extra or {})
        task_id, now = uuid4().hex[:12], timestamp()
        created = now
        if first:
            # The queue runs oldest first, so a task to run first is dated just before the earliest waiting one.
            with self.connection() as connection:
                earliest = connection.execute("SELECT MIN(created_at) FROM tasks WHERE status = ?",
                                              (State.PENDING,)).fetchone()[0]
            if earliest and earliest <= now:
                created = (datetime.fromisoformat(earliest) - timedelta(milliseconds=1)).isoformat(
                    timespec="milliseconds")
        with self.connection() as connection:
            connection.execute(
                """INSERT INTO tasks (id, description, repository, protected_branch, status, report, created_at, updated_at, base_ref)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (task_id, description, repository, branch, State.PENDING, json.dumps(report), created, now, base_ref),
            )
        return self.get(task_id)

    def get(self, task_id: str) -> Task:
        with self.connection() as connection:
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise NightShiftError(f"Unknown task {task_id}.")
        return self.unpack(row)

    def list(self, state: State | None = None) -> list[Task]:
        with self.connection() as connection:
            if state is None:
                rows = connection.execute("SELECT * FROM tasks ORDER BY created_at, rowid")
            else:
                rows = connection.execute("SELECT * FROM tasks WHERE status = ? ORDER BY created_at, rowid", (state,))
            return [self.unpack(row) for row in rows]

    def queue_rows(self) -> list[sqlite3.Row]:
        with self.connection() as connection:
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(tasks)")}
            source = "base_ref" if "base_ref" in columns else "NULL AS base_ref"
            return connection.execute(
                f"SELECT id, description, protected_branch, status, {source} FROM tasks ORDER BY created_at, rowid"
            ).fetchall()

    def recent(self, limit: int = 30) -> list[Task]:
        with self.connection() as connection:
            rows = connection.execute("SELECT * FROM tasks ORDER BY updated_at DESC, rowid DESC LIMIT ?", (limit,))
            return [self.unpack(row) for row in rows]

    def update(self, task: Task, state: State | None = None, **changes) -> Task:
        if state is not None and state not in TRANSITIONS.get(task.status, set()):
            raise NightShiftError(f"Invalid transition {task.status} → {state}.")
        unknown = changes.keys() - {
            "attempts", "architect", "executor", "worktree", "base_commit", "commit_sha", "checkpoint", "report",
        }
        if unknown:
            raise ValueError(f"Unknown task fields: {unknown}")
        now = timestamp()
        if state is not None or "report" in changes:
            report = dict(changes.get("report", task.report))
            for key in ("timeline", "active_since", "elapsed_seconds"):
                if key in task.report:
                    report[key] = task.report[key]
                else:
                    report.pop(key, None)
            changes["report"] = report
        if state is not None:
            event = {"time": now, "state": state, "attempt": changes.get("attempts", task.attempts)}
            if error := report.get("error"):
                event["error"] = error.copy()
            report["timeline"] = [*report.get("timeline", []), event]
            if state in ACTIVE and task.status not in ACTIVE:
                report["active_since"] = now
            if state not in ACTIVE and (started := report.pop("active_since", None)):
                elapsed = (datetime.fromisoformat(now) - datetime.fromisoformat(started)).total_seconds()
                report["elapsed_seconds"] = round(report.get("elapsed_seconds", 0) + max(0, elapsed), 3)
            changes["report"] = report
        for key in ("checkpoint", "report"):
            if key in changes and changes[key] is not None:
                changes[key] = json.dumps(changes[key])
        changes.update(status=state or task.status, updated_at=now)
        assignments = ", ".join(f"{key} = ?" for key in changes)
        with self.connection() as connection:
            result = connection.execute(
                f"UPDATE tasks SET {assignments} WHERE id = ? AND status = ? AND updated_at = ?",
                (*changes.values(), task.id, task.status, task.updated_at),
            )
            if result.rowcount != 1:
                raise NightShiftError(f"Task {task.id} changed concurrently.")
        return self.get(task.id)

    # ---- shifts: one row per night, kept for history and benchmarks ----------------------

    def start_shift(self, branch: str, settings: dict, hardware: dict, *, kind: str = "shift",
                    benchmark: str | None = None) -> str:
        self.init()
        shift_id = uuid4().hex[:12]
        with self.connection() as connection:
            connection.execute(
                """INSERT INTO shifts (id, kind, benchmark, status, branch, started_at, settings, hardware)
                   VALUES (?, ?, ?, 'running', ?, ?, ?, ?)""",
                (shift_id, kind, benchmark, branch, timestamp(), json.dumps(settings), json.dumps(hardware)),
            )
        return shift_id

    def finish_shift(self, shift_id: str, status: str, metrics: dict, task_ids: list[str],
                     links: dict | None = None, finished_at: str | None = None) -> None:
        with self.connection() as connection:
            connection.execute(
                "UPDATE shifts SET status = ?, finished_at = ?, metrics = ?, task_ids = ?, links = ? WHERE id = ?",
                (status, finished_at or timestamp(), json.dumps(metrics), json.dumps(task_ids),
                 json.dumps(links or {}), shift_id),
            )

    def shifts(self, limit: int = 500) -> list[dict]:
        if not self.path.is_file():
            return []
        self.init()
        with self.connection() as connection:
            rows = connection.execute("SELECT * FROM shifts ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
        shifts = []
        for row in rows:
            shift = dict(row)
            for key in ("settings", "hardware", "metrics", "task_ids", "links"):
                shift[key] = json.loads(shift[key])
            shifts.append(shift)
        return shifts

    def get_meta(self, key: str) -> str:
        # Read-only: the window polls this every second, so it never creates tables itself.
        if not self.path.is_file():
            return ""
        try:
            with self.connection() as connection:
                row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        except sqlite3.OperationalError:
            return ""  # no meta table yet
        return row[0] if row else ""

    def set_meta(self, key: str, value: str) -> None:
        self.init()
        with self.connection() as connection:
            connection.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                               "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def list_cutoff(self) -> str:
        """Finished tasks from before this time belong to earlier nights: the list leaves them to
        History. It is the start of the latest night, or when the list was last cleared by hand."""
        if not self.path.is_file():
            return ""
        try:
            with self.connection() as connection:
                started = connection.execute("SELECT MAX(started_at) FROM shifts WHERE kind = 'shift'").fetchone()[0]
        except sqlite3.OperationalError:
            started = None
        return max(started or "", self.get_meta("list_cleared_at"))

    def close_abandoned_shifts(self) -> None:
        """A shift still marked running when a new one starts ended in a crash or power cut."""
        self.init()
        with self.connection() as connection:
            connection.execute("UPDATE shifts SET status = 'crashed' WHERE status = 'running'")

    def delete_history(self) -> int:
        """Forget finished work and every shift record. Queued and running tasks are kept."""
        self.init()
        with self.connection() as connection:
            shifts = connection.execute("DELETE FROM shifts WHERE status != 'running'").rowcount
            connection.execute("DELETE FROM tasks WHERE status IN ('completed', 'failed', 'blocked', 'written_off')")
        return shifts

    @staticmethod
    def editable(task: Task) -> bool:
        """Only work that hasn't started can be reworded: a run's record stays as it ran."""
        return task.status == State.PENDING and not task.attempts and not task.checkpoint and not task.worktree

    def edit(self, task_id: str, description: str, steps: list[str]) -> Task:
        task = self.get(task_id)
        if not self.editable(task):
            raise NightShiftError("Only tasks that haven't started yet can be edited.", "configuration")
        if not description.strip():
            raise NightShiftError("Task description is empty.", "configuration")
        if len(steps) > 24 or any(not step.strip() or len(step) > 1000 for step in steps):
            raise NightShiftError("Use up to 24 nonempty steps with at most 1,000 characters each.", "configuration")
        report = dict(task.report)
        report.pop("steps", None)
        if steps:
            report["steps"] = [{"description": step.strip()} for step in steps]
        with self.connection() as connection:
            changed = connection.execute(
                "UPDATE tasks SET description = ?, report = ?, updated_at = ? WHERE id = ? AND updated_at = ?",
                (description.strip(), json.dumps(report), timestamp(), task.id, task.updated_at),
            ).rowcount
        if not changed:
            raise NightShiftError("The task changed while you were editing it; try again.", "configuration")
        return self.get(task.id)

    def set_attachments(self, task_id: str, entries: list[dict]) -> Task:
        task = self.get(task_id)
        if not self.editable(task):
            raise NightShiftError("Attachments can only change before a task starts.", "configuration")
        report = dict(task.report)
        report.pop("attachments", None)
        if entries:
            report["attachments"] = entries
        with self.connection() as connection:
            changed = connection.execute(
                "UPDATE tasks SET report = ?, updated_at = ? WHERE id = ? AND updated_at = ?",
                (json.dumps(report), timestamp(), task.id, task.updated_at),
            ).rowcount
        if not changed:
            raise NightShiftError("The task changed while attaching; try again.", "configuration")
        return self.get(task.id)

    def reorder(self, task_ids: list[str]) -> None:
        """Put waiting tasks in this order. They swap their places in the queue between them, so
        tasks that have run keep theirs."""
        with self.connection() as connection:
            rows = connection.execute(
                f"SELECT id, created_at FROM tasks WHERE status = ? AND id IN ({','.join('?' * len(task_ids))})",
                (State.PENDING, *task_ids)).fetchall()
            if len(rows) != len(set(task_ids)) or len(task_ids) != len(set(task_ids)):
                raise NightShiftError("Only waiting tasks can be moved; refresh and try again.", "configuration")
            slots = sorted(row[1] for row in rows)
            # Tasks added together can share a timestamp; nudge ties apart by a millisecond each
            # so the new order holds.
            for index in range(1, len(slots)):
                if slots[index] <= slots[index - 1]:
                    slots[index] = (datetime.fromisoformat(slots[index - 1]) + timedelta(milliseconds=1)
                                    ).isoformat(timespec="milliseconds")
            for task_id, created in zip(task_ids, slots):
                connection.execute("UPDATE tasks SET created_at = ? WHERE id = ?", (created, task_id))

    def remove(self, task_id: str) -> None:
        task = self.get(task_id)
        if task.status in ACTIVE or task.checkpoint:
            raise NightShiftError("A running task can't be removed; stop the night first.", "configuration")
        with self.connection() as connection:
            connection.execute("DELETE FROM tasks WHERE id = ? AND updated_at = ?", (task.id, task.updated_at))

    def recover(self) -> list[Task]:
        recovered = []
        for task in self.list():
            if task.status in ACTIVE:
                report = task.report
                report["error"] = {"kind": "interrupted", "message": "Previous run ended before recording completion."}
                recovered.append(self.update(task, State.INTERRUPTED, report=report))
        return recovered
