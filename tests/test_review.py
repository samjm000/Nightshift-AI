import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from nightshift import review
from nightshift.cli import main
from nightshift.config import Config, save
from nightshift.database import Database
from nightshift.errors import NightShiftError
from nightshift.providers.contract import REVIEW_SCHEMA, parse_review

# Shaped like BeastBorn's checks on 9 December: one bad edit stops main.gd loading.
GODOT_PARSE = ("passed  tests/test_shop_ui.gd\n"
               "SCRIPT ERROR: Parse Error: Expected indented block after function declaration.\n"
               "          at: GDScript::reload (res://scripts/arena/main.gd:412)\n"
               "ERROR: Failed to load script \"res://scripts/arena/main.gd\" with error \"Parse error\".\n"
               "Failed: tests/test_branching_routes.gd, tests/test_campaign_e2e.gd\n")
GODOT_DUPLICATE = GODOT_PARSE.replace("Expected indented block after function declaration.",
                                      'Function "play_boss_outro_story" has the same name as a previously declared function.')
PYTHON_FAILURE = ('Traceback (most recent call last):\n  File "/work/app/shop.py", line 12, in price\n'
                  "    return total / count\nZeroDivisionError: division by zero\n")


def attempt(output="", outcome="failed", by="local", started="2026-12-09T10:00:00", **extra):
    return {"outcome": outcome, "by": by, "started_at": started, "plan": {"files": ["scripts/arena/main.gd"]},
            "executor": {"returncode": 0, "stdout": "", "stderr": "", "timed_out": False},
            "tests": [{"returncode": 1, "stdout": output, "stderr": ""}] if output else [], **extra}


class Signatures(unittest.TestCase):
    def test_parse_errors_group_by_file_whatever_the_message(self):
        self.assertEqual(review.signature(attempt(GODOT_PARSE))[0], "Parse error in main.gd")
        self.assertEqual(review.signature(attempt(GODOT_DUPLICATE))[0], "Parse error in main.gd")

    def test_other_failures(self):
        self.assertEqual(review.signature(attempt(PYTHON_FAILURE))[0], "ZeroDivisionError division by zero · shop.py")
        self.assertEqual(review.signature(attempt("Failed: tests/test_hub_zones.gd, tests/x.gd\n"))[0],
                         "Tests failed: test_hub_zones.gd")
        self.assertEqual(review.signature(attempt(outcome="no_changes"))[0], "The model changed nothing")
        timed_out = attempt()
        timed_out["executor"]["timed_out"] = True
        self.assertEqual(review.signature(timed_out)[0], "The model ran out of time")
        self.assertEqual(review.signature(attempt(outcome="passed"))[0], "")


class Task:
    def __init__(self, title, attempts):
        self.description, self.report = title, {"attempts": attempts}


class Review(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.db = Database(self.home / "queue.sqlite3")
        self.db.init()
        self.config = Config()
        self.tasks = [Task("Add the story scenes", [attempt(GODOT_PARSE), attempt(GODOT_DUPLICATE),
                                                     attempt(GODOT_PARSE, started="2026-12-08T10:00:00"),
                                                     attempt(outcome="passed")]),
                      Task("Add side quests", [attempt(PYTHON_FAILURE)])]

    def answer(self, prompt, schema, images=()):
        assert schema is REVIEW_SCHEMA
        data = json.loads(prompt[prompt.index("\n{") + 1:])
        self.sent = data
        return {"summary": "Edits to main.gd kept breaking it.", "findings": [
            {"signature": "Parse error in main.gd", "problem": "The local model writes spaces into main.gd, which uses tabs.",
             "evidence": "2 attempts: Expected indented block.", "kind": "nightshift",
             "suggestion": "Convert space indents to tabs in tab-indented files before the checks.",
             "task": "should be dropped", "confidence": "high"},
            {"signature": "made up", "problem": "main.gd is too big to edit reliably.", "evidence": "57 KB.",
             "kind": "project", "suggestion": "Split it.", "task": "Split scripts/arena/main.gd into room, combat and story parts.",
             "confidence": "medium"},
        ]}

    def connection(self):
        return [("planner", type("A", (), {"complete": lambda _, *args: self.answer(*args)})(), None)]

    def test_the_architect_reviews_repeated_failures_and_the_review_is_kept(self):
        result = review.review(self.db, self.config, self.home, self.tasks, "2026-12-09", "night-1",
                               connections=self.connection())
        # Only tonight's attempts, and only problems that cost two or more go to the architect.
        self.assertEqual([(group["signature"], group["attempts"]) for group in self.sent["failures"]],
                         [("Parse error in main.gd", 2)])
        first, second = result["findings"]
        self.assertEqual((first["kind"], first["task"], first["attempts"]), ("nightshift", "", 2))
        self.assertEqual((second["signature"], second["kind"]), ("", "project"))
        self.assertEqual(review.latest(self.db)["summary"], "Edits to main.gd kept breaking it.")
        section = review.handover_section(result)
        self.assertIn("1. **The local model writes spaces into main.gd, which uses tabs.** (2 attempts tonight)", section)
        self.assertIn("For NightShift: Convert space indents", section)
        self.assertIn("nightshift review --add 2", section)
        report = review.report(result, 1)
        self.assertIn("`Parse error in main.gd`", report)
        self.assertNotIn("Expected indented block", report)  # no excerpts of the project's output

    def test_a_problem_that_comes_back_is_reviewed_even_when_it_cost_one_attempt(self):
        one = [Task("Add side quests", [attempt(PYTHON_FAILURE)])]
        self.assertIsNone(review.review(self.db, self.config, self.home, one, "2026-12-09", "night-1",
                                        connections=self.connection()))
        result = review.review(self.db, self.config, self.home, one, "2026-12-09", "night-2",
                               connections=self.connection())
        self.assertIsNotNone(result)
        self.assertEqual(self.sent["failures"][0]["recurring"], 1)

    def test_no_architect_means_no_review_and_a_clear_reason(self):
        with self.assertRaisesRegex(NightShiftError, "planner: at your reserve"):
            review.review(self.db, self.config, self.home, self.tasks, "2026-12-09", "night-1",
                          connections=[("planner", None, lambda: "at your reserve")])

    def test_parse_review_rejects_what_it_cant_use(self):
        parsed = parse_review({"summary": "s", "findings": [{"problem": "", "suggestion": "x"},
                                                            {"problem": "p", "suggestion": "s", "kind": "odd"}]}, set())
        self.assertEqual([(item["problem"], item["kind"], item["confidence"]) for item in parsed["findings"]],
                         [("p", "setting", "low")])

    def test_review_command_adds_a_suggested_task_and_prints_a_report(self):
        save(self.home / "config.yaml", self.config)
        review.review(self.db, self.config, self.home, self.tasks, "2026-12-09", "night-1",
                      connections=self.connection())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--home", str(self.home), "review"]), 0)
            self.assertEqual(main(["--home", str(self.home), "review", "--add", "2"]), 0)
            self.assertEqual(main(["--home", str(self.home), "review", "--report", "1"]), 0)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--home", str(self.home), "review", "--add", "1"]), 1)  # no task to add
        text = out.getvalue()
        self.assertIn("What kept going wrong", review.handover_section(review.latest(self.db)))
        self.assertIn("Edits to main.gd kept breaking it.", text)
        self.assertIn("Queued", text)
        self.assertEqual(self.db.list()[0].description, "Split scripts/arena/main.gd into room, combat and story parts.")
        self.assertIn("### The local model writes spaces", text)


if __name__ == "__main__":
    unittest.main()
