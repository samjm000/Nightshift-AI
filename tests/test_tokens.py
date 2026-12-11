import json
import unittest
from pathlib import Path
from unittest.mock import patch

from nightshift import tokens
from nightshift.config import ArchitectSettings
from nightshift.executors.architect import codex_messages
from nightshift.metrics import architect_tokens
from nightshift.morning import token_rows
from nightshift.process import Result, Runner
from nightshift.providers.base import ArchitectRequest
from nightshift.providers.claude import ClaudeArchitect
from nightshift.providers.codex import CodexArchitect

PLAN = {"status": "implement", "summary": "Add docs", "instructions": "Write it",
        "files": ["README.md"], "steps": [], "assumptions": []}
# As Codex printed them on 11 December: a one-line prompt cost 20,880 input tokens.
CODEX_EVENTS = "\n".join(json.dumps(event) for event in (
    {"type": "thread.started"},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "Done: added the docs."}},
    {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "README.md"}]}},
    {"type": "turn.completed", "usage": {"input_tokens": 20880, "cached_input_tokens": 8320,
                                         "output_tokens": 15, "reasoning_output_tokens": 5}},
))


class Reading(unittest.TestCase):
    def test_each_tools_usage(self):
        self.assertEqual(tokens.from_codex(CODEX_EVENTS), {"input": 20880, "cached": 8320, "output": 20, "total": 20900})
        claude = json.dumps({"type": "result", "usage": {"input_tokens": 12, "cache_read_input_tokens": 9000,
                                                         "cache_creation_input_tokens": 500, "output_tokens": 300}})
        self.assertEqual(tokens.from_claude(claude), {"input": 9512, "cached": 9000, "output": 300, "total": 9812})
        self.assertEqual(tokens.from_envelope({"usage": {"promptTokenCount": 40, "candidatesTokenCount": 2}}),
                         {"input": 40, "cached": 0, "output": 2, "total": 42})
        self.assertIsNone(tokens.from_codex("no events"))
        self.assertIsNone(tokens.from_envelope({"status": "SUCCESS"}))

    def test_codex_editor_feedback_stays_readable(self):
        self.assertEqual(codex_messages(CODEX_EVENTS), "Done: added the docs.\nChanged: README.md")
        self.assertEqual(codex_messages("plain text"), "plain text")


class Recording(unittest.TestCase):
    def test_claude_and_codex_calls_report_their_tokens(self):
        runner = Runner()
        claude = ClaudeArchitect(ArchitectSettings("claude", executable="claude"), runner)
        claude.checked = True
        stream = json.dumps({"type": "result", "structured_output": PLAN,
                             "usage": {"input_tokens": 100, "output_tokens": 50}})
        with patch.object(runner, "run", return_value=Result(["claude"], 0, stream, "", False, 0)):
            claude.decide(ArchitectRequest("Add docs", 1, [], {}))
        self.assertEqual(claude.last_tokens["total"], 150)

        codex = CodexArchitect(ArchitectSettings("codex", executable="codex"), runner)
        codex.checked = True

        def run(argv, cwd, timeout, **kwargs):
            self.assertIn("--json", argv)
            Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(PLAN))
            return Result(argv, 0, CODEX_EVENTS, "", False, 0)

        with patch.object(runner, "run", side_effect=run):
            codex.decide(ArchitectRequest("Add docs", 1, [], {}))
        self.assertEqual(codex.last_tokens["total"], 20900)


class Totals(unittest.TestCase):
    def test_planning_and_writing_per_accepted_line(self):
        class Task:
            report = {
                "architect_calls": [{"tokens": {"input": 9000, "cached": 0, "output": 1000, "total": 10000}},
                                    {"tokens": None}],
                "attempts": [{"architect_tokens": {"input": 30000, "cached": 0, "output": 6000, "total": 36000}},
                             {}],
            }

        figures = architect_tokens([Task()], {"local_lines": 400, "architect_lines": 120})
        self.assertEqual(figures["premium_tokens"], 46000)
        self.assertEqual(figures["planning_tokens_per_local_line"], 25)
        self.assertEqual(figures["writing_tokens_per_architect_line"], 300)
        rows = token_rows(figures)
        self.assertEqual(rows[0], "| Architect tokens: planning and review / writing code | 10,000 / 36,000 |")
        self.assertIn("| 25 / 300 |", rows[1])
        self.assertEqual(token_rows({"architect_tokens": {}}), ["| Architect tokens | unavailable |"])


if __name__ == "__main__":
    unittest.main()
