import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from nightshift.config import Config
from nightshift.database import Database
from nightshift.executors.aider import aider_message
from nightshift.executors.mock import MockExecutor
from nightshift.indentation import by_extension, repair, style
from nightshift.process import Result
from nightshift.providers.base import ArchitectConnection, Decision, Plan
from nightshift.providers.mock import MockArchitect
from nightshift.supervisor import Supervisor
from nightshift.tasks import State

GDSCRIPT = "extends Node2D\n\nfunc _ready() -> void:\n\tif visible:\n\t\tshow()\n\tset_process(true)\n"
# What a small model wrote tonight: a new function and an edit, with four spaces.
EDITED = ("extends Node2D\n\nfunc play_opening() -> void:\n    if visible:\n        print(\"opening\")\n\n"
          "func _ready() -> void:\n\tif visible:\n\t\tshow()\n\t    play_opening()\n\tset_process(true)\n")


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


class Repair(unittest.TestCase):
    def test_spaces_in_a_tab_file_become_tabs(self):
        fixed, count = repair(GDSCRIPT, EDITED)
        self.assertEqual(count, 3)
        self.assertEqual(fixed, "extends Node2D\n\nfunc play_opening() -> void:\n\tif visible:\n\t\tprint(\"opening\")\n\n"
                                "func _ready() -> void:\n\tif visible:\n\t\tshow()\n\t\tplay_opening()\n\tset_process(true)\n")
        self.assertEqual(style(fixed), "tabs")

    def test_files_that_use_spaces_or_a_mix_are_left_alone(self):
        spaced = "def main():\n    if True:\n        pass\n    return 1\n"
        self.assertEqual(repair(spaced, spaced + "    x = 2\n"), (spaced + "    x = 2\n", 0))
        mixed = "a:\n\tb\n    c\n\td\n\te\n"
        self.assertEqual(repair(mixed, mixed + "    f\n")[1], 0)
        self.assertEqual(style(mixed), "")

    def test_two_space_indents_and_alignment(self):
        fixed, count = repair(GDSCRIPT, GDSCRIPT + "func f():\n  if x:\n    y()\n  var z = [1,\n         2]\n")
        self.assertIn("func f():\n\tif x:\n\t\ty()\n\tvar z = [1,\n", fixed)
        self.assertIn("         2]", fixed)  # 9 spaces isn't a multiple of 2: alignment, kept as is

    def test_the_model_is_told_which_files_use_tabs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "main.gd").write_text(GDSCRIPT)
            (root / "tool.py").write_text("def a():\n    if b:\n        c()\n    return d\n")
            message = aider_message(root, ["main.gd", "tool.py"], "Add play_opening to main.gd")
            self.assertIn("Indent with tab characters, never spaces, in: main.gd.", message)
            self.assertNotIn("tool.py.", message.split("Indent with")[1].split("\n")[0])
            self.assertEqual(by_extension(root, ["main.gd", "tool.py"]), {".gd": "tabs", ".py": "spaces"})


class RepairDuringANight(unittest.TestCase):
    def test_an_attempt_that_writes_spaces_is_repaired_before_its_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo = root / "repo"
            repo.mkdir()
            git(repo, "init", "-qb", "main")
            git(repo, "config", "user.name", "NightShift Tests")
            git(repo, "config", "user.email", "test@example.invalid")
            (repo / "main.gd").write_text(GDSCRIPT)
            git(repo, "add", "main.gd")
            git(repo, "commit", "-qm", "Initial")
            home = root / "data"
            home.mkdir()
            db = Database(home / "queue.sqlite3")
            db.init()
            config = Config()
            config.project.repository = str(repo)
            # The project's check fails on any space-indented line, as Godot does in a tab file.
            config.validation.commands = [[sys.executable, "-c",
                "import sys; sys.exit(any(l.startswith(' ') for l in open('main.gd')))"]]

            class Planner(MockArchitect):
                def decide(self, request):
                    if request.feedback.get("outcome") == "passed":
                        return Decision("completed", "Done.")
                    return Decision("implement", "Add the opening", Plan("Add the opening", "Add it", ["main.gd"]))

            class SpacesModel(MockExecutor):
                def implement(self, plan, worktree):
                    (worktree / "main.gd").write_text(EDITED)
                    return Result(["model"], 0, "edited", "", False, 0)

            db.add("Play the opening scene", str(repo), "main")
            task = Supervisor(db, config, home, executor=SpacesModel(),
                              architects=[ArchitectConnection("planner", Planner())]).run(1)[0]
            self.assertEqual(task.status, State.COMPLETED)
            self.assertEqual(task.report["attempts"][0]["indentation_repaired"], {"main.gd": 3})
            self.assertEqual(task.attempts, 1)


if __name__ == "__main__":
    unittest.main()
