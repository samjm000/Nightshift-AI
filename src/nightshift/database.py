from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .briefs import branch_label, validate_brief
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
            *, base_ref: str | None = None, brief: str = "", branch_name: str = "") -> Task:
        if not description.strip():
            raise NightShiftError("Task description is empty.", "configuration")
        steps = steps or []
        if len(steps) > 24 or any(not step.strip() or len(step) > 1000 for step in steps):
            raise NightShiftError("Use up to 24 nonempty steps with at most 1,000 characters each.", "configuration")
        report = {"steps": [{"description": step.strip()} for step in steps]} if steps else {}
        if brief := validate_brief(brief):
            report["brief"] = brief
        if label := branch_label(branch_name):
            report["branch_label"] = label
        task_id, now = uuid4().hex[:12], timestamp()
        with self.connection() as connection:
            connection.execute(
                """INSERT INTO tasks (id, description, repository, protected_branch, status, report, created_at, updated_at, base_ref)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (task_id, description, repository, branch, State.PENDING, json.dumps(report), now, now, base_ref),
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

    def recover(self) -> list[Task]:
        recovered = []
        for task in self.list():
            if task.status in ACTIVE:
                report = task.report
                report["error"] = {"kind": "interrupted", "message": "Previous run ended before recording completion."}
                recovered.append(self.update(task, State.INTERRUPTED, report=report))
        return recovered
