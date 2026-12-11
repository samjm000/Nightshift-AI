import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from nightshift import nightplan
from nightshift.cli import main, plan_the_night
from nightshift.config import Config, load, save
from nightshift.database import Database
from nightshift.errors import NightShiftError
from nightshift.providers.base import ArchitectConnection
from nightshift.providers.contract import NIGHT_SCHEMA, parse_night_plan
from nightshift.providers.mock import MockArchitect
from nightshift.supervisor import Supervisor
from nightshift.tasks import State


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


class Planner(MockArchitect):
    """Answers the night plan from the ids in the prompt, with one of each action."""

    def __init__(self, answer):
        self.answer = answer
        self.prompts = []

    def complete(self, prompt, schema, images=()):
        assert schema is NIGHT_SCHEMA
        self.prompts.append(prompt)
        data = json.loads(prompt[prompt.index("\n{") + 1:])
        return self.answer([task["id"] for task in data["tasks"]], data)


class ParsingThePlan(unittest.TestCase):
    def test_answers_that_dont_fit_keep_the_task_as_it_is(self):
        plan = parse_night_plan({"summary": "ok", "order": ["b", "zzz", "a", "b"], "tasks": [
            {"id": "a", "action": "reword", "description": "", "steps": [], "reason": "empty wording"},
            {"id": "b", "action": "reword", "description": "Better", "steps": [], "reason": "not editable"},
            {"id": "c", "action": "steps", "description": "", "steps": ["only one"], "reason": "too few"},
            {"id": "d", "action": "explode", "description": "", "steps": [], "reason": "unknown"},
            {"id": "nobody", "action": "backlog", "description": "", "steps": [], "reason": "not in queue"},
        ]}, {"a": True, "b": False, "c": True, "d": True, "e": True})
        self.assertEqual({task_id: entry["action"] for task_id, entry in plan["tasks"].items()},
                         {"a": "keep", "b": "keep", "c": "keep", "d": "keep", "e": "keep"})
        self.assertEqual(plan["order"], ["b", "a"])
        with self.assertRaises(ValueError):
            parse_night_plan(["not", "a", "plan"], {"a": True})


class NightPlan(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-qb", "main")
        git(self.repo, "config", "user.name", "NightShift Tests")
        git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "README.md").write_text("Example\n")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-qm", "Initial")
        self.home = root / "data"
        self.home.mkdir()
        self.db = Database(self.home / "queue.sqlite3")
        self.db.init()
        self.config = Config()
        self.config.project.repository = str(self.repo)
        save(self.home / "config.yaml", self.config)
        self.ids = [self.db.add(text, str(self.repo), "main").id for text in (
            "Make combat better", "Add a quest log and three quests", "Refactor everything",
            "Endings that build on the story", "Fix the typo in the title")]

    def supervisor(self, *connections):
        return Supervisor(self.db, self.config, self.home, architects=list(connections))

    @staticmethod
    def one_of_each(ids, data):
        reword, steps, architect, backlog, keep = ids
        return {"summary": "Fit the list to the model.", "order": [keep, reword, steps, architect], "tasks": [
            {"id": reword, "action": "reword", "description": "Add hit-stop and knockback in scripts/enemy.gd",
             "steps": ["Add hit-stop", "Add knockback"], "reason": "Vague for a small model."},
            {"id": steps, "action": "steps", "description": "", "steps": ["Quest log", "Three quests"],
             "reason": "Two separate changes."},
            {"id": architect, "action": "architect", "description": "", "steps": [], "reason": "Too wide."},
            {"id": backlog, "action": "backlog", "description": "", "steps": [],
             "reason": "Needs the story work, which is on another branch."},
            {"id": keep, "action": "keep", "description": "", "steps": [], "reason": "Fine as it is."},
        ]}

    def test_the_plan_is_applied_and_the_users_wording_kept(self):
        planner = Planner(self.one_of_each)
        plan = nightplan.review(self.supervisor(ArchitectConnection("planner", planner)))
        reword, steps, architect, backlog, keep = (self.db.get(task_id) for task_id in self.ids)
        self.assertEqual(plan["architect"], "planner")
        self.assertEqual(reword.description, "Add hit-stop and knockback in scripts/enemy.gd")
        self.assertEqual(reword.report["night_plan"]["original"], "Make combat better")
        self.assertEqual([step["description"] for step in reword.report["steps"]], ["Add hit-stop", "Add knockback"])
        self.assertEqual(steps.description, "Add a quest log and three quests")
        self.assertEqual(len(steps.report["steps"]), 2)
        self.assertEqual(architect.report["local_attempts"], 0)
        self.assertEqual(backlog.status, State.BACKLOG)
        self.assertEqual(keep.report["night_plan"]["action"], "keep")
        self.assertEqual([task.id for task in self.db.list(State.PENDING)], [keep.id, reword.id, steps.id, architect.id])
        # The prompt carries the model's limits, tonight's branch and the tasks, with what can change.
        data = json.loads(planner.prompts[0][planner.prompts[0].index("\n{") + 1:])
        self.assertTrue(all(task["editable"] for task in data["tasks"]))
        self.assertIn("tonight_branch", data)
        self.assertEqual(data["files"], ["README.md"])  # from tonight's starting commit
        self.assertEqual(data["branches"], {data["tonight_branch"]: "not started"})
        # Reviewed tasks aren't planned again, so a second night doesn't ask.
        self.assertIsNone(nightplan.review(self.supervisor(ArchitectConnection("planner", planner))))
        section = nightplan.handover_section(self.db.list() , "")
        self.assertIn("**Reworded:** Add hit-stop and knockback", section)
        self.assertIn("You wrote: Make combat better", section)
        self.assertIn("**Moved to the backlog:** Endings that build on the story — Needs the story work", section)
        self.assertNotIn("Fix the typo", section)

    def test_a_plan_that_cant_be_made_leaves_the_night_alone(self):
        class Broken(MockArchitect):
            def complete(self, prompt, schema, images=()):
                raise NightShiftError("signed out", "authentication")

        before = [(task.id, task.description) for task in self.db.list()]
        plan_the_night(self.home, self.db, self.supervisor(
            ArchitectConnection("first", Broken()),
            ArchitectConnection("second", MockArchitect(), reserve_reached=lambda: "at your reserve")))
        self.assertEqual([(task.id, task.description) for task in self.db.list()], before)
        log = (self.home / "overnight-runs.log").read_text()
        self.assertIn("Night plan skipped: No architect could plan the night (first: signed out; "
                      "second: at your reserve)", log)

    def test_the_next_architect_plans_when_the_first_cant(self):
        planner = Planner(self.one_of_each)
        plan_the_night(self.home, self.db, self.supervisor(
            ArchitectConnection("first", MockArchitect()),  # the mock can't take planning requests
            ArchitectConnection("second", planner)))
        log = (self.home / "overnight-runs.log").read_text()
        self.assertIn("Night plan by second: 4 tasks changed, order changed. Fit the list to the model.", log)
        self.assertIn("Given to the architect: Refactor everything", log)

    def test_plan_command_shows_without_changing_and_can_be_turned_off(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = main(["--home", str(self.home), "plan"])
        self.assertEqual(code, 1)  # the mock architect can't plan
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--home", str(self.home), "plan", "--set", "off"]), 0)
        self.assertEqual(load(self.home / "config.yaml").execution.night_plan, "off")
        self.assertTrue(all(not task.report.get("night_plan") for task in self.db.list()))


if __name__ == "__main__":
    unittest.main()
