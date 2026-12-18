"""One Codex session per task and role, resumed for each later call, like a developer who keeps
working in the same conversation instead of re-reading the whole briefing every time.

A session belongs to one task: NightShift ends it (and deletes Codex's saved copy) when the task
leaves the run, so nothing carries over between tasks or into the user's own Codex history.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import mkdtemp

# A session this long has carried a lot of history: start a fresh one with the full briefing.
MAX_TURNS = 40


@dataclass
class Session:
    directory: Path
    thread: str = ""
    turns: int = 0
    # What the session has already been shown: the last request fields, and file hashes.
    sent: dict = field(default_factory=dict)
    seen: dict[str, str] = field(default_factory=dict)
    # Codex reports a resumed session's usage as running totals for the whole session.
    usage: dict = field(default_factory=dict)


class CodexSessions:
    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}

    def get(self, key: str) -> Session | None:
        """The live session for key, or None when the next call should start a fresh one."""
        session = self.sessions.get(key)
        if session and (not session.thread or session.turns >= MAX_TURNS):
            self.end(key)
            return None
        return session

    def start(self, key: str) -> Session:
        self.end(key)
        session = Session(Path(mkdtemp(prefix="nightshift-codex-session-")))
        (session.directory / "runtime").mkdir(mode=0o700)
        self.sessions[key] = session
        return session

    def end(self, key: str) -> None:
        session = self.sessions.pop(key, None)
        if session is None:
            return
        shutil.rmtree(session.directory, ignore_errors=True)
        if session.thread:
            delete_rollout(session.thread)

    def end_task(self, task_id: str) -> None:
        for key in [key for key in self.sessions if key == task_id or key.startswith(f"{task_id}:")]:
            self.end(key)


def thread_id(stdout: str) -> str:
    """The session id Codex announces in its --json events."""
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "thread.started":
            return str(event.get("thread_id") or "")
    return ""


def delete_rollout(thread: str) -> None:
    """Remove Codex's saved transcript of a NightShift session."""
    if not thread or "/" in thread or "\\" in thread or ".." in thread:
        return
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    for folder in ("sessions", "archived_sessions"):
        root = home / folder
        if root.is_dir():
            for path in root.rglob(f"rollout-*{thread}.jsonl"):
                try:
                    path.unlink()
                except OSError:
                    pass


def changes(sent: dict, data: dict) -> dict:
    """The request fields that differ from what the session was last sent: excerpts file by file,
    and new ledger text as ledger_added when the ledger only grew."""
    delta = {}
    for key, value in data.items():
        before = sent.get(key)
        if value == before:
            continue
        if key in {"excerpts", "files_read"} and isinstance(value, dict) and isinstance(before, dict):
            if fresh := {name: text for name, text in value.items() if before.get(name) != text}:
                delta[key] = fresh
        elif key == "ledger" and isinstance(value, str) and isinstance(before, str) and before \
                and value.startswith(before):
            delta["ledger_added"] = value[len(before):]
        else:
            delta[key] = value
    return delta


def file_hash(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def this_turn(session: Session, reported: dict | None) -> dict | None:
    """One turn's tokens from the session's running totals: what's new since the last turn."""
    if not reported:
        return reported
    turn = {key: max(0, (value or 0) - (session.usage.get(key) or 0)) if isinstance(value, (int, float))
            else value for key, value in reported.items()}
    session.usage = dict(reported)
    return turn
