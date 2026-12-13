import contextlib
import io
import json
import sys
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
        self.assertEqual(state["default_branch"], date.today().strftime("%d-%m-%Y"))
        self.assertFalse(self.api.add_task("Anything")["ok"])

    def test_validation_can_be_edited_without_reconnecting_project(self):
        self.connect()
        self.assertTrue(self.api.set_validation("git status --short")["ok"])
        self.assertFalse(self.api.set_validation("git status && git diff")["ok"])
        self.assertEqual(self.api.state()["project"]["validation"], "git status --short")

    def test_detect_finds_and_saves_a_check_that_passes(self):
        self.connect()
        result = self.api.detect_validation()
        self.assertFalse(result["ok"])
        self.assertIn("no tests or build files", result["message"])
        (self.repo / "tool.py").write_text("print('hi')\n")
        subprocess.run(["git", "add", "tool.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "Tool"],
                       cwd=self.repo, check=True)
        result = self.api.detect_validation()
        self.assertTrue(result["ok"], result["message"])
        self.assertIn("Python syntax check", result["message"])
        self.assertIn("not wrong behaviour", result["message"])
        self.assertEqual(self.api.state()["project"]["validation"], "nightshift:python-syntax")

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
        # One commit for the single task, one for each of the note's two checklist steps.
        self.assertEqual(git(self.repo, "rev-list", "--count", "main..nightshift/friday-night"), "3")

    def test_rejects_bad_notes(self):
        self.connect()
        self.assertFalse(self.api.add_note("photo.png", "x")["ok"])
        self.assertFalse(self.api.add_note("empty.md", "   \n")["ok"])
        self.assertFalse(self.api.add_note("big.md", "x" * 30_000)["ok"])
        self.assertFalse(self.api.start_night("!!!")["ok"])

    def test_queued_tasks_can_be_edited_until_they_start(self):
        self.connect()
        task_id = self.api.add_task("Add a pause menu")["message"].strip()
        self.assertTrue(self.api.state("")["tasks"][0]["editable"])
        self.assertTrue(self.api.edit_task(task_id, "Add a pause menu with resume", "1. Draw the menu\n\n- Wire up resume")["ok"])
        details = self.api.task_details(task_id)
        self.assertEqual(details["description"], "Add a pause menu with resume")
        self.assertEqual(details["steps"], ["Draw the menu", "Wire up resume"])
        self.assertTrue(self.api.edit_task(task_id, "Add a pause menu", "")["ok"])
        self.assertEqual(self.api.task_details(task_id)["steps"], [])
        self.assertFalse(self.api.edit_task(task_id, "  ", "")["ok"])
        task = self.api.db.get(task_id)
        self.api.db.update(task, attempts=1)
        self.assertFalse(self.api.task_details(task_id)["editable"])
        self.assertFalse(self.api.edit_task(task_id, "Something else", "")["ok"])
        self.assertTrue(self.api.remove_task(task_id)["ok"])

    def test_waiting_tasks_can_be_reordered_and_any_idle_task_deleted(self):
        self.connect()
        ids = [self.api.add_task(title)["message"].strip() for title in ("One", "Two", "Three")]
        self.assertTrue(self.api.reorder_tasks([ids[2], ids[0], ids[1]])["ok"])
        self.assertEqual([task["title"] for task in self.api.state()["tasks"]], ["Three", "One", "Two"])
        self.assertFalse(self.api.reorder_tasks([ids[0], "nope"])["ok"])
        self.api.start_night("tue")
        self.wait_for_run()
        # Ran in the new order, and a task that ran (with its worktree) can still be deleted.
        self.assertEqual(git(self.repo, "log", "--format=%s", "-3", "nightshift/tue").splitlines(), ["Two", "One", "Three"])
        worktree = self.home / "worktrees" / ids[0]
        self.assertTrue(worktree.is_dir())
        self.assertTrue(self.api.remove_task(ids[0])["ok"])
        self.assertFalse(worktree.exists())
        self.assertEqual([task["title"] for task in self.api.state()["tasks"]], ["Three", "Two"])
        self.assertIn("One", git(self.repo, "log", "--format=%s", "nightshift/tue"))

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

    def test_elm_can_be_chosen_as_the_codex_route_and_undone(self):
        from nightshift.config import load
        from nightshift.providers.codex_settings import settings_info
        keys = [item["key"] for item in self.api.state()["available_architects"]]
        self.assertIn("elm", keys)
        self.assertTrue(self.api.set_codex_route("elm", "gpt-6.2-sol")["ok"])
        codex = load(self.home / "config.yaml").architect.for_provider("codex")
        self.assertEqual(settings_info(codex)["provider"], "elm")
        self.assertTrue(settings_info(codex)["command_auth"])
        self.assertTrue(self.api.save_architects(["codex"])["ok"])
        state = self.api.state()
        self.assertEqual(state["architects"], [{"key": "codex", "label": "OpenAI Codex (ELM · gpt-6.2-sol)"}])
        self.assertNotIn("elm", [item["key"] for item in state["available_architects"]])
        self.assertFalse(self.api.set_codex_route("elm", "bad model; rm -rf")["ok"])
        self.assertTrue(self.api.set_codex_route("plan")["ok"])
        codex = load(self.home / "config.yaml").architect.for_provider("codex")
        self.assertFalse(settings_info(codex)["custom"])
        self.assertEqual(self.api.state()["architects"][0]["label"], "OpenAI Codex")

    def test_lights_dashboard_history_and_share_card(self):
        self.connect()
        self.api.add_task("Fix the login bug")
        self.assertEqual(self.api.state()["tasks"][0]["light"], "grey")
        self.api.start_night("sat")
        self.wait_for_run()
        state = self.api.state()
        task = state["tasks"][0]
        # Committed but publishing is off: amber, never green, because GitHub doesn't have it.
        self.assertEqual((task["light"], task["light_label"]), ("amber", "Completed"))
        dashboard = state["dashboard"]
        self.assertEqual(dashboard["branch"], "nightshift/sat")
        self.assertEqual((dashboard["completed"], dashboard["outstanding"]), (1, 0))
        self.assertEqual(dashboard["latest_commit"], git(self.repo, "rev-parse", "--short=7", "nightshift/sat"))
        history = self.api.history("model")
        self.assertEqual(len(history["shifts"]), 1)
        self.assertEqual(history["compare"][0]["group"], "mock")
        card = self.api.share_card(history["shifts"][0]["id"])
        self.assertTrue(card["ok"])
        shared = json.dumps(card)
        for private in ("login bug", str(self.repo), "nightshift/sat", git(self.repo, "rev-parse", "nightshift/sat")[:7]):
            self.assertNotIn(private, shared)
        self.assertEqual(card["summary"]["completion"], "100%")
        self.assertIn("Doctors that Code", card["caption"])
        self.assertFalse(self.api.share_to("example", "text"))

    def test_readiness_from_the_window(self):
        self.connect()
        result = self.api.ready()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["ready"])
        keys = [check["key"] for check in result["checks"]]
        self.assertIn("project", keys)
        self.assertIn("architect:mock", keys)
        # Not ready: the checks still come back in full, with the fixes to offer.
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--home", str(self.home), "architect", "queue", "claude"])
        result = self.api.ready()
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["ready"])
        failing = {check["key"]: check for check in result["checks"] if check["state"] == "fail"}
        self.assertIn("validation", failing)

    def test_stop_saves_progress_and_retry_resumes(self):
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--home", str(self.home), "project", "add", str(self.repo),
                  "--test", f"{sys.executable} -c 'import time; time.sleep(20)'"])
        self.api.add_task("Slow task")
        self.assertFalse(self.api.stop_night()["ok"])
        self.api.start_night("sun")
        deadline = time.monotonic() + 30
        while self.api.state()["tasks"][0]["status"] != "validating":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.1)
        self.assertTrue(self.api.stop_night()["ok"])
        self.wait_for_run()
        self.assertEqual(self.api.last_run["message"], "Stopped. Progress is saved; Retry carries on.")
        state = self.api.state()
        self.assertEqual(state["tasks"][0]["status"], "interrupted")
        self.assertEqual(state["tasks"][0]["light"], "blocked")
        self.assertTrue(state["selected"]["can_retry"])
        self.assertIn("Stopped by you", state["handover"]["content"])
        self.assertEqual(self.api.db.shifts()[0]["status"], "stopped")

    def test_pasted_list_queues_tasks_in_order_and_ends_with_tada(self):
        self.assertIsNone(self.api.state()["finale"])
        self.connect()
        result = self.api.add_tasks("Tonight:\n1. Add a greeting\n- [ ] Fix the typo\n\n* Update docs\n")
        self.assertTrue(result["ok"], result)
        self.assertEqual([task["title"] for task in self.api.state()["tasks"] if task["status"] == "pending"],
                         ["Add a greeting", "Fix the typo", "Update docs"])
        self.assertFalse(self.api.add_tasks("\n  \n")["ok"])
        self.api.start_night("mon")
        self.wait_for_run()
        finale = self.api.state()["finale"]
        self.assertEqual((finale["done"], finale["total"]), (finale["total"], finale["total"]))
        self.assertIn("Fix the typo", [task["title"] for task in finale["tasks"]])
        self.assertFalse(finale["stopped"])

    def test_retry_settings_from_the_window(self):
        self.assertEqual(self.api.state()["retries"],
                         {"attempts": 5, "takeover": 2, "rotate": False, "night_plan": "auto",
                          "night_review": "auto"})
        self.assertTrue(self.api.set_retries(8, 0)["ok"])
        self.assertTrue(self.api.set_night_plan(False)["ok"])
        self.assertTrue(self.api.set_night_review(False)["ok"])
        self.assertEqual(self.api.state()["retries"],
                         {"attempts": 8, "takeover": 0, "rotate": False, "night_plan": "off", "night_review": "off"})
        self.assertFalse(self.api.set_retries(50, 1)["ok"])
        self.assertFalse(self.api.set_retries("x", 1)["ok"])

    def test_labels(self):
        self.assertEqual(source_label("refs/heads/main"), "main (local)")
        self.assertEqual(source_label("refs/remotes/origin/dev"), "origin/dev")
        self.assertEqual(note_title("fix-the-thing.md", "Some text"), "fix the thing")
        self.assertEqual(note_title("x.md", "# Real title\nbody"), "Real title")


if __name__ == "__main__":
    unittest.main()


class TerminalNightsAndCleanList(unittest.TestCase):
    """Nights started from the terminal, and a list that leaves earlier nights to History."""
    setUp = WindowBridge.setUp
    connect = WindowBridge.connect

    def cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--home", str(self.home), *args])
        return code, out.getvalue()

    def wait_for_detached(self):
        from nightshift.scheduler import current_night
        deadline = time.monotonic() + 60
        while current_night(self.home):
            self.assertLess(time.monotonic(), deadline, "detached run did not finish")
            time.sleep(0.1)

    def test_detached_run_shows_in_status_and_window_then_moves_to_history(self):
        self.connect()
        self.api.add_task("Fix the login bug")
        code, out = self.cli("run", "--once", "--detach", "--branch-name", "sat")
        self.assertEqual(code, 0, out)
        if "running in the background" in out:
            log = Path(out.split("Log: ")[1].splitlines()[0])
        else:
            logs = list((self.home / "logs").glob("night-*.log"))
            self.assertEqual(len(logs), 1, out)
            log = logs[0]
        self.wait_for_detached()
        self.assertIn("NightShift over", log.read_text())
        code, out = self.cli("status")
        self.assertIn("No night is running.", out)
        self.assertIn("1 done, 0 didn't finish, 0 waiting.", out)
        # Tonight's finished task stays on the list until the next night starts.
        state = self.api.state()
        self.assertFalse(state["running"])
        self.assertFalse(state["tasks"][0]["earlier"])
        history = self.api.history("model")
        self.assertEqual([task["title"] for task in history["shifts"][0]["tasks"]], ["Fix the login bug"])
        code, out = self.cli("history", "--tasks")
        self.assertIn("Fix the login bug", out)
        # The next night moves it to History; unfinished work would stay.
        time.sleep(0.01)
        self.api.add_task("Add a logout button")
        code, out = self.cli("run", "--once", "--branch-name", "sun")
        self.assertEqual(code, 0, out)
        listed = {task["title"]: task["earlier"] for task in self.api.state()["tasks"]}
        self.assertEqual(listed, {"Fix the login bug": True, "Add a logout button": False})
        code, out = self.cli("task", "list")
        self.assertNotIn("Fix the login bug", out)
        self.assertIn("1 finished on earlier nights", out)
        self.assertIn("Fix the login bug", self.cli("task", "list", "--all")[1])
        # Clear finished tidies the list straight away.
        time.sleep(0.01)
        self.assertEqual(self.cli("task", "clear")[0], 0)
        self.assertTrue(all(task["earlier"] for task in self.api.state()["tasks"]))

    def test_unfinished_tasks_stay_on_the_list(self):
        from nightshift.database import Database
        from nightshift.tasks import State
        self.connect()
        db = Database(self.home / "queue.sqlite3")
        task = db.add("Broken task", str(self.repo), "main")
        db.update(db.update(task, State.PLANNING), State.FAILED)
        time.sleep(0.01)
        self.cli("task", "clear")
        self.assertFalse(self.api.state()["tasks"][0]["earlier"])

    def test_stop_reaches_a_night_started_elsewhere(self):
        import json as json_module
        import signal
        from nightshift.scheduler import NIGHT_FILE, current_night
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: sleeper.poll() is None and sleeper.kill())
        (self.home / NIGHT_FILE).write_text(json_module.dumps(
            {"pid": sleeper.pid, "started_at": "2026-12-09T21:00:00.000+00:00", "log": ""}))
        self.assertEqual(current_night(self.home)["pid"], sleeper.pid)
        state = self.api.state()
        self.assertTrue(state["running"] and state["night_elsewhere"])
        self.assertIn("already running", self.api.start_night("sat")["message"])
        self.assertTrue(self.api.stop_night()["ok"])
        self.assertIn(sleeper.wait(10), (-signal.SIGINT, 1))
        self.assertIsNone(current_night(self.home))
        self.assertFalse(self.api.state()["running"])
        from nightshift.errors import NightShiftError
        from nightshift.scheduler import stop_night
        with self.assertRaises(NightShiftError):
            stop_night(self.home)
