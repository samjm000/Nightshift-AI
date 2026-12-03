import contextlib
import io
import subprocess
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path

from nightshift.cli import main
from nightshift.webapp import STATIC
from nightshift.webapp.api import Api, note_title, source_label


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


class WindowBridge(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-qb", "main")
        git(self.repo, "config", "user.name", "NightShift Tests")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "Initial")
        self.home = root / "data"
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--home", str(self.home), "init"])
        self.api = Api(self.home)

    def connect(self):
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--home", str(self.home), "project", "add", str(self.repo)])

    def wait_for_run(self):
        deadline = time.monotonic() + 60
        while self.api.run_started or self.api.busy:
            self.assertLess(time.monotonic(), deadline, "run did not finish")
            time.sleep(0.05)

    def test_page_files_ship_with_the_package(self):
        for name in ("index.html", "app.css", "app.js"):
            self.assertTrue((STATIC / name).is_file(), name)

    def test_fresh_state_guides_to_connect(self):
        state = self.api.state()
        self.assertFalse(state["project"]["connected"])
        self.assertEqual(state["tasks"], [])
        self.assertIsNone(state["handover"])
        self.assertEqual(state["default_branch"], date.today().isoformat())
        self.assertFalse(self.api.add_task("Anything")["ok"])

    def test_tasks_notes_and_a_night_end_with_a_handover(self):
        self.connect()
        added = self.api.add_task("Fix the login bug")
        self.assertTrue(added["ok"], added)
        note = "# Tidy docs\n\n- [ ] Write the intro\n- [ ] Add an example\n"
        imported = self.api.add_note("tidy.md", note)
        self.assertTrue(imported["ok"], imported)
        self.assertEqual(imported["message"], "Queued “Tidy docs”.")
        state = self.api.state(imported["task_id"])
        self.assertEqual([task["title"] for task in state["tasks"]], ["Fix the login bug", "Tidy docs"])
        self.assertEqual(state["selected"]["id"], imported["task_id"])
        self.assertEqual(state["tasks"][1]["steps"], 2)

        started = self.api.start_night("Friday Night")
        self.assertTrue(started["ok"], started)
        self.assertEqual(started["message"], "Working on nightshift/friday-night.")
        self.wait_for_run()
        state = self.api.state()
        self.assertTrue(self.api.last_run["ok"], self.api.last_run)
        self.assertEqual([task["status"] for task in state["tasks"]], ["completed", "completed"])
        self.assertTrue(state["handover"]["content"].startswith("# NightShift over"))
        self.assertIn("nightshift/friday-night", state["handover"]["content"])
        self.assertEqual(git(self.repo, "rev-list", "--count", "main..nightshift/friday-night"), "2")

    def test_rejects_bad_notes(self):
        self.connect()
        self.assertFalse(self.api.add_note("photo.png", "x")["ok"])
        self.assertFalse(self.api.add_note("empty.md", "   \n")["ok"])
        self.assertFalse(self.api.add_note("big.md", "x" * 30_000)["ok"])
        self.assertFalse(self.api.start_night("!!!")["ok"])

    def test_one_command_at_a_time(self):
        self.connect()
        self.api.lock.acquire()
        self.api.busy = "Something else"
        try:
            self.assertEqual(self.api.add_task("x")["message"], "Wait for “Something else” to finish.")
        finally:
            self.api.busy = ""
            self.api.lock.release()

    def test_demo_switches_workspace_and_back(self):
        result = self.api.start_demo()
        self.assertTrue(result["ok"], result)
        state = self.api.state()
        self.assertTrue(state["demo"])
        self.assertEqual(state["project"]["name"], "Demo project")
        self.assertEqual(state["tasks"][0]["steps"], 2)
        self.assertTrue(self.api.leave_demo()["ok"])
        self.assertFalse(self.api.state()["demo"])

    def test_architect_order(self):
        self.assertTrue(self.api.save_architects([])["ok"])
        self.assertEqual([a["key"] for a in self.api.state()["architects"]], ["mock"])

    def test_labels(self):
        self.assertEqual(source_label("refs/heads/main"), "main (local)")
        self.assertEqual(source_label("refs/remotes/origin/dev"), "origin/dev")
        self.assertEqual(note_title("fix-the-thing.md", "Some text"), "fix the thing")
        self.assertEqual(note_title("x.md", "# Real title\nbody"), "Real title")


if __name__ == "__main__":
    unittest.main()
