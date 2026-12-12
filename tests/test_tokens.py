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
    {"type": "turn.completed", "usage": {"input_tokens": 20880,
                                         "input_tokens_details": {"cached_tokens": 8320, "cache_write_tokens": 1000},
                                         "output_tokens": 15, "output_tokens_details": {"reasoning_tokens": 5},
                                         "total_tokens": 20895}},
))


class Reading(unittest.TestCase):
    def test_each_tools_usage(self):
        self.assertEqual(tokens.from_codex(CODEX_EVENTS), {"input": 11560, "cached": 8320, "cache_write": 1000,
                                                             "output": 15, "reasoning": 5, "total": 20895})
        claude = json.dumps({"type": "result", "usage": {"input_tokens": 12, "cache_read_input_tokens": 9000,
                                                         "cache_creation_input_tokens": 500, "output_tokens": 300}})
        self.assertEqual(tokens.from_claude(claude), {"input": 12, "cached": 9000, "cache_write": 500,
                                                       "output": 300, "reasoning": 0, "total": 9812})
        self.assertEqual(tokens.from_envelope({"usage": {"promptTokenCount": 40, "candidatesTokenCount": 2}}),
                         {"input": 40, "cached": 0, "cache_write": 0, "output": 2, "reasoning": 0, "total": 42})
        self.assertIsNone(tokens.from_codex("no events"))
        self.assertIsNone(tokens.from_envelope({"status": "SUCCESS"}))

    def test_codex_reasoning_is_a_breakdown_and_failed_turn_usage_is_kept(self):
        events = "\n".join(json.dumps(event) for event in (
            {"type": "turn.completed", "usage": {"input_tokens": 30, "cached_input_tokens": 10,
                                                     "output_tokens": 8, "reasoning_output_tokens": 3}},
            {"type": "turn.failed", "usage": {"input_tokens": 12, "cache_write_input_tokens": 2,
                                                 "output_tokens": 4, "output_tokens_details": {"reasoning_tokens": 2}}},
        ))
        self.assertEqual(tokens.from_codex(events), {"input": 30, "cached": 10, "cache_write": 2,
                                                     "output": 12, "reasoning": 5, "total": 54})

    def test_raw_elm_responses_usage_does_not_add_reasoning_twice(self):
        usage = {"input_tokens": 25, "input_tokens_details": {"cache_write_tokens": 0, "cached_tokens": 0},
                 "output_tokens": 48, "output_tokens_details": {"reasoning_tokens": 41}, "total_tokens": 73}
        event = json.dumps({"type": "turn.completed", "usage": usage})
        self.assertEqual(tokens.from_codex(event), {"input": 25, "cached": 0, "cache_write": 0,
                                                    "output": 48, "reasoning": 41, "total": 73})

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
        self.assertEqual(codex.last_tokens["total"], 20895)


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
        self.assertEqual(figures["architect_tokens"]["total"], {
            "input": 39000, "cached": 0, "cache_write": 0, "output": 7000, "reasoning": 0, "total": 46000,
        })
        self.assertEqual(figures["planning_tokens_per_local_line"], 25)
        self.assertEqual(figures["writing_tokens_per_architect_line"], 300)
        rows = token_rows(figures)
        self.assertEqual(rows[0], "| Architect tokens: planning and review / writing code | 10,000 / 36,000 |")
        self.assertIn("| 25 / 300 |", rows[1])
        self.assertEqual(token_rows({"architect_tokens": {}}), ["| Architect tokens | unavailable |"])


if __name__ == "__main__":
    unittest.main()
