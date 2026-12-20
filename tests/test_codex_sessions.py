import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from nightshift.config import ArchitectSettings
from nightshift.errors import NightShiftError
from nightshift.executors.architect import CodexEditor
from nightshift.process import Result, Runner
from nightshift.providers.base import ArchitectRequest, Plan
from nightshift.providers.codex import CodexArchitect
from nightshift.providers.codex_sessions import changes

PLAN = {"status": "implement", "summary": "Add a greeting", "instructions": "Write one line",
        "files": ["hello.txt"]}
THREAD = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0000"
def usage(turns):
    """Codex's report after a turn of a kept session: running totals for the whole session."""
    return json.dumps({"type": "turn.completed", "usage": {
        "input_tokens": 100 * turns, "cached_input_tokens": 80 * turns, "output_tokens": 5 * turns}})


class Sessions(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.rollout = self.home / "sessions" / "2026" / "12" / "13" / f"rollout-2026-12-13T15-00-00-{THREAD}.jsonl"
        self.rollout.parent.mkdir(parents=True)
        env = patch.dict(os.environ, {"CODEX_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.runner = Runner()
        self.calls = []

    def respond(self, argv, cwd, _timeout, **kwargs):
        self.calls.append((argv, kwargs["input_text"], cwd))
        if "--output-last-message" in argv:
            Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(PLAN))
        self.rollout.write_text("{}")
        started = json.dumps({"type": "thread.started", "thread_id": THREAD})
        turns = 1 + sum("resume" in call[0] for call in self.calls)
        return Result(argv, 0, started + "\n" + usage(turns), "", False, 0)

    def test_a_task_keeps_one_session_and_later_calls_send_only_what_changed(self):
        adapter = CodexArchitect(ArchitectSettings("codex", executable="codex"), self.runner)
        adapter.checked = True
        first = ArchitectRequest("Write a greeting", 1, ["a.py", "b.py"], {"a.py": "old a", "b.py": "b"},
                                 ledger="# Ledger\n", session="task1")
        second = replace(first, attempt=2, excerpts={"a.py": "new a", "b.py": "b"},
                         ledger="# Ledger\nAttempt 1 failed\n", feedback={"outcome": "failed"})
        with patch.object(self.runner, "run", side_effect=self.respond):
            adapter.decide(first)
            adapter.decide(second)
        (argv1, prompt1, _), (argv2, prompt2, _) = self.calls
        self.assertNotIn("--ephemeral", argv1)
        self.assertEqual(argv1[:3], ["codex", "exec", "--sandbox"])
        self.assertEqual(argv2[:4], ["codex", "exec", "resume", THREAD])
        self.assertIn('sandbox_mode="read-only"', argv2)
        self.assertIn("You are the architect", prompt1)
        self.assertNotIn("You are the architect", prompt2)
        sent = json.loads(prompt2.split("\n", 1)[1])
        self.assertEqual(sent["excerpts"], {"a.py": "new a"})
        self.assertEqual(sent["ledger_added"], "Attempt 1 failed\n")
        self.assertNotIn("files", sent)
        self.assertNotIn("task", sent)
        # The second turn's own tokens, not the session's running total.
        self.assertEqual(adapter.last_tokens["total"], 105)
        self.assertEqual(adapter.last_tokens["output"], 5)
        # The task leaves the run: the session and Codex's saved copy are gone.
        adapter.end_task("task1")
        self.assertFalse(self.rollout.exists())
        self.assertEqual(adapter.sessions.sessions, {})

    def test_other_tasks_and_unsessioned_calls_start_fresh(self):
        adapter = CodexArchitect(ArchitectSettings("codex", executable="codex"), self.runner)
        adapter.checked = True
        request = ArchitectRequest("Write a greeting", 1, [], {}, session="task1")
        with patch.object(self.runner, "run", side_effect=self.respond):
            adapter.decide(request)
            adapter.decide(replace(request, session="task2"))
            adapter.decide(replace(request, session=""))
        self.assertNotIn("resume", self.calls[1][0])
        self.assertIn("--ephemeral", self.calls[2][0])

    def test_a_session_that_cannot_resume_is_replaced_with_the_full_briefing(self):
        adapter = CodexArchitect(ArchitectSettings("codex", executable="codex"), self.runner)
        adapter.checked = True
        request = ArchitectRequest("Write a greeting", 1, ["a.py"], {"a.py": "old excerpt"}, session="task1")
        review = replace(request, step=1, excerpts={"a.py": "current excerpt"}, feedback={"outcome": "passed"})

        def flaky(argv, cwd, timeout, **kwargs):
            if "resume" in argv:
                self.calls.append((argv, kwargs["input_text"], cwd))
                return Result(argv, 1, "", "no rollout found for thread id", False, 0)
            return self.respond(argv, cwd, timeout, **kwargs)
        with patch.object(self.runner, "run", side_effect=flaky):
            adapter.decide(request)
            decision = adapter.decide(review)
        self.assertEqual(decision.plan.files, ["hello.txt"])
        self.assertIn("resume", self.calls[1][0])
        self.assertNotIn("current excerpt", self.calls[1][1])
        self.assertNotIn("resume", self.calls[2][0])
        self.assertIn("You are the architect", self.calls[2][1])
        self.assertIn("current excerpt", self.calls[2][1])

    def test_the_editing_session_resends_only_changed_files(self):
        worktree = Path(tempfile.mkdtemp())
        (worktree / "a.py").write_text("a = 1\n")
        (worktree / "b.py").write_text("b = 1\n")
        editor = CodexEditor(ArchitectSettings("codex", executable="codex"), self.runner)
        editor.planner.checked = True
        editor.session = "task1"
        plan = Plan("edit", "change a", ["a.py", "b.py"])
        with patch.object(self.runner, "run", side_effect=self.respond):
            editor.implement(plan, worktree)
            (worktree / "a.py").write_text("a = 2\n")
            editor.implement(plan, worktree)
        (argv1, prompt1, cwd1), (argv2, prompt2, _) = self.calls
        self.assertEqual(cwd1, worktree)
        self.assertEqual(argv1[argv1.index("--sandbox") + 1], "workspace-write")
        self.assertIn('sandbox_mode="workspace-write"', argv2)
        self.assertIn("b = 1", prompt1)
        self.assertIn("a = 2", prompt2)
        self.assertIn("=== b.py (unchanged since you last saw it in this session) ===", prompt2)
        self.assertNotIn("b = 1", prompt2)

    def test_changes_keeps_replaced_ledgers_whole(self):
        self.assertEqual(changes({"ledger": "one"}, {"ledger": "two"}), {"ledger": "two"})
        self.assertEqual(changes({"a": 1}, {"a": 1}), {})


if __name__ == "__main__":
    unittest.main()
