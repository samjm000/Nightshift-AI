import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from nightshift.cli import main
from nightshift.config import Config, load, save
from nightshift.database import Database
from nightshift.errors import NightShiftError
from nightshift.executors.aider import AiderExecutor
from nightshift.executors.mock import MockExecutor
from nightshift.git_manager import Git, safe_path
from nightshift.inference.lmstudio import detect_loaded_model, test_model
from nightshift.process import Result, Runner, adapter_failure, redact
from nightshift.providers.antigravity import AntigravityArchitect
from nightshift.providers.base import ArchitectConnection, ArchitectRequest, Decision, Plan
from nightshift.providers.claude import ClaudeArchitect
from nightshift.providers.codex import CodexArchitect
from nightshift.providers.grok import GrokArchitect
from nightshift.providers.mock import MockArchitect
from nightshift.reporting import write_reports
from nightshift.scheduler import run_lock
from nightshift.supervisor import Supervisor
from nightshift.tasks import State


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


class Workspace(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-qb", "main")
        git(self.repo, "config", "user.name", "NightShift Tests")
        git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "README.md").write_text("Example\n")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-qm", "Initial")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.home = self.root / "data"
        self.home.mkdir()
        self.db = Database(self.home / "queue.sqlite3")
        self.db.init()
        self.config = Config()
        self.config.project.repository = str(self.repo)
        self.config.validation.commands = [[sys.executable, "-c",
            "from pathlib import Path; assert Path('nightshift-demo.txt').read_text() == 'Demo task\\n'"]]
        # No real inference server in tests: don't spend seconds probing for one.
        probe = patch("nightshift.cli.server_kind", return_value="lmstudio")
        probe.start()
        self.addCleanup(probe.stop)
        # Nor ask real Claude or Codex for their plan usage.
        usage_probe = patch("nightshift.usage.probe", return_value=None)
        usage_probe.start()
        self.addCleanup(usage_probe.stop)

    def add(self):
        return self.db.add("Demo task", str(self.repo), "main")

    def run_one(self, **kwargs):
        return Supervisor(self.db, self.config, self.home, **kwargs).run(1)[0]

    def test_task_creation_transition_and_persistence(self):
        item = self.add()
        reopened = Database(self.db.path)
        self.assertEqual(reopened.get(item.id).status, State.PENDING)
        item = reopened.update(item, State.PLANNING)
        with self.assertRaises(NightShiftError):
            reopened.update(item, State.COMPLETED)
        self.assertEqual(self.db.get(item.id).status, State.PLANNING)

    def test_restart_recovers_running_task(self):
        item = self.db.update(self.add(), State.PLANNING)
        restarted = Supervisor(Database(self.db.path), self.config, self.home)
        self.assertEqual(restarted.run(1), [])
        self.assertEqual(self.db.get(item.id).status, State.INTERRUPTED)
        save(self.home / "config.yaml", self.config)
        self.assertEqual(main(["--home", str(self.home), "task", "retry", item.id]), 0)
        self.assertEqual(self.run_one().status, State.COMPLETED)

    def test_run_excludes_concurrent_recovery(self):
        with run_lock(self.home), self.assertRaises(NightShiftError), run_lock(self.home):
            self.fail("Acquired a held lock")

    def test_mock_worktree_commit_and_reports(self):
        item = self.add()
        task = self.run_one()
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(task.attempts, 1)
        self.assertEqual(Path(task.worktree, "nightshift-demo.txt").read_text(), "Demo task\n")
        self.assertEqual(git(self.repo, "rev-parse", "main"), self.base)
        self.assertEqual(git(self.repo, "rev-parse", task.branch), task.commit_sha)
        self.assertRegex(task.branch, r"^nightshift/\d{2}-\d{2}-\d{4}$")
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", task.branch), "Demo task")
        self.assertEqual(task.report["accepted_commits"][0]["sha"], task.commit_sha)
        self.assertTrue(task.report["accepted_commits"][0]["time"])
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        out = self.home / "reports"
        self.assertIn("completed", write_reports(out, [task]).read_text())
        report = json.loads((out / f"{item.id}.json").read_text())
        self.assertEqual(report["report"]["attempts"][0]["tests"][0]["returncode"], 0)
        self.assertIn("+Demo task", report["report"]["patch"])

    def test_auto_commit_false(self):
        self.config.execution.auto_commit = False
        self.add()
        task = self.run_one()
        self.assertEqual(task.status, State.COMPLETED)
        self.assertIsNone(task.commit_sha)
        self.assertIn("nightshift-demo.txt", git(task.worktree, "diff", "--cached", "--name-only"))

    def test_plan_can_delete_a_tracked_file(self):
        class RemoveFile(MockArchitect):
            def decide(self, request):
                if request.feedback.get("outcome") == "passed":
                    return Decision("completed", "Removed")
                return Decision("implement", "Remove README", Plan("Remove README", "Delete it", ["README.md"]))

        class RemoveExecutor(MockExecutor):
            def implement(self, plan, worktree):
                (worktree / "README.md").unlink()
                return Result(["mock"], 0, "", "", False, 0)

        self.config.validation.commands = [[sys.executable, "-c",
            "from pathlib import Path; assert not Path('README.md').exists()"]]
        self.add()
        task = self.run_one(architect=RemoveFile(), executor=RemoveExecutor())
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(git(task.worktree, "ls-tree", "--name-only", "HEAD"), "")
        self.assertTrue((self.repo / "README.md").is_file())

    def test_review_outage_keeps_validated_result_for_retry(self):
        class ReviewUnavailable(MockArchitect):
            def decide(self, request):
                if request.feedback.get("outcome") == "passed":
                    raise NightShiftError("Service unavailable", "transient")
                return super().decide(request)

        self.config.execution.max_attempts = 1
        self.add()
        blocked = self.run_one(architect=ReviewUnavailable())
        self.assertEqual(blocked.status, State.BLOCKED)
        save(self.home / "config.yaml", self.config)
        self.assertEqual(main(["--home", str(self.home), "task", "retry", blocked.id]), 0)
        completed = self.run_one()
        self.assertEqual(completed.status, State.COMPLETED)
        self.assertEqual(completed.attempts, 1)

    def test_an_architect_at_its_reserve_hands_over_to_the_next(self):
        self.add()
        calls = []

        class Second(MockArchitect):
            def decide(self, request):
                calls.append("second")
                return super().decide(request)

        task = self.run_one(architects=[
            ArchitectConnection("first", MockArchitect(),
                                reserve_reached=lambda: "7% of its weekly limit is left, within your 10% reserve"),
            ArchitectConnection("second", Second()),
        ])
        self.assertEqual(task.status, State.COMPLETED)
        self.assertTrue(calls)
        self.assertEqual(task.report["handovers"][0]["reason"], "reserve")

    def test_three_architects_handover_on_low_quota_and_rate_limit(self):
        item = self.add()
        readings = iter([40.0, 4.0])
        calls = []
        db = self.db
        case = self

        class First(MockArchitect):
            def decide(self, request):
                calls.append("first")
                return super().decide(request)

        class Second(MockArchitect):
            def decide(self, request):
                calls.append("second")
                case.assertEqual(request.handovers[0]["remaining_percent"], 4.0)
                raise NightShiftError("Rate limited", "rate_limit")

        class Third(MockArchitect):
            def decide(self, request):
                calls.append("third")
                case.assertEqual(db.get(item.id).architect, "third")
                case.assertEqual([event["reason"] for event in request.handovers], ["low_quota", "rate_limit"])
                case.assertEqual(request.previous_plan.files, ["nightshift-demo.txt"])
                case.assertEqual(request.feedback["tests"][0]["returncode"], 0)
                case.assertIn("+Demo task", request.feedback["patch"])
                return super().decide(request)

        task = self.run_one(architects=[
            ArchitectConnection("first", First(), lambda: next(readings)),
            ArchitectConnection("second", Second()),
            ArchitectConnection("third", Third()),
        ])
        self.assertEqual(calls, ["first", "second", "third"])
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(task.attempts, 1)
        self.assertEqual(git(self.repo, "rev-parse", "main"), self.base)
        self.assertIn("first → second", write_reports(self.home / "reports", [task]).read_text())

    def test_garbled_reply_is_asked_again_then_handed_to_the_next_architect(self):
        self.add()
        calls = []

        class Garbled(MockArchitect):
            def decide(self, request):
                calls.append("garbled")
                self.last_tokens = {"input": 1, "cached": 0, "cache_write": 0,
                                    "output": 1, "reasoning": 0, "total": 2}
                raise NightShiftError("Antigravity returned no valid structured decision.", "protocol")

        class Once(MockArchitect):
            def __init__(self):
                super().__init__()
                self.failed = False

            def decide(self, request):
                calls.append("once")
                if not self.failed:
                    self.failed = True
                    self.last_tokens = {"input": 2, "cached": 0, "cache_write": 0,
                                        "output": 1, "reasoning": 0, "total": 3}
                    raise NightShiftError("Codex returned no valid structured decision.", "protocol")
                self.last_tokens = {"input": 3, "cached": 0, "cache_write": 0,
                                    "output": 1, "reasoning": 0, "total": 4}
                return super().decide(request)

        task = self.run_one(architects=[ArchitectConnection("agy", Garbled()), ArchitectConnection("codex", Once())])
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(calls[:4], ["garbled", "garbled", "once", "once"])
        self.assertEqual([event["reason"] for event in task.report["handovers"]], ["protocol"])
        failed_codex = [call for call in task.report["architect_calls"]
                        if call["architect"] == "codex" and call["error_kind"] == "protocol"]
        self.assertEqual(len(failed_codex), 1)
        self.assertEqual(failed_codex[0]["tokens"]["total"], 3)
        self.assertEqual([call["retry_index"] for call in task.report["architect_calls"]
                          if call["architect"] == "codex"], [0, 1, 0])

    def test_a_lone_architect_that_times_out_is_asked_once_more(self):
        self.add()
        calls = []

        class Hung(MockArchitect):
            def decide(self, request):
                calls.append("call")
                if len(calls) == 1:
                    raise NightShiftError("Codex timed out.", "timeout")
                return super().decide(request)

        task = self.run_one(architects=[ArchitectConnection("codex", Hung())])
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual([(call["error_kind"], call["retry_index"]) for call in task.report["architect_calls"]][:2],
                         [("timeout", 0), (None, 1)])

    def test_failed_architect_takeover_keeps_reported_tokens(self):
        from nightshift.supervisor import Supervisor

        class FailingEditor:
            last_tokens = None
            feedback = {}

            def implement(self, plan, worktree):
                self.last_tokens = {"input": 100, "cached": 40, "cache_write": 5,
                                    "output": 20, "reasoning": 10, "total": 125}
                raise NightShiftError("Codex timed out.", "timeout")

        self.config.execution.max_attempts = 0
        self.config.execution.architect_takeover = 1
        self.config.architect.order = ["mock"]
        item = self.add()
        with patch.object(Supervisor, "editor", return_value=FailingEditor()):
            task = self.run_one()
        attempt = task.report["attempts"][0]
        self.assertEqual(attempt["architect_tokens"]["total"], 125)
        self.assertEqual(attempt["architect_error_kind"], "timeout")

    def test_unfinished_task_goes_to_backlog_write_off_and_back_to_the_next_night(self):
        class Fails(MockArchitect):
            def decide(self, request):
                raise NightShiftError("Plan rejected", "planning")

        self.config.execution.max_attempts = 1
        save(self.home / "config.yaml", self.config)
        item = self.add()
        stopped = self.run_one(architect=Fails())
        self.assertIn(stopped.status, {State.FAILED, State.BLOCKED})
        home = ["--home", str(self.home)]
        self.assertEqual(main([*home, "task", "backlog", item.id]), 0)
        parked = self.db.get(item.id)
        self.assertEqual(parked.status, State.BACKLOG)
        self.assertNotIn("error", parked.report)
        self.assertEqual(len(parked.report["previous_runs"]), 1)
        # A night never picks up backlog or written-off work.
        self.assertEqual(Supervisor(self.db, self.config, self.home).run(5), [])
        self.assertEqual(main([*home, "task", "writeoff", item.id]), 0)
        self.assertEqual(self.db.get(item.id).status, State.WRITTEN_OFF)
        self.assertEqual(main([*home, "task", "retry", item.id]), 0)
        requeued = self.db.get(item.id)
        self.assertEqual(requeued.status, State.PENDING)
        self.assertIn("Plan rejected", requeued.report["requeued"])
        self.assertEqual(len(requeued.report["previous_runs"]), 1)
        self.assertEqual(self.run_one().status, State.COMPLETED)

    def test_local_model_utilisation_counts_the_lines_it_wrote(self):
        from nightshift.metrics import utilisation
        from nightshift.reporting import render_ledger
        self.add()
        task = self.run_one()
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(task.report["attempts"][-1]["lines"], {"added": 1, "removed": 0})
        figures = utilisation([task])
        self.assertEqual(figures["local_utilisation_percent"], 100.0)
        self.assertEqual((figures["local_lines"], figures["architect_lines"]), (1, 0))
        self.assertIn("Local model: wrote 100% of the accepted code", render_ledger(task))
        # An architect takeover is credited to the architect, and failed attempts count for no one.
        task.report["attempts"] += [
            {"step": None, "by": "architect:claude", "outcome": "passed", "lines": {"added": 2, "removed": 1}},
            {"step": None, "by": "local", "outcome": "failed", "lines": {"added": 50, "removed": 0}},
        ]
        figures = utilisation([task])
        self.assertEqual(figures["local_utilisation_percent"], 25.0)
        self.assertEqual(figures["local_pass_percent"], 50.0)
        self.assertEqual(figures["local_steps"], 0)

    def test_ledger_names_what_broke_in_each_attempt_and_why_the_task_stopped(self):
        from nightshift.reporting import render_ledger
        item = self.add()
        report = {"attempts": [
            {"number": 1, "step": None, "by": "local", "plan": {"summary": "First go"}, "outcome": "failed",
             "executor": {"duration_seconds": 60, "timed_out": False},
             "tests": [{"returncode": 1, "timed_out": False, "stderr": "",
                        "stdout": "ok tests/a.gd\nSCRIPT ERROR: Parse Error: Identifier \"x\" not declared\n"}]},
            {"number": 2, "step": None, "by": "local", "plan": {"summary": "Second go"}, "outcome": "failed",
             "executor": {"duration_seconds": 900, "timed_out": True}},
        ], "error": {"kind": "attempt_limit", "message": "Attempt limit exhausted."}}
        ledger = render_ledger(self.db.update(item, report=report))
        self.assertIn('Attempt 1 · local model · failed · 1m 0.0s · SCRIPT ERROR: Parse Error: Identifier "x"', ledger)
        self.assertIn("Attempt 2 · local model · timed out", ledger)
        self.assertIn("Stopped: out of attempts · Attempt limit exhausted.", ledger)

    def test_architects_only_writes_every_change_without_the_local_model(self):
        class NoLocalModel(MockExecutor):
            def implement(self, plan, worktree):
                raise AssertionError("The local model was used in architects-only mode.")

        self.config.execution.max_attempts = 0
        self.config.execution.architect_takeover = 2
        self.add()
        task = self.run_one(executor=NoLocalModel())
        self.assertEqual(task.status, State.COMPLETED)
        self.assertTrue(all(attempt["by"].startswith("architect:") for attempt in task.report["attempts"]))

    def test_a_failed_written_attempt_passes_to_the_next_architect_only_with_rotation_on(self):
        class Wrong(MockExecutor):
            def implement(self, plan, worktree):
                (worktree / plan.files[0]).write_text("wrong\n")
                return Result(["wrong"], 0, "", "", False, 0)

        self.config.execution.max_attempts = 0
        self.config.execution.architect_takeover = 2
        architects = lambda: [ArchitectConnection("first", MockArchitect()), ArchitectConnection("second", MockArchitect())]
        # Off by default: the first architect keeps the step.
        self.add()
        task = self.run_one(architects=architects(), editors={"first": Wrong(), "second": MockExecutor()})
        self.assertEqual([attempt["by"] for attempt in task.report["attempts"]], ["architect:first", "architect:first"])
        self.config.execution.rotate_writers = True
        self.add()
        task = self.run_one(architects=architects(), editors={"first": Wrong(), "second": MockExecutor()})
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual([attempt["by"] for attempt in task.report["attempts"]], ["architect:first", "architect:second"])

    def test_architects_only_needs_at_least_one_architect_attempt(self):
        save(self.home / "config.yaml", self.config)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["--home", str(self.home), "retries", "--attempts=0", "--takeover=0"]), 0)
        self.assertIn("Architects only", out.getvalue())
        self.assertEqual(load(self.home / "config.yaml").execution.architect_takeover, 2)

    def test_offload_splits_the_night_by_who_did_the_work(self):
        from nightshift.metrics import offload
        item = self.add()
        report = {"attempts": [
            {"step": None, "by": "local", "outcome": "failed", "started_at": "2026-12-08T01:00:00",
             "executor": {"duration_seconds": 600}},
            {"step": None, "by": "local", "outcome": "passed", "started_at": "2026-12-08T01:20:00",
             "executor": {"duration_seconds": 300}, "lines": {"added": 30, "removed": 0},
             "tests": [{"duration_seconds": 20}]},
            {"step": None, "by": "architect:codex", "outcome": "passed", "started_at": "2026-12-08T02:00:00",
             "executor": {"duration_seconds": 120}, "lines": {"added": 10, "removed": 0}},
            {"step": None, "by": "local", "outcome": "failed", "started_at": "2026-12-07T01:00:00",
             "executor": {"duration_seconds": 9999}},
        ], "architect_calls": [{"seconds": 90, "time": "2026-12-08T01:10:00"}]}
        task = self.db.update(item, report=report)
        figures = offload([task], "2026-12-08T00:00:00", "2026-12-08T06:00:00")
        self.assertEqual(figures["seconds"], {"local_kept": 300, "local_wasted": 600, "architect_planning": 90,
                                              "architect_writing": 120, "checks": 20})
        self.assertEqual(figures["local_utilisation_percent"], 75.0)
        self.assertEqual(figures["attempts"], {"local": 2, "architect": 1})

    def test_experiment_runs_each_arm_on_its_own_branch_and_scores_hidden_tests(self):
        from nightshift import experiments
        tests = self.repo / "tests"
        tests.mkdir()
        (tests / "__init__.py").write_text("")
        (tests / "test_base.py").write_text("import unittest\nclass Base(unittest.TestCase):\n"
                                            "    def test_ok(self):\n        pass\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "Tests")
        self.config.validation.commands = [[sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."]]
        self.config.architect.order = ["mock"]
        self.config.executor.provider = "mock"
        (self.root / "tasks.json").write_text(json.dumps([{"description": "Demo task"}]))
        hidden = self.root / "acceptance" / "1" / "tests"
        hidden.mkdir(parents=True)
        (hidden / "test_accept.py").write_text(
            "import unittest\nfrom pathlib import Path\nclass Accept(unittest.TestCase):\n"
            "    def test_file(self):\n        self.assertEqual(Path('nightshift-demo.txt').read_text(), 'Demo task\\n')\n")
        plan = experiments.create(self.home, self.config, "pilot", tasks_file=self.root / "tasks.json",
                                  acceptance=self.root / "acceptance", start_commit="main",
                                  arms={"local": "mock-model", "control": "none"}, repeats=2, seed=7,
                                  architect="mock", budget_minutes=30, context=8192)
        self.assertEqual(sorted(entry["id"] for entry in plan["runs"]),
                         ["control-r1", "control-r2", "local-r1", "local-r2"])
        self.assertEqual({entry["arm"] for entry in plan["runs"][:2]}, {"local", "control"})
        home = experiments.experiment_home(self.home, "pilot")
        loaded = []
        bench = lambda folder, suite: main(["--home", str(folder), "benchmark", "run", suite])
        with contextlib.redirect_stdout(io.StringIO()):
            finished = experiments.run(home, load_model=lambda model, context: loaded.append(model),
                                       benchmark=bench, say=lambda text: None)
        self.assertEqual(len(finished), 4)
        self.assertEqual(sorted(loaded), ["mock-model", "mock-model", "none", "none"])
        self.assertTrue(all(entry["score"]["tasks_passed"] == 1 for entry in finished))
        self.assertEqual(len({entry["branch"] for entry in finished}), 4)
        # The hidden test never reached a branch: it was only copied in for scoring.
        clone = Path(load(home / "config.yaml").project.repository)
        for entry in finished:
            self.assertNotIn("tests/test_accept.py", git(clone, "ls-tree", "-r", "--name-only", entry["branch"]))
        rows = experiments.export(home)
        self.assertEqual({row["arm"] for row in rows}, {"local", "control"})
        task_rows = experiments.export(home, per_task=True)
        self.assertEqual(len(task_rows), 4)
        self.assertTrue(all(row["task_index"] == 1 and row["hidden_test_passed"] is True
                            for row in task_rows))
        stored = Database(home / "queue.sqlite3").list()
        self.assertEqual({task.report["experiment_run_id"] for task in stored},
                         {entry["id"] for entry in finished})
        self.assertTrue(all(task.report["benchmark_task_index"] == 1 for task in stored))
        control = [row for row in rows if row["arm"] == "control"]
        self.assertTrue(all(row["local_share_percent"] in (None, 0.0) for row in control))
        self.assertEqual(experiments.status(home)["done"], 4)
        # A run that committed nothing is scored on the untouched snapshot, which fails the hidden test.
        untouched = experiments.score(home, experiments.read_plan(home), {"id": "empty", "branch": None}, Runner())
        self.assertEqual(untouched["tasks_passed"], 0)
        # The user's own settings are untouched.
        self.assertEqual(self.config.project.repository, str(self.repo))

    def test_waiting_task_can_be_parked_and_returned_without_a_run_record(self):
        item = self.add()
        home = ["--home", str(self.home)]
        save(self.home / "config.yaml", self.config)
        self.assertEqual(main([*home, "task", "backlog", item.id]), 0)
        self.assertEqual(main([*home, "task", "retry", item.id]), 0)
        task = self.db.get(item.id)
        self.assertEqual(task.status, State.PENDING)
        self.assertNotIn("previous_runs", task.report)
        self.assertNotIn("requeued", task.report)

    def test_configured_codex_agy_grok_queue_hands_off_validated_work(self):
        self.config.architect.order = ["codex", "agy", "grok"]
        self.add()

        def codex(_adapter, request):
            if request.feedback.get("outcome") == "passed":
                raise NightShiftError("Codex usage limit", "rate_limit")
            return MockArchitect().decide(request)

        def grok(_adapter, request):
            self.assertEqual(request.feedback["tests"][0]["returncode"], 0)
            self.assertIn("codex → agy", request.ledger)
            self.assertIn("agy → grok", request.ledger)
            return MockArchitect().decide(request)

        with (patch.object(CodexArchitect, "decide", autospec=True, side_effect=codex),
              patch.object(AntigravityArchitect, "decide", side_effect=NightShiftError("Log in", "authentication")),
              patch.object(GrokArchitect, "decide", autospec=True, side_effect=grok)):
            task = self.run_one()
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(task.architect, "grok")
        self.assertEqual(task.attempts, 1)
        self.assertEqual([event["reason"] for event in task.report["handovers"]], ["rate_limit", "authentication"])

    def requeued_on(self, branch, text="Demo task"):
        """A waiting task that belongs to an earlier night's branch, as after `task retry`."""
        task = self.db.add(text, str(self.repo), "main")
        return self.db.update(task, report={**task.report, "branch": branch})

    def test_a_task_from_a_merged_branch_moves_to_tonights(self):
        self.add()
        first = Supervisor(self.db, self.config, self.home, branch_name="Monday").run(1)[0]
        self.assertEqual(first.branch, "nightshift/monday")
        git(self.repo, "merge", "-q", "--no-ff", "-m", "Merge Monday", "nightshift/monday")  # the PR was merged
        waiting = self.requeued_on("nightshift/monday", "Second task")
        self.config.validation.commands = [[sys.executable, "-c", "pass"]]
        supervisor = Supervisor(self.db, self.config, self.home)
        task = supervisor.run(1)[0]
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(task.branch, supervisor.night_branch)
        self.assertNotEqual(task.branch, "nightshift/monday")
        self.assertEqual(task.report["moved_branch"][0]["from"], "nightshift/monday")
        # Tonight's branch starts from main, which has Monday's merged work.
        self.assertTrue(git(self.repo, "merge-base", "--is-ancestor", first.commit_sha, task.commit_sha) == "")
        self.assertEqual(waiting.id, task.id)

    def test_a_task_on_a_branch_with_unmerged_work_stays_there(self):
        self.add()
        Supervisor(self.db, self.config, self.home, branch_name="Monday").run(1)
        self.requeued_on("nightshift/monday")
        supervisor = Supervisor(self.db, self.config, self.home)
        task = supervisor.run(1)[0]
        self.assertEqual(supervisor.night_branch, "nightshift/monday")
        self.assertEqual(task.branch, "nightshift/monday")
        self.assertNotIn("moved_branch", task.report)

    def test_checklist_handover_passes_live_ledger_and_keeps_one_branch(self):
        item = self.db.add("Overnight batch", str(self.repo), "main", ["Prepare notes", "Add example"])
        self.config.execution.max_attempts = 1
        self.config.validation.commands = [[sys.executable, "-c",
            "from pathlib import Path; assert Path('nightshift-demo-1.txt').read_text().strip() == 'Prepare notes'"]]
        readings = iter([70.0, 30.0, 4.0])
        case = self

        class Successor(MockArchitect):
            def decide(self, request):
                case.assertEqual(request.step, 2)
                case.assertIn("- [x] 1. Prepare notes", request.ledger)
                case.assertIn("first → successor", request.ledger)
                case.assertEqual(request.ledger, (case.home / "ledgers" / f"{item.id}.md").read_text())
                return super().decide(request)

        task = self.run_one(architects=[
            ArchitectConnection("first", MockArchitect(), lambda: next(readings)),
            ArchitectConnection("successor", Successor()),
        ])
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(task.attempts, 2)
        self.assertEqual([step["architect"] for step in task.report["steps"]], ["first", "successor"])
        # One commit per reviewed step, so finished steps are saved even if a later one fails.
        branch = self.db.get(item.id).branch
        self.assertEqual(git(self.repo, "log", "--format=%s", f"main..{branch}").splitlines(),
                         ["Add example", "Prepare notes"])
        self.assertIn("step 2 of 2", git(self.repo, "log", "-1", "--format=%b", branch))
        self.assertEqual(task.report["steps"][0]["commit"], git(self.repo, "rev-parse", f"{branch}~1"))
        self.assertEqual(git(self.repo, "rev-parse", "main"), self.base)
        self.assertEqual(Path(task.worktree, "nightshift-demo-2.txt").read_text(), "Add example\n")
        ledger = (self.home / "ledgers" / f"{item.id}.md").read_text()
        self.assertIn("- [x] 2. Add example", ledger)
        self.assertIn(task.commit_sha, ledger)

    def test_checklist_restores_completed_step_after_interruption(self):
        class InterruptSecondStep(MockArchitect):
            def decide(self, request):
                if request.step == 2:
                    raise KeyboardInterrupt
                return super().decide(request)

        self.config.execution.max_attempts = 1
        self.config.validation.commands = []
        item = self.db.add("Batch", str(self.repo), "main", ["First", "Second"])
        with self.assertRaises(KeyboardInterrupt):
            self.run_one(architect=InterruptSecondStep())
        interrupted = self.db.get(item.id)
        self.assertEqual(interrupted.status, State.INTERRUPTED)
        self.assertEqual(interrupted.next_step, 2)
        first_completed = interrupted.report["steps"][0]["completed_at"]
        save(self.home / "config.yaml", self.config)
        self.assertEqual(main(["--home", str(self.home), "task", "retry", item.id]), 0)
        resumed = self.run_one()
        self.assertEqual(resumed.status, State.COMPLETED)
        self.assertEqual(resumed.report["steps"][0]["completed_at"], first_completed)
        self.assertEqual([attempt["step"] for attempt in resumed.report["attempts"]], [1, 2])

    def test_checklist_blocks_undeclared_changes_to_prior_step(self):
        class ChangesPriorFile(MockExecutor):
            def implement(self, plan, worktree):
                if plan.files == ["nightshift-demo-2.txt"]:
                    (worktree / "nightshift-demo-1.txt").write_text("Out of scope\n")
                return super().implement(plan, worktree)

        self.config.validation.commands = []
        self.db.add("Batch", str(self.repo), "main", ["First", "Second"])
        task = self.run_one(executor=ChangesPriorFile())
        self.assertEqual(task.status, State.BLOCKED)
        self.assertEqual(task.next_step, 2)
        self.assertIn("outside the current checklist", task.report["error"]["message"])
        # The first step was reviewed and committed before the second went wrong; it stays.
        self.assertEqual(git(self.repo, "log", "--format=%s", f"main..{task.branch}"), "First")

    def test_night_tasks_share_one_branch_in_order(self):
        self.config.validation.commands = []
        first, second = (self.db.add(name, str(self.repo), "main") for name in ("First fix", "Second fix"))
        supervisor = Supervisor(self.db, self.config, self.home, branch_name="Tonight")
        done = supervisor.run(2)
        self.assertEqual([task.status for task in done], [State.COMPLETED, State.COMPLETED])
        self.assertEqual({task.branch for task in done}, {"nightshift/tonight"})
        # The second task started from the first task's commit, so the branch has both changes.
        self.assertEqual(done[1].base_commit, done[0].commit_sha)
        self.assertEqual(git(self.repo, "rev-parse", "nightshift/tonight"), done[1].commit_sha)
        self.assertEqual(git(self.repo, "log", "--format=%s", "main..nightshift/tonight").splitlines(),
                         ["Second fix", "First fix"])
        self.assertEqual(git(self.repo, "show", "nightshift/tonight~1:nightshift-demo.txt"), "First fix")
        self.assertEqual(git(self.repo, "show", "nightshift/tonight:nightshift-demo.txt"), "Second fix")
        self.assertEqual(git(self.repo, "rev-parse", "main"), self.base)

    def test_a_failed_task_doesnt_stop_the_night(self):
        class FailsBroken(MockExecutor):
            def implement(self, plan, worktree):
                if "Broken" in plan.instructions:
                    return Result(["mock"], 9, "", "broken", False, 0)
                return super().implement(plan, worktree)

        self.config.validation.commands = []
        self.config.execution.architect_takeover = 0
        self.db.add("Good fix", str(self.repo), "main")
        self.db.add("Broken fix", str(self.repo), "main")
        self.db.add("Later fix", str(self.repo), "main")
        done = Supervisor(self.db, self.config, self.home, executor=FailsBroken()).run(3)
        self.assertEqual([task.status for task in done], [State.COMPLETED, State.FAILED, State.COMPLETED])
        # The failed task left nothing behind: the later one built on the good one.
        self.assertEqual(git(self.repo, "log", "--format=%s", f"main..{done[0].branch}").splitlines(),
                         ["Later fix", "Good fix"])

    def test_a_problem_every_task_would_hit_stops_the_night(self):
        class SignedOut(MockArchitect):
            def decide(self, request):
                raise NightShiftError("Claude Code is signed out.", "authentication")

        self.db.add("First", str(self.repo), "main")
        later = self.db.add("Second", str(self.repo), "main")
        done = Supervisor(self.db, self.config, self.home, architect=SignedOut()).run(3)
        self.assertEqual(len(done), 1)
        self.assertEqual(self.db.get(later.id).status, State.PENDING)
        from nightshift.reporting import render_handover
        handover = render_handover(done, [self.db.get(later.id)], "nightshift/x", done[0].created_at,
                                   done[0].updated_at)
        self.assertIn('stopped at "First"', handover)
        self.assertIn("Not started, because the night stopped at the task above: Second", handover)

    def test_three_failures_in_a_row_stop_the_night(self):
        class AlwaysBroken(MockExecutor):
            def implement(self, plan, worktree):
                return Result(["mock"], 9, "", "broken", False, 0)

        self.config.validation.commands = []
        self.config.execution.architect_takeover = 0
        self.config.execution.max_attempts = 1
        for name in ("One", "Two", "Three", "Four"):
            self.db.add(name, str(self.repo), "main")
        done = Supervisor(self.db, self.config, self.home, executor=AlwaysBroken()).run(4)
        self.assertEqual(len(done), 3)
        self.assertEqual(len(self.db.list(State.PENDING)), 1)

    def test_codex_takeover_sees_the_files_and_can_patch_them(self):
        from nightshift.executors.architect import CodexEditor
        runner = Runner()
        editor = CodexEditor(Config().architect.for_provider("codex"), runner)
        (self.repo / "app.py").write_text("def answer():\n    return 41\n")
        seen = {}

        def response(argv, cwd, _timeout, **kwargs):
            seen.update(argv=argv, prompt=kwargs["input_text"])
            return Result(argv, 0, "Done.", "", False, 1)

        with patch.object(runner, "run", side_effect=response):
            self.assertTrue(editor.implement(Plan("Fix", "Return 42", ["app.py", "new.py"]), self.repo).ok)
        self.assertIn("=== app.py ===\ndef answer():\n    return 41", seen["prompt"])
        self.assertIn("=== new.py (does not exist yet; create it) ===", seen["prompt"])
        # Codex 0.177 has apply_patch built in and rejects the old include_apply_patch_tool setting.
        self.assertNotIn("include_apply_patch_tool=true", seen["argv"])
        self.assertEqual(seen["argv"][seen["argv"].index("shell_tool") - 1], "--disable")

    def test_requeued_task_resumes_its_night_branch(self):
        class OfflineOnce(MockArchitect):
            calls = 0

            def decide(self, request):
                OfflineOnce.calls += 1
                if OfflineOnce.calls == 3:  # plan + review for task one, then task two's plan
                    raise NightShiftError("Usage limit", "rate_limit")
                return super().decide(request)

        self.config.validation.commands = []
        first = self.db.add("First fix", str(self.repo), "main")
        second = self.db.add("Second fix", str(self.repo), "main")
        done = Supervisor(self.db, self.config, self.home, branch_name="Monday", architect=OfflineOnce()).run(2)
        self.assertEqual([task.status for task in done], [State.COMPLETED, State.BLOCKED])
        save(self.home / "config.yaml", self.config)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--home", str(self.home), "task", "retry", second.id]), 0)
        resumed = Supervisor(self.db, self.config, self.home).run(1)[0]
        self.assertEqual(resumed.status, State.COMPLETED)
        self.assertEqual(resumed.branch, "nightshift/monday")
        self.assertEqual(resumed.base_commit, self.db.get(first.id).commit_sha)

    def test_run_ends_with_nightshift_over_handover(self):
        self.config.validation.commands = [[sys.executable, "-c", "import sys; sys.exit('tests broke')"]]
        save(self.home / "config.yaml", self.config)
        self.add()
        queued = self.db.add("Queued fix", str(self.repo), "main")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            main(["--home", str(self.home), "run", "--max-tasks", "2", "--branch-name", "Fri"])
        self.assertIn("NightShift over", output.getvalue())
        handover = (self.home / "nightshift-reports" / "handover.md").read_text()
        self.assertTrue(handover.startswith("# NightShift over"))
        self.assertIn("Branch: `nightshift/fri`", handover)
        # A task failing on its own doesn't stop the night: the next one still ran.
        self.assertIn("Result: 0 of 2 tasks completed\n", handover)
        self.assertIn("tests broke", handover)
        self.assertIn("| Demo task |", handover)
        self.assertIn("| Queued fix |", handover)
        self.assertEqual(self.db.get(queued.id).status, State.FAILED)
        self.assertEqual(len(list((self.home / "nightshift-reports" / "handovers").iterdir())), 1)

    def test_handover_reports_local_model_token_speed(self):
        class SlowModel(MockExecutor):
            def implement(self, plan, worktree):
                super().implement(plan, worktree)
                return Result(["aider"], 0, "Applied edit\nTokens: 2.4k sent, 1.2k received.\n"
                              "Tokens: 1k sent, 800 received.", "", False, 400.0)

        from nightshift.reporting import render_handover
        self.config.validation.commands = []
        self.add()
        task = self.run_one(executor=SlowModel())
        handover = render_handover([task], [], task.branch, task.created_at, task.updated_at)
        self.assertIn("| 5.0 |", handover)
        self.assertIn("2,000 tokens generated at 5.0 tokens/s (3,400 sent)", handover)
        self.assertIn("the local model was slow, 5.0 tokens/s", handover)

    def test_night_branch_moved_by_someone_else_is_not_overwritten(self):
        self.config.validation.commands = []
        real_commit = Git.commit

        def someone_pushes_first(git_manager, task, path, tree, step=None):
            git(self.repo, "branch", "-f", task.branch, self.base)
            git(self.repo, "commit", "-q", "--allow-empty", "-m", "Elsewhere")
            git(self.repo, "branch", "-f", task.branch, "HEAD")
            git(self.repo, "reset", "-q", "--hard", self.base)
            return real_commit(git_manager, task, path, tree, step)

        self.add()
        with patch.object(Git, "commit", someone_pushes_first):
            task = self.run_one()
        self.assertEqual(task.status, State.INTERRUPTED)
        self.assertIn("moved since this task started", task.report["error"]["message"])
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", task.branch), "Elsewhere")

    def test_retry_tells_the_architect_the_stop_was_dealt_with(self):
        seen = []

        class Watching(MockArchitect):
            def decide(self, request):
                seen.append(request.feedback.get("requeued"))
                return super().decide(request)

        class BrokenOnce(MockExecutor):
            calls = 0

            def implement(self, plan, worktree):
                BrokenOnce.calls += 1
                if BrokenOnce.calls == 1:
                    raise NightShiftError("aider: error: bad config", "dependency")
                return super().implement(plan, worktree)

        self.config.validation.commands = []
        item = self.add()
        first = self.run_one(architect=Watching(), executor=BrokenOnce())
        self.assertNotEqual(first.status, State.COMPLETED)
        save(self.home / "config.yaml", self.config)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--home", str(self.home), "task", "retry", item.id]), 0)
        self.assertIn("bad config", self.db.get(item.id).report["requeued"])
        seen.clear()
        done = self.run_one(architect=Watching(), executor=BrokenOnce())
        self.assertEqual(done.status, State.COMPLETED)
        self.assertIn("requeued this task", seen[0])
        self.assertNotIn("requeued", done.report)

    def test_architect_unavailable_preserves_queue(self):
        class Offline(MockArchitect):
            def decide(self, request):
                raise NightShiftError("No login", "authentication")
        item = self.add()
        following = self.add()
        result = Supervisor(self.db, self.config, self.home, architect=Offline()).run(2)
        self.assertEqual([task.id for task in result], [item.id])
        self.assertEqual(result[0].status, State.BLOCKED)
        self.assertEqual(result[0].attempts, 0)
        self.assertEqual(self.db.get(following.id).status, State.PENDING)

    def test_executor_failure_is_bounded(self):
        class Broken(MockExecutor):
            def implement(self, plan, worktree):
                return Result(["mock"], 9, "", "broken", False, 0)
        self.config.execution.architect_takeover = 0
        self.add()
        task = self.run_one(executor=Broken())
        self.assertEqual(task.status, State.FAILED)
        self.assertEqual(task.attempts, 5)
        self.assertEqual(task.report["attempts"][-1]["executor"]["returncode"], 9)
        self.assertIsNone(task.commit_sha)

    def test_test_failure_gets_bounded_repairs(self):
        self.config.validation.commands = [[sys.executable, "-c", "raise SystemExit(7)"]]
        self.add()
        task = self.run_one()
        self.assertEqual(task.status, State.FAILED)
        # Five local attempts, then two by the architect: still bounded when nothing can pass.
        self.assertEqual(task.attempts, 7)
        self.assertEqual([attempt["by"] for attempt in task.report["attempts"]],
                         ["local"] * 5 + ["architect:mock"] * 2)
        self.assertTrue(all(attempt["tests"][0]["returncode"] == 7 for attempt in task.report["attempts"]))
        self.assertEqual(git(self.repo, "branch", "--list", task.branch), "")

    def test_architect_takes_over_after_the_local_model_runs_out_of_attempts(self):
        class Broken(MockExecutor):
            def implement(self, plan, worktree):
                return Result(["aider"], 1, "", "could not apply edit", False, 0)

        class ArchitectEditor(MockExecutor):
            seen = {}

            def implement(self, plan, worktree):
                ArchitectEditor.seen = self.feedback
                return super().implement(plan, worktree)

        editor = ArchitectEditor()
        self.config.execution.max_attempts = 2
        self.config.validation.commands = []
        self.add()
        task = self.run_one(executor=Broken(), editors={"mock": editor})
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual([attempt["by"] for attempt in task.report["attempts"]],
                         ["local", "local", "architect:mock"])
        self.assertEqual(ArchitectEditor.seen["executor"]["stderr"], "could not apply edit")
        self.assertIsNotNone(task.commit_sha)
        self.assertIn("written by the architect", (self.home / "ledgers" / f"{task.id}.md").read_text())
        from nightshift.metrics import shift_metrics
        metrics = shift_metrics([task], task.created_at, task.updated_at)
        self.assertEqual(metrics["architect_takeovers"], 1)
        self.assertNotIn("autonomous", metrics["badges"])
        self.assertIn("comeback", metrics["badges"])

    def test_plan_too_big_for_the_local_model_goes_straight_to_the_architect(self):
        class SmallContext(MockExecutor):
            ran = 0

            def too_large(self, plan, worktree):
                return "The plan's files need about 40,000 tokens of context and the model has 16,384."

            def implement(self, plan, worktree):
                SmallContext.ran += 1
                return super().implement(plan, worktree)

        self.add()
        task = self.run_one(executor=SmallContext(), editors={"mock": MockExecutor()})
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(SmallContext.ran, 0)
        self.assertEqual([attempt["by"] for attempt in task.report["attempts"]], ["architect:mock"])
        self.assertIn("16,384", task.report["attempts"][0]["skipped_local"])

    def test_architect_can_split_a_big_task_into_steps(self):
        seen = []

        class Splitting(MockArchitect):
            def decide(self, request):
                seen.append((request.step, request.can_split))
                decision = super().decide(request)
                if request.can_split:
                    return Decision(decision.status, decision.summary, decision.plan,
                                    ["Add the walk map", "Use it for the player"])
                return decision

        self.config.validation.commands = []
        self.add()
        task = self.run_one(architect=Splitting())
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual([step["description"] for step in task.report["steps"]],
                         ["Add the walk map", "Use it for the player"])
        self.assertTrue(all(step.get("commit") for step in task.report["steps"]))
        self.assertTrue(all(step.get("commit_at") and isinstance(step.get("file_sizes"), dict)
                            for step in task.report["steps"]))
        self.assertEqual([attempt["step"] for attempt in task.report["attempts"]], [1, 2])
        # Only the first plan may split; steps aren't split again.
        self.assertEqual(seen[0], (None, True))
        self.assertTrue(all(not can_split for _, can_split in seen[1:]))

    def test_architect_resizes_a_big_step_after_a_passed_increment(self):
        seen = []

        class Resizing(MockArchitect):
            def decide(self, request):
                seen.append((request.step, request.can_resplit, request.feedback.get("outcome")))
                if request.feedback.get("outcome") == "passed" and request.can_resplit and not request.step:
                    return Decision("implement", "Half done; the rest is two smaller steps.", None,
                                    ["Add the walk map", "Use it for the player"])
                return super().decide(request)

        self.config.validation.commands = []
        self.add()
        task = self.run_one(architect=Resizing())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        steps = task.report["steps"]
        self.assertEqual([step["description"] for step in steps][1:], ["Add the walk map", "Use it for the player"])
        self.assertEqual(steps[0]["resized_into"], 2)
        self.assertTrue(steps[0]["resized_with_progress"] and steps[0]["commit"])
        self.assertEqual([step.get("depth", 0) for step in steps], [0, 1, 1])
        self.assertTrue(all(step.get("commit") for step in steps))
        self.assertEqual([attempt["step"] for attempt in task.report["attempts"]], [1, 2, 3])
        self.assertEqual(task.report["resizes"][0]["step"], 1)
        # Reviews may resize; first plans may not.
        self.assertFalse(seen[0][1])
        self.assertTrue(seen[1][1])

    def test_a_resize_that_repeats_the_remaining_steps_adds_none(self):
        class Repeating(MockArchitect):
            def decide(self, request):
                decision = super().decide(request)
                if request.can_split:
                    return Decision(decision.status, decision.summary, decision.plan,
                                    ["Step 1: Add the walk map", "Use it for the player", "Tidy the map code"])
                if request.feedback.get("outcome") == "passed" and request.can_resplit and request.step == 1:
                    return Decision("implement", "The rest is two smaller steps.", None,
                                    ["Use it for the player.", "Step 3: tidy the map code"])
                return decision

        self.config.validation.commands = []
        self.add()
        task = self.run_one(architect=Repeating())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        self.assertEqual(len(task.report["steps"]), 3)
        self.assertNotIn("resizes", task.report)
        self.assertTrue(all(step.get("completed_at") for step in task.report["steps"]))

    @patch("nightshift.supervisor.SAME_PLAN_RETRY", False)
    def test_architect_resizes_a_step_after_two_failed_attempts(self):
        seen = []

        class Resizing(MockArchitect):
            def decide(self, request):
                seen.append(request.can_resplit)
                if request.can_resplit and not request.step:
                    self.progress = request.feedback["step_progress"]
                    return Decision("implement", "Too big for one go.", None, ["Part one", "Part two"])
                return super().decide(request)

        class FailsWholeTask(MockExecutor):
            def implement(self, plan, worktree):
                if plan.files == ["nightshift-demo.txt"]:
                    (worktree / "nightshift-demo.txt").write_text("broken\n")
                    return Result(["mock"], 1, "", "failed", False, 0)
                return super().implement(plan, worktree)

        self.config.validation.commands = []
        self.config.execution.max_attempts, self.config.execution.architect_takeover = 3, 0
        architect = Resizing()
        self.add()
        task = self.run_one(architect=architect, executor=FailsWholeTask())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        self.assertEqual(seen[:3], [False, False, True])
        self.assertEqual(architect.progress["failed_attempts_in_a_row"], 2)
        steps = task.report["steps"]
        self.assertEqual([step["description"] for step in steps][1:], ["Part one", "Part two"])
        self.assertTrue(steps[0]["unchanged"])
        self.assertFalse(steps[0]["resized_with_progress"])
        self.assertIsNone(steps[0]["commit"])
        # The failed edit was undone rather than committed with a later step.
        tree = git(Path(task.repository), "ls-tree", "-r", "--name-only", task.commit_sha)
        self.assertNotIn("nightshift-demo.txt", tree)
        self.assertEqual([attempt["step"] for attempt in task.report["attempts"]], [1, 1, 2, 3])

    def test_resizing_after_failures_keeps_the_passed_increment(self):
        class Resizing(MockArchitect):
            def decide(self, request):
                outcome = request.feedback.get("outcome")
                if request.step:
                    return super().decide(request)
                if outcome == "passed":
                    return Decision("implement", "Good start; more to do.")
                if request.can_resplit:
                    return Decision("implement", "Too big.", None, ["Part one", "Part two"])
                return super().decide(request)

        class FailsAfterFirst(MockExecutor):
            ran = 0

            def implement(self, plan, worktree):
                if plan.files != ["nightshift-demo.txt"]:
                    return super().implement(plan, worktree)
                FailsAfterFirst.ran += 1
                if FailsAfterFirst.ran == 1:
                    (worktree / "nightshift-demo.txt").write_text("good\n")
                    return Result(["mock"], 0, "", "", False, 0)
                (worktree / "nightshift-demo.txt").write_text("broken\n")
                (worktree / "stray-new.txt").write_text("x\n")
                return Result(["mock"], 1, "", "failed", False, 0)

        self.config.validation.commands = []
        self.config.execution.max_attempts, self.config.execution.architect_takeover = 3, 0
        self.add()
        task = self.run_one(architect=Resizing(), executor=FailsAfterFirst())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        steps = task.report["steps"]
        self.assertTrue(steps[0]["resized_with_progress"])
        self.assertEqual(steps[0]["files"], ["nightshift-demo.txt"])
        repo = Path(task.repository)
        self.assertEqual(git(repo, "show", f"{steps[0]['commit']}:nightshift-demo.txt"), "good")
        self.assertNotIn("stray-new.txt", git(repo, "ls-tree", "-r", "--name-only", task.commit_sha))
        self.assertEqual([attempt["outcome"] for attempt in task.report["attempts"]],
                         ["incomplete", "failed", "failed", "passed", "passed"])

    def add_package(self):
        (self.repo / "pkg").mkdir()
        (self.repo / "pkg" / "a.py").write_text("A = 1\n")
        (self.repo / "pkg" / "b.py").write_text("B = 2\nC = 3\n")
        git(self.repo, "add", "pkg")
        git(self.repo, "commit", "-qm", "Package")

    def test_nightshift_carries_out_file_operations_before_the_writer(self):
        self.add_package()
        seen = []

        class Moving(MockArchitect):
            def decide(self, request):
                decision = super().decide(request)
                if decision.plan is None:
                    return decision
                return Decision("implement", decision.summary, Plan(
                    decision.summary, "Note the move.", ["nightshift-demo.txt"],
                    [{"action": "move", "from": "pkg", "to": "lib/pkg"},
                     {"action": "copy", "from": "README.md", "to": "docs/README.md"}]))

        class Writer(MockExecutor):
            def implement(self, plan, worktree):
                seen.append((plan.instructions, (worktree / "lib/pkg/b.py").is_file()))
                return super().implement(plan, worktree)

        self.config.validation.commands = []
        self.add()
        task = self.run_one(architect=Moving(), executor=Writer())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        files = git(Path(task.repository), "ls-tree", "-r", "--name-only", task.commit_sha).split()
        self.assertEqual(sorted(files), ["README.md", "docs/README.md", "lib/pkg/a.py", "lib/pkg/b.py",
                                         "nightshift-demo.txt"])
        instructions, in_place = seen[0]
        self.assertTrue(in_place)
        self.assertIn("moved pkg to lib/pkg", instructions)
        attempt = task.report["attempts"][-1]
        # The writer is credited only with what it wrote, not with the files NightShift moved.
        self.assertEqual(attempt["lines"]["removed"], 0)
        # Git sees the move as renames: only the copy adds lines.
        self.assertEqual(attempt["operation_lines"], {"added": 1, "removed": 0})
        self.assertEqual(attempt["plan"]["instructions"], "Note the move.")

    def test_a_plan_of_only_file_operations_needs_no_writer(self):
        self.add_package()

        class Deleting(MockArchitect):
            def decide(self, request):
                if request.feedback.get("outcome") == "passed":
                    return super().decide(request)
                return Decision("implement", "Remove the package.", Plan(
                    "Remove the package.", "Delete it.", [], [{"action": "delete", "from": "pkg", "to": ""}]))

        self.config.validation.commands = []
        self.config.execution.max_attempts, self.config.execution.architect_takeover = 0, 1
        self.add()
        task = self.run_one(architect=Deleting())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        files = git(Path(task.repository), "ls-tree", "-r", "--name-only", task.commit_sha).split()
        self.assertEqual(files, ["README.md"])
        self.assertTrue(task.report["attempts"][-1]["no_writer"])
        self.assertEqual(task.report["attempts"][-1]["lines"], {"added": 0, "removed": 0})

    def test_a_file_operation_that_cant_be_done_is_reported_to_the_next_plan(self):
        heard = []

        class Wrong(MockArchitect):
            def decide(self, request):
                if request.feedback.get("executor"):
                    heard.append(request.feedback["executor"]["stderr"])
                decision = super().decide(request)
                if decision.plan is None or heard:
                    return decision
                return Decision("implement", decision.summary, replace(
                    decision.plan, operations=[{"action": "copy", "from": "missing.py", "to": "new.py"}]))

        self.add()
        task = self.run_one(architect=Wrong())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        self.assertIn("missing.py", heard[0])
        self.assertEqual(task.report["attempts"][0]["outcome"], "failed")

    def test_the_architect_calling_a_step_done_commits_the_work_kept_on_it(self):
        class DoneOnReflection(MockArchitect):
            def decide(self, request):
                outcome = request.feedback.get("outcome")
                if outcome == "passed":
                    return Decision("implement", "Looks unfinished.")
                if outcome == "incomplete":
                    return Decision("completed", "On reflection the step is done.")
                return super().decide(request)

        self.add()
        task = self.run_one(architect=DoneOnReflection())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        self.assertEqual([attempt["outcome"] for attempt in task.report["attempts"]], ["incomplete"])
        self.assertEqual(task.report["review"], "On reflection the step is done.")
        self.assertEqual(git(Path(task.repository), "show", f"{task.commit_sha}:nightshift-demo.txt"), "Demo task")

    def test_an_architect_reads_files_in_full_from_the_worktree_only(self):
        (self.repo / "big.py").write_text("x = 1\n" * 2000)
        (self.repo / ".env").write_text("SECRET=1\n")
        git(self.repo, "add", "big.py", ".env")
        git(self.repo, "commit", "-qm", "Files")
        outside = self.root / "hidden_test.py"
        outside.write_text("assert False\n")
        asked = []

        class Reading(MockArchitect):
            def decide(self, request):
                asked.append(dict(request.files_read))
                if not request.files_read and request.feedback.get("outcome") is None:
                    return Decision("implement", "Reading first.", None,
                                    read_files=["big.py", ".env", "../hidden_test.py", "missing.py"])
                return super().decide(request)

        task = self.add()
        with patch("nightshift.supervisor.Supervisor.request", autospec=True,
                   side_effect=lambda self, task, root, number, previous, feedback, **kw: ArchitectRequest(
                       task.description, number, [], {}, previous, feedback, step=task.next_step,
                       session=f"{task.id}", **kw)):
            task = self.run_one(architect=Reading())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        read = asked[1]
        self.assertEqual(read["big.py"], "x = 1\n" * 2000)
        self.assertIn("restricted", read[".env"])
        self.assertIn("not available", read["../hidden_test.py"])
        self.assertIn("no such file", read["missing.py"])
        self.assertNotIn("assert False", json.dumps(asked))
        self.assertEqual(task.report["architect_files_read"], 4)

    def test_feedback_carries_the_errors_from_a_long_check_output(self):
        from nightshift.test_runner import error_lines
        output = ("_ ERROR collecting pathology/tests/test_a.py _\n" "ImportError while importing test module\n"
                  "E   ModuleNotFoundError: No module named 'phd_core.model_loading'\n" + "noise\n" * 3000
                  + "E   ModuleNotFoundError: No module named 'phd_core.model_loading'\n"
                  + "E   ModuleNotFoundError: No module named 'pathology.extraction.model_handler'\n"
                  + "".join(f"ERROR pathology/tests/test_{n}.py\n" for n in range(60)))
        self.assertEqual(error_lines(output), [
            "E   ModuleNotFoundError: No module named 'phd_core.model_loading'",
            "E   ModuleNotFoundError: No module named 'pathology.extraction.model_handler'"])
        attempt = {"outcome": "failed", "tests": [{"argv": ["pytest"], "returncode": 2, "stdout": output,
                                                   "stderr": "", "timed_out": False, "duration_seconds": 1}]}
        feedback = Supervisor.feedback(attempt)
        self.assertNotIn("phd_core.model_loading", feedback["tests"][0]["stdout"])
        self.assertEqual(len(feedback["tests"][0]["errors"]), 2)
        from nightshift.executors.architect import takeover_prompt
        self.assertIn("No module named 'pathology.extraction.model_handler'",
                      takeover_prompt(Plan("s", "i", ["a.py"]), feedback))

    @patch("nightshift.supervisor.SAME_PLAN_RETRY", False)
    def test_the_next_plan_hears_what_a_failed_attempt_left_in_place(self):
        seen = []

        class Wrong(MockExecutor):
            calls = 0

            def implement(self, plan, worktree):
                Wrong.calls += 1
                if Wrong.calls <= 2:  # The attempt and its own repair pass both leave it wrong.
                    (worktree / "nightshift-demo.txt").write_text("Not yet\nclose\n", encoding="utf-8")
                    return Result(["mock"], 0, "Wrote it", "", False, 0)
                return super().implement(plan, worktree)

        class Listening(MockArchitect):
            def decide(self, request):
                seen.append(request.feedback.get("standing_changes"))
                return super().decide(request)

        self.add()
        task = self.run_one(architect=Listening(), executor=Wrong())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        self.assertEqual(task.report["attempts"][0]["standing"], ["nightshift-demo.txt (+2 -0)"])
        self.assertIn(["nightshift-demo.txt (+2 -0)"], seen)
        from nightshift.providers.contract import build_prompt
        self.assertIn("standing_changes in feedback lists every file",
                      build_prompt(ArchitectRequest("t", 1, [], {}, None, {})))

    def test_a_plan_of_file_operations_alone_keeps_earlier_edits(self):
        supervisor = Supervisor(self.db, self.config, self.home)
        (self.repo / "README.md").write_text("edited by a failed attempt\n")
        base = git(self.repo, "rev-parse", "HEAD")
        operations = [{"action": "copy", "from": "README.md", "to": "docs/README.md"}]
        decision = Decision("implement", "copy", Plan("copy", "Copy the readme.", [], operations))
        supervisor.plan(decision, self.repo, Plan("edit", "Edit it.", ["README.md"]), base)
        self.assertEqual((self.repo / "README.md").read_text(), "edited by a failed attempt\n")
        decision = Decision("implement", "other", Plan("other", "Edit another.", ["other.md"]))
        supervisor.plan(decision, self.repo, Plan("edit", "Edit it.", ["README.md"]), base)
        self.assertNotEqual((self.repo / "README.md").read_text(), "edited by a failed attempt\n")

    @patch("nightshift.supervisor.SAME_PLAN_RETRY", False)
    def test_a_plan_of_file_operations_alone_runs_with_earlier_edits_standing(self):
        class Wrong(MockExecutor):
            calls = 0

            def implement(self, plan, worktree):
                Wrong.calls += 1
                if Wrong.calls == 1:
                    (worktree / "nightshift-demo.txt").write_text("Not yet\n", encoding="utf-8")
                    return Result(["mock"], 0, "Wrote it", "", False, 0)
                return super().implement(plan, worktree)

        class CopyFirst(MockArchitect):
            def decide(self, request):
                decision = super().decide(request)
                if request.attempt == 2 and decision.plan:
                    operations = [{"action": "copy", "from": "README.md", "to": "docs/README.md"}]
                    return replace(decision, plan=replace(decision.plan, files=[], operations=operations))
                return decision

        self.add()
        task = self.run_one(architect=CopyFirst(), executor=Wrong())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        self.assertIn("nightshift-demo.txt", task.report["attempts"][1]["scope"])

    def test_a_moved_file_stays_in_the_change_where_git_would_ignore_it(self):
        # Like git mv: a tracked file moved into a folder .gitignore leaves out is still tracked.
        (self.repo / ".gitignore").write_text("archive/\n", encoding="utf-8")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-qm", "Ignore archive")

        class MoveReadme(MockArchitect):
            def decide(self, request):
                decision = super().decide(request)
                if decision.plan:
                    operations = [{"action": "move", "from": "README.md", "to": "archive/README.md"}]
                    return replace(decision, plan=replace(decision.plan, operations=operations))
                return decision

        class Demo(MockExecutor):
            def implement(self, plan, worktree):
                (worktree / plan.files[0]).write_text("Demo task\n", encoding="utf-8")
                return Result(["mock"], 0, "Wrote it", "", False, 0)

        self.add()
        task = self.run_one(architect=MoveReadme(), executor=Demo())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        files = git(Path(task.repository), "ls-tree", "-r", "--name-only", task.commit_sha).split()
        self.assertIn("archive/README.md", files)
        self.assertNotIn("README.md", files)

    def test_a_local_writer_fixes_its_own_failed_checks_before_the_architect_plans_again(self):
        class FixesItself(MockExecutor):
            plans = []

            def implement(self, plan, worktree):
                FixesItself.plans.append(plan.instructions)
                text = "Demo task\n" if len(FixesItself.plans) == 2 else "Not yet\n"
                (worktree / plan.files[0]).write_text(text, encoding="utf-8")
                return Result(["mock"], 0, "Wrote it\nTokens: 100 sent, 10 received.", "", False, 2.0)

        self.add()
        task = self.run_one(executor=FixesItself())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        attempts = task.report["attempts"]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["outcome"], "passed")
        self.assertIn("the checks then failed", FixesItself.plans[1])
        self.assertIn("AssertionError", FixesItself.plans[1])
        # The pass's time and tokens are the attempt's; the replaced checks still count.
        self.assertEqual(attempts[0]["executor"]["duration_seconds"], 4.0)
        self.assertEqual(attempts[0]["tokens"], {"sent": 200, "received": 20})
        self.assertEqual(len(attempts[0]["repair"]["tests"]), 1)
        from nightshift.reporting import check_runs
        self.assertEqual(len(check_runs(attempts[0])), 2)

    def test_a_local_repair_that_still_fails_is_one_failed_attempt(self):
        class NeverRight(MockExecutor):
            calls = 0

            def implement(self, plan, worktree):
                NeverRight.calls += 1
                (worktree / plan.files[0]).write_text(f"Wrong {NeverRight.calls}\n", encoding="utf-8")
                return Result(["mock"], 0, "Wrote it", "", False, 1.0)

        self.add()
        task = self.run_one(executor=NeverRight())
        attempts = task.report["attempts"]
        self.assertEqual(attempts[0]["outcome"], "failed")
        self.assertIn("repair", attempts[0])
        self.assertEqual(NeverRight.calls, 2 * len([a for a in attempts if a.get("by") == "local"]))

    def test_a_repair_pass_that_fails_leaves_the_attempt_s_own_result(self):
        class BadPass(MockExecutor):
            calls = 0

            def implement(self, plan, worktree):
                BadPass.calls += 1
                if BadPass.calls % 2 == 0:
                    (worktree / plan.files[0]).write_text("half a fix\n", encoding="utf-8")
                    return Result(["mock"], 1, "", "The edits that worked were applied; these need another go:\nx",
                                  False, 1.0)
                (worktree / plan.files[0]).write_text("Not yet\n", encoding="utf-8")
                return Result(["mock"], 0, "Wrote it", "", False, 1.0)

        seen = []

        class Listening(MockArchitect):
            def decide(self, request):
                seen.append(request.feedback.get("repair_pass"))
                return super().decide(request)

        self.add()
        task = self.run_one(architect=Listening(), executor=BadPass())
        first = task.report["attempts"][0]
        self.assertEqual(first["outcome"], "failed")
        self.assertEqual(first["executor"]["returncode"], 0)
        self.assertFalse(first["executor"]["timed_out"])
        self.assertEqual(first["executor"]["duration_seconds"], 2.0)
        self.assertTrue(any(item and "need another go" in item for item in seen))
        # The pass's half-done edit was undone: what stands is what the checks ran on.
        self.assertTrue(first["repair"]["undone"])
        self.assertEqual(first["standing"], ["nightshift-demo.txt (+1 -0)"])

    def test_a_repair_pass_that_changes_nothing_reruns_no_checks(self):
        class SameAgain(MockExecutor):
            def implement(self, plan, worktree):
                (worktree / plan.files[0]).write_text("Not yet\n", encoding="utf-8")
                return Result(["mock"], 0, "Wrote it", "", False, 1.0)

        self.add()
        task = self.run_one(executor=SameAgain())
        first = task.report["attempts"][0]
        from nightshift.reporting import check_runs
        self.assertEqual(first["repair"]["tests"], [])
        self.assertEqual(len(check_runs(first)), 1)

    def test_edits_failed_attempts_left_standing_are_credited_to_their_writers(self):
        attempts = [
            {"step": 1, "outcome": "failed", "by": "local", "plan": {"files": ["a.py", "b.py"]},
             "own_lines": {"a.py": [40, 2], "b.py": [5, 0]}},
            {"step": 1, "outcome": "failed", "by": "local", "plan": {"files": ["a.py"]},
             "own_lines": {"a.py": [3, 1]}},
            {"step": 1, "outcome": "passed", "by": "architect:codex", "plan": {"files": ["a.py"]}},
        ]
        report = {"attempts": attempts}
        Supervisor.credit_standing(Supervisor.__new__(Supervisor), report, attempts[-1])
        # b.py was dropped by a later plan, so it was put back: its lines didn't stand.
        self.assertEqual(attempts[0]["lines"], {"added": 40, "removed": 2})
        self.assertEqual(attempts[1]["lines"], {"added": 3, "removed": 1})
        self.assertTrue(attempts[0]["standing_kept"])
        from nightshift.experiments import _accepted_lines
        attempts[-1]["lines"] = {"added": 10, "removed": 0}
        self.assertEqual(_accepted_lines(attempts), (46, 10))

    def test_a_passing_attempt_is_credited_only_with_its_own_lines(self):
        class Wrong(MockExecutor):
            calls = 0

            def implement(self, plan, worktree):
                Wrong.calls += 1
                text = "Demo task\n" if Wrong.calls > 2 else "Not yet\none\ntwo\nthree\n"
                (worktree / plan.files[0]).write_text(text, encoding="utf-8")
                return Result(["mock"], 0, "Wrote it", "", False, 0)

        self.add()
        task = self.run_one(executor=Wrong())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        first, last = task.report["attempts"][0], task.report["attempts"][-1]
        self.assertEqual(first["outcome"], "failed")
        # None of the failed attempt's four lines survived, so it is credited with none of them.
        self.assertNotIn("standing_kept", first)
        # The passing attempt replaced the four standing lines with one: that's all it wrote.
        self.assertEqual(last["lines"], {"added": 1, "removed": 4})

    def test_only_lines_that_survive_are_credited_to_a_failed_attempt(self):
        supervisor = Supervisor(self.db, self.config, self.home)
        target = self.repo / "survive.txt"

        def tree(text):
            target.write_text(text)
            git(self.repo, "add", "survive.txt")
            return git(self.repo, "write-tree")
        base, end = tree("keep\nold\n"), tree("keep\nnew one\nnew two\n")
        final = tree("keep\nnew one\nrewritten\n")
        git(self.repo, "reset", "-q")
        target.unlink()
        self.assertEqual(supervisor.surviving_lines(self.repo, base, end, final, {"survive.txt"}),
                         {"added": 1, "removed": 1})

    def test_files_past_the_reading_allowance_are_marked_to_ask_again(self):
        from nightshift import supervisor
        root = Path(tempfile.mkdtemp())
        for name in ("a.py", "b.py"):
            (root / name).write_text("x" * 50)
        with patch.object(supervisor, "READ_BUDGET", 50):
            first = Supervisor.files_for_architect(root, ["a.py", "b.py"], {})
            self.assertEqual(len(first["a.py"]), 50)
            self.assertTrue(first["b.py"].startswith("(not sent:"))
            again = Supervisor.files_for_architect(root, ["a.py", "b.py"], first)
        self.assertEqual(again, {"b.py": "x" * 50})

    def test_architects_are_told_the_checks_that_decide_each_attempt(self):
        from nightshift.providers.contract import build_prompt
        task = self.add()
        supervisor = Supervisor(self.db, self.config, self.home, architect=CodexArchitect.__new__(CodexArchitect))
        request = supervisor.request(task, self.repo, 1, None, {})
        self.assertEqual(request.checks, ["python -c from pathlib import Path; assert Path('nightshift-demo.txt')"
                                          ".read_text() == 'Demo task\\n'".replace("python", Path(sys.executable).name, 1)])
        self.assertIn("checks lists the commands", build_prompt(request))

    def test_experiment_tasks_may_be_split_but_keep_steps_they_arrive_with(self):
        seen = []

        class Splitting(MockArchitect):
            def decide(self, request):
                seen.append(request.can_split)
                decision = super().decide(request)
                if request.can_split:
                    return Decision(decision.status, decision.summary, decision.plan, ["One", "Two"])
                return decision

        self.config.validation.commands = []
        base = git(self.repo, "rev-parse", "HEAD")
        self.db.add("Pinned task", str(self.repo), "main", extra={"pinned_base": base, "benchmark": "suite"})
        task = self.run_one(architect=Splitting())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        self.assertEqual([step["description"] for step in task.report["steps"]], ["One", "Two"])
        self.assertTrue(seen[0])
        from types import SimpleNamespace
        declared = SimpleNamespace(report={"steps": [{"description": "a"}, {"description": "b"}]},
                                                        next_step=1)
        self.assertFalse(Supervisor.can_resplit(declared, progress=True))
        declared.report["split_by"] = "codex"
        self.assertTrue(Supervisor.can_resplit(declared, progress=True))

    def test_a_run_started_in_the_background_still_hears_stop(self):
        import signal
        previous = signal.getsignal(signal.SIGINT)
        try:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                main(["--help"])
            self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        finally:
            signal.signal(signal.SIGINT, previous)

    def test_resizing_without_progress_stops_a_few_levels_down(self):
        from types import SimpleNamespace
        from nightshift import supervisor as supervisor_module

        def task(depth, count=3):
            steps = [{"description": "x", "depth": depth}] + [{"description": "y"}] * (count - 1)
            return SimpleNamespace(report={"steps": steps, "split_by": "mock"}, next_step=1)
        self.assertTrue(Supervisor.can_resplit(task(1), progress=False))
        self.assertFalse(Supervisor.can_resplit(task(2), progress=False))
        self.assertTrue(Supervisor.can_resplit(task(2), progress=True))
        self.assertFalse(Supervisor.can_resplit(task(0, supervisor_module.MAX_STEPS - 1), progress=True))

    def test_a_step_the_code_already_does_is_marked_done_without_a_change(self):
        class AlreadyDone(MockArchitect):
            def decide(self, request):
                decision = super().decide(request)
                if request.can_split:
                    return Decision(decision.status, decision.summary, decision.plan,
                                    ["Add the walk map", "Show damage numbers", "Use it for the player"])
                if request.step == 2 and not request.feedback:
                    return Decision("completed", "hit_feedback.gd already shows them.", None)
                return decision

        self.config.validation.commands = []
        self.add()
        task = self.run_one(architect=AlreadyDone())
        self.assertEqual(task.status, State.COMPLETED)
        steps = task.report["steps"]
        self.assertTrue(steps[1]["unchanged"])
        self.assertIsNone(steps[1]["commit"])
        self.assertTrue(steps[0]["commit"] and steps[2]["commit"])
        self.assertEqual([attempt["step"] for attempt in task.report["attempts"]], [1, 3])

    def test_plan_too_big_for_the_local_model_is_replanned_first(self):
        class Fitting(MockArchitect):
            def decide(self, request):
                decision = super().decide(request)
                if decision.plan and request.feedback.get("outcome") != "too_large" and request.attempt == 1:
                    return Decision("implement", "Big", Plan("Big", "Everything", [*decision.plan.files, "big.gd"]))
                return decision

        class SmallContext(MockExecutor):
            ran = 0

            def too_large(self, plan, worktree):
                return "Too big." if "big.gd" in plan.files else ""

            def implement(self, plan, worktree):
                SmallContext.ran += 1
                return super().implement(plan, worktree)

        self.add()
        task = self.run_one(architect=Fitting(), executor=SmallContext())
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(SmallContext.ran, 1)
        self.assertEqual([attempt["by"] for attempt in task.report["attempts"]], ["local"])
        self.assertEqual(task.report["attempts"][0]["plan"]["files"], ["nightshift-demo.txt"])

    def test_plans_are_told_how_much_the_local_model_can_hold(self):
        from nightshift.executors.aider import file_budget
        (self.repo / "main.gd").write_text("x" * 40_000)
        (self.repo / "small.gd").write_text("x" * 100)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "Files")

        class Budgeted(MockExecutor):
            def plan_limit_bytes(self):
                return file_budget([], 49_152)

        supervisor = Supervisor(self.db, self.config, self.home, executor=Budgeted())
        budget = supervisor.local_model(self.repo, ["main.gd", "small.gd", "README.md"])
        self.assertEqual(budget["plan_files_limit_kb"], file_budget([], 49_152) // 1024)
        self.assertEqual(budget["larger_files_kb"], {"main.gd": 39})
        self.assertEqual(Supervisor(self.db, self.config, self.home).local_model(self.repo, ["main.gd"]), {})

    def test_suggests_splitting_files_too_big_for_the_local_model_and_queues_it_first(self):
        from nightshift.executors.aider import file_budget
        (self.repo / "main.gd").write_text("x" * 40_000)
        (self.repo / "small.gd").write_text("x" * 1_000)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "Files")
        self.config.executor.provider = "aider"
        self.config.executor.model = "gemma"
        save(self.home / "config.yaml", self.config)
        waiting = self.db.add("Make the game more varied", str(self.repo), "main")
        details = {"context_window": 49_152}
        with patch("nightshift.readiness.model_details", return_value=details):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(["--home", str(self.home), "task", "suggest"]), 0)
            suggestion = json.loads(output.getvalue())
            self.assertEqual([item["name"] for item in suggestion["files"]], ["main.gd"])
            self.assertEqual(len(suggestion["steps"]), 1)
            self.assertIn("Split main.gd (39 KB)", suggestion["steps"][0])
            self.assertEqual(suggestion["target_kb"], file_budget([], 49_152, 900) // 2 // 1024)
            with contextlib.redirect_stdout(io.StringIO()):
                main(["--home", str(self.home), "task", "suggest", "--add"])
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                main(["--home", str(self.home), "task", "suggest"])
            self.assertTrue(json.loads(output.getvalue())["queued"])
        queue = self.db.list(State.PENDING)
        self.assertEqual([task.description for task in queue][1:], [waiting.description])
        self.assertEqual(len(queue[0].report["steps"]), 1)
        # Nothing too big for a model with room and time: no suggestion.
        self.config.executor.timeout_seconds = 36_000
        with patch("nightshift.readiness.model_details", return_value={"context_window": 262_144}):
            from nightshift import readiness
            self.assertIsNone(readiness.split_suggestion(self.config, self.home, Runner()))

    def test_aider_is_told_which_file_is_which_and_edits_by_search_and_replace(self):
        from nightshift.executors.aider import aider_message, edit_args, shown_names
        (self.repo / "scripts" / "arena").mkdir(parents=True)
        self.assertEqual(shown_names(self.repo, ["scripts/arena/main.gd"]), {"scripts/arena/main.gd": "main.gd"})
        self.assertEqual(shown_names(self.repo, ["scripts/arena/a.gd", "scripts/b.gd"]),
                         {"scripts/arena/a.gd": "arena/a.gd", "scripts/b.gd": "b.gd"})
        self.assertEqual(shown_names(self.repo, ["scripts/a.gd", "tests/b.gd"]), {})
        message = aider_message(self.repo, ["scripts/arena/main.gd"],
                                "Edit only scripts/arena/main.gd. Keep `scripts/arena/main.gd.uid` and res://scripts/arena/main.gd.")
        self.assertIn("Edit only main.gd. Keep `scripts/arena/main.gd.uid`", message)
        self.assertIn("res://scripts/arena/main.gd", message)
        self.assertIn("Name files in your edits exactly as: main.gd.", message)
        self.assertEqual(edit_args([]), ["--edit-format", "diff"])
        self.assertEqual(edit_args(["--edit-format", "whole"]), ["--edit-format", "whole"])

    def test_an_unclear_task_gets_a_best_guess_the_user_can_check(self):
        seen = []

        class Unsure(MockArchitect):
            def decide(self, request):
                seen.append(request.feedback.get("outcome"))
                if request.attempt == 1 and request.feedback.get("outcome") is None:
                    return Decision("blocked", "Which colour should the button be?")
                decision = super().decide(request)
                if decision.status == "implement":
                    return Decision(decision.status, decision.summary, decision.plan,
                                    assumptions=["The button is the game's accent purple."])
                return decision

        self.add()
        task = self.run_one(architect=Unsure())
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(seen[:2], [None, "blocked_once"])
        self.assertEqual(task.report["assumptions"], [{"step": None, "text": "The button is the game's accent purple."}])
        from nightshift.reporting import render_handover, render_ledger, render_progress
        self.assertIn("## Assumptions made for you", render_ledger(task))
        self.assertIn("accent purple", render_handover([task], [], task.branch, task.created_at, task.updated_at))
        self.assertIn("Assumptions to check", render_progress([task], task.branch))

    def test_reports_show_what_failed_and_drop_a_repeated_step_number(self):
        from nightshift.reporting import assumption_lines, failure_excerpt
        output = ("FAILED  tests/test_enemy.gd\nGodot Engine v4.7\nPASS: loads\nFAIL: shield blocks frontal hit\n"
                  "passed  tests/test_a.gd\npassed  tests/test_b.gd\nFailed: tests/test_enemy.gd")
        excerpt = failure_excerpt(output)
        self.assertIn("FAIL: shield blocks frontal hit", excerpt)
        self.assertNotIn("passed", excerpt)
        self.assertNotIn("PASS: loads", excerpt)
        self.assertEqual(failure_excerpt("all good\nnothing to see"), "all good\nnothing to see")
        self.add()
        task = self.db.list()[0]
        task.report["assumptions"] = [{"step": 5, "text": "Step 5: Step 5: Charge on every 2nd attack."},
                                      {"step": None, "text": "Step 2 of the brief is optional."}]
        self.assertEqual(assumption_lines(task), ["- Step 5: Charge on every 2nd attack.",
                                                  "- Step 2 of the brief is optional."])

    def test_a_failed_local_go_gets_the_same_plan_again_without_an_architect_call(self):
        plans = []

        class Counting(MockArchitect):
            def decide(self, request):
                if request.feedback.get("outcome") != "passed":
                    plans.append(request.attempt)
                return super().decide(request)

        class SecondGo(MockExecutor):
            calls = 0

            def implement(self, plan, worktree):
                SecondGo.calls += 1
                text = "Demo task\n" if "didn't pass" in plan.instructions else "Not yet\n"
                (worktree / plan.files[0]).write_text(text, encoding="utf-8")
                return Result(["mock"], 0, "Wrote it", "", False, 1.0)

        self.add()
        task = self.run_one(architect=Counting(), executor=SecondGo())
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(len(plans), 1)
        second = task.report["attempts"][1]
        self.assertEqual(second["planned_by"], "same_plan")
        self.assertIn("didn't pass", second["plan"]["instructions"])
        record = Supervisor.track_record(task)
        self.assertEqual((record["plans"], record["passed_first_go"], record["passed_on_second_go"]), (1, 0, 1))

    def test_a_review_s_plan_for_what_is_left_is_carried_out_without_asking_again(self):
        from nightshift.providers.base import Plan as P
        asked = []

        class Increment(MockArchitect):
            reviews = 0

            def decide(self, request):
                asked.append(request.feedback.get("outcome"))
                if request.feedback.get("outcome") == "passed":
                    Increment.reviews += 1
                    if Increment.reviews == 1:
                        return Decision("implement", "Half done.", P("Rest", "Demo task", ["second.txt"]))
                    return Decision("completed", "Done.")
                return super().decide(request)

        self.add()
        task = self.run_one(architect=Increment())
        self.assertEqual(task.status, State.COMPLETED)
        # Plan, review (unfinished, with a plan), review: no second planning call.
        self.assertEqual(asked, [None, "passed", "passed"])
        self.assertEqual(task.report["attempts"][1]["planned_by"], "review")
        self.assertEqual(task.report["attempts"][1]["plan"]["files"], ["second.txt"])

    def test_a_review_plan_can_be_retried_after_the_writer_fails(self):
        asked = []

        class Increment(MockArchitect):
            def decide(self, request):
                asked.append(request.feedback.get("outcome"))
                if request.feedback.get("outcome") == "passed" and request.attempt == 1:
                    return Decision("implement", "Half done.", Plan("Rest", "Demo task", ["second.txt"]))
                return super().decide(request)

        class SecondGo(MockExecutor):
            def implement(self, plan, worktree):
                if plan.files == ["second.txt"] and "Could not finish" not in plan.instructions:
                    return Result(["mock"], 1, "", "Could not finish", False, 0)
                return super().implement(plan, worktree)

        self.add()
        task = self.run_one(architect=Increment(), executor=SecondGo())
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(asked, [None, "passed", "passed"])
        self.assertEqual([item.get("planned_by") for item in task.report["attempts"]],
                         [None, "review", "same_plan"])

    def test_a_writer_timeout_during_repair_goes_back_to_the_architect(self):
        class SlowRepair(MockExecutor):
            calls = 0

            def implement(self, plan, worktree):
                self.calls += 1
                if self.calls == 1:
                    (worktree / plan.files[0]).write_text("Not yet\n", encoding="utf-8")
                    return Result(["mock"], 0, "Wrote it", "", False, 1)
                if self.calls == 2:
                    return Result(["mock"], 1, "", "Repair timed out", True, 1)
                return super().implement(plan, worktree)

        self.add()
        task = self.run_one(executor=SlowRepair())
        self.assertEqual(task.status, State.COMPLETED)
        self.assertNotIn("planned_by", task.report["attempts"][1])
        self.assertEqual(len(task.report["architect_calls"]), 3)
        self.assertEqual(Supervisor.track_record(task)["timed_out"], 1)

    def test_replanning_an_invalid_review_plan_records_the_actual_source(self):
        class Increment(MockArchitect):
            def decide(self, request):
                outcome = request.feedback.get("outcome")
                if outcome == "passed" and request.attempt == 1:
                    return Decision("implement", "Half done.", Plan("Rest", "Demo task", ["../outside.txt"]))
                if outcome == "invalid_plan":
                    return Decision("implement", "Fixed path.", Plan("Rest", "Demo task", ["second.txt"]))
                return super().decide(request)

        self.add()
        task = self.run_one(architect=Increment())
        self.assertEqual(task.status, State.COMPLETED)
        second = task.report["attempts"][1]
        self.assertEqual(second["plan"]["files"], ["second.txt"])
        self.assertNotIn("planned_by", second)
        self.assertEqual(len(task.report["architect_calls"]), 4)

    def test_a_review_that_blocks_is_asked_once_more_for_its_judgement(self):
        seen = []

        class UnsureReviewer(MockArchitect):
            def decide(self, request):
                if request.feedback.get("outcome") == "passed":
                    seen.append(request.feedback.get("blocked_once"))
                    if len(seen) == 1:
                        return Decision("blocked", "I can't audit the whole repository from here.")
                    return Decision("completed", "Done.", assumptions=["No repository-wide audit was run."])
                return super().decide(request)

        self.add()
        task = self.run_one(architect=UnsureReviewer())
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(seen, [None, "I can't audit the whole repository from here."])

    def test_a_task_that_cant_be_guessed_is_still_blocked(self):
        class NeedsSecret(MockArchitect):
            def decide(self, request):
                return Decision("blocked", "This needs the payment provider's API key.")

        self.add()
        later = self.db.add("Later fix", str(self.repo), "main")
        done = Supervisor(self.db, self.config, self.home, architect=NeedsSecret()).run(2)
        self.assertEqual(done[0].status, State.BLOCKED)
        self.assertIn("API key", done[0].report["error"]["message"])
        # One task blocking doesn't hold up the next.
        self.assertEqual(done[1].id, later.id)

    def test_decisions_with_and_without_steps_parse(self):
        from nightshift.providers.contract import SCHEMA, parse_decision
        plan = {"status": "implement", "summary": "S", "instructions": "I", "files": ["a.py"]}
        self.assertEqual(parse_decision(plan).steps, [])
        self.assertEqual(parse_decision({**plan, "steps": ["One", " ", "Two"]}).steps, ["One", "Two"])
        self.assertIn("steps", SCHEMA["required"])
        self.assertIn("assumptions", SCHEMA["required"])
        self.assertEqual(parse_decision({**plan, "steps": [], "assumptions": ["Blue", ""]}).assumptions, ["Blue"])
        with self.assertRaises(ValueError):
            parse_decision({**plan, "steps": "One"})
        self.assertIn("file_operations", SCHEMA["required"])
        moved = parse_decision({**plan, "file_operations": [{"action": "move", "from": " a ", "to": "b"}]})
        self.assertEqual(moved.plan.operations, [{"action": "move", "from": "a", "to": "b"}])
        with self.assertRaises(ValueError):
            parse_decision({**plan, "file_operations": [{"action": "rename", "from": "a", "to": "b"}]})

    def test_local_model_that_changes_nothing_twice_hands_over(self):
        class Idle(MockExecutor):
            ran = 0

            def implement(self, plan, worktree):
                Idle.ran += 1
                return Result(["aider"], 0, "Please provide the content of the files.", "", False, 0)

        self.add()
        task = self.run_one(executor=Idle(), editors={"mock": MockExecutor()})
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(Idle.ran, 2)
        self.assertEqual([attempt.get("outcome") for attempt in task.report["attempts"]],
                         ["no_changes", "no_changes", "passed"])
        # Nothing to validate when nothing changed.
        self.assertNotIn("tests", task.report["attempts"][0])
        self.assertIn("changed nothing", task.report["attempts"][2]["skipped_local"])

    def test_local_model_that_times_out_twice_hands_over(self):
        class Slow(MockExecutor):
            ran = 0

            def implement(self, plan, worktree):
                Slow.ran += 1
                return Result(["aider"], -9, "", "", True, 900)

        self.add()
        task = self.run_one(executor=Slow(), editors={"mock": MockExecutor()})
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(Slow.ran, 2)
        self.assertIn("ran out of time", task.report["attempts"][2]["skipped_local"])

    def test_takeover_plan_that_blocks_gets_a_second_ask(self):
        seen = []

        class ReadOnly(MockArchitect):
            def decide(self, request):
                seen.append(request.feedback.get("outcome"))
                if request.feedback.get("takeover") and request.feedback.get("outcome") != "blocked_once":
                    return Decision("blocked", "This session has a read-only workspace.")
                return super().decide(request)

        class Broken(MockExecutor):
            def implement(self, plan, worktree):
                return Result(["aider"], 1, "", "boom", False, 0)

        self.config.execution.max_attempts = 1
        self.add()
        task = self.run_one(architect=ReadOnly(), executor=Broken(), editors={"mock": MockExecutor()})
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        self.assertIn("blocked_once", seen)

    def test_a_passing_but_unfinished_change_is_kept_and_continued(self):
        reviews = []

        class Partial(MockArchitect):
            def decide(self, request):
                if request.feedback.get("outcome") == "passed":
                    reviews.append(request.feedback.get("review"))
                    if len(reviews) == 1:
                        return Decision("failed", "The star is there but the map isn't interactive yet.")
                return super().decide(request)

        class Adding(MockExecutor):
            ran = 0

            def implement(self, plan, worktree):
                Adding.ran += 1
                (worktree / "nightshift-demo.txt").write_text("Demo task\n" * Adding.ran)
                return Result(["mock"], 0, "", "", False, 0)

        self.config.validation.commands = [[sys.executable, "-c", "import pathlib; pathlib.Path('nightshift-demo.txt').read_text()"]]
        self.add()
        task = self.run_one(architect=Partial(), executor=Adding())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        attempts = task.report["attempts"]
        self.assertEqual([attempt["outcome"] for attempt in attempts], ["incomplete", "passed"])
        self.assertIn("map isn't interactive", attempts[0]["review"])
        self.assertTrue(task.commit_sha)

    def test_passing_increments_do_not_use_up_attempts_but_are_capped(self):
        from nightshift import supervisor as supervisor_module

        def partial(unfinished):
            reviews = []

            class Partial(MockArchitect):
                def decide(self, request):
                    if request.feedback.get("outcome") == "passed":
                        reviews.append(1)
                        if len(reviews) <= unfinished:
                            return Decision("implement", f"Increment {len(reviews)} is in; more to do.")
                    return super().decide(request)
            return Partial()

        class Adding(MockExecutor):
            ran = 0

            def implement(self, plan, worktree):
                Adding.ran += 1
                (worktree / "nightshift-demo.txt").write_text("Demo task\n" * Adding.ran)
                return Result(["mock"], 0, "", "", False, 0)

        self.config.validation.commands = [[sys.executable, "-c", "import pathlib; pathlib.Path('nightshift-demo.txt').read_text()"]]
        # One attempt per round, yet four passing increments and a finish: increments start a new round.
        self.config.execution.max_attempts, self.config.execution.architect_takeover = 1, 0
        self.add()
        task = self.run_one(architect=partial(4), executor=Adding())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        self.assertEqual([attempt["outcome"] for attempt in task.report["attempts"]],
                         ["incomplete"] * 4 + ["passed"])
        # A step that never finishes stops at the cap, the same in every arm.
        self.add()
        with patch.object(supervisor_module, "MAX_INCREMENTS", 3):
            task = self.run_one(architect=partial(99), executor=Adding())
        self.assertNotEqual(task.status, State.COMPLETED)
        self.assertEqual(task.report["error"]["kind"], "attempt_limit")
        self.assertEqual([attempt["outcome"] for attempt in task.report["attempts"]].count("incomplete"), 3)

    def test_a_kept_increment_survives_a_plan_that_no_longer_names_its_file(self):
        class TwoFiles(MockArchitect):
            def decide(self, request):
                outcome = request.feedback.get("outcome")
                if outcome == "passed" and request.previous_plan.files == ["first.txt"]:
                    return Decision("implement", "First part is in; now the second.",
                                    Plan("second", "second", ["second.txt"]))
                if outcome == "passed":
                    return Decision("completed", "Both parts are in.")
                if outcome == "incomplete":
                    # The plan for what's left names only the new file.
                    return Decision("implement", "second", Plan("second", "second", ["second.txt"]))
                return Decision("implement", "first", Plan("first", "first", ["first.txt"]))

        class Writes(MockExecutor):
            def implement(self, plan, worktree):
                # Writes only the file the instructions name, like an editor following the plan.
                (worktree / f"{plan.instructions}.txt").write_text(plan.instructions + "\n")
                return Result(["mock"], 0, "", "", False, 0)

        self.config.validation.commands = [[sys.executable, "-c", "pass"]]
        self.add()
        task = self.run_one(architect=TwoFiles(), executor=Writes())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        committed = git(self.repo, "show", "--name-only", "--format=", task.commit_sha).split()
        self.assertEqual(sorted(committed), ["first.txt", "second.txt"])

    def test_increments_together_may_exceed_the_plan_file_limit(self):
        first = [f"a{n}.txt" for n in range(20)]
        second = [f"b{n}.txt" for n in range(20)]

        class Halves(MockArchitect):
            def decide(self, request):
                outcome = request.feedback.get("outcome")
                if outcome == "passed" and request.previous_plan.files == first:
                    return Decision("implement", "First half is in.", Plan("b", "b", second))
                if outcome == "passed":
                    return Decision("completed", "Both halves are in.")
                if outcome == "incomplete":
                    return Decision("implement", "b", Plan("b", "b", second))
                return Decision("implement", "a", Plan("a", "a", first))

        handed = []

        class Writes(MockExecutor):
            def implement(self, plan, worktree):
                handed.append(list(plan.files))
                for name in plan.files:
                    (worktree / name).write_text(name + "\n")
                return Result(["mock"], 0, "", "", False, 0)

        self.config.validation.commands = [[sys.executable, "-c", "pass"]]
        self.add()
        task = self.run_one(architect=Halves(), executor=Writes())
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        # The writer gets only what's left; the kept half stays in scope and is committed.
        self.assertEqual(handed, [first, second])
        self.assertEqual(task.report["attempts"][-1]["scope"], sorted(first + second))
        committed = git(self.repo, "show", "--name-only", "--format=", task.commit_sha).split()
        self.assertEqual(sorted(committed), sorted(first + second))

    def test_a_retried_task_continues_from_work_committed_after_it_failed(self):
        class Broken(MockExecutor):
            def implement(self, plan, worktree):
                (worktree / "nightshift-demo.txt").write_text("half done\n")
                return Result(["aider"], 1, "", "boom", False, 0)

        self.config.execution.max_attempts, self.config.execution.architect_takeover = 1, 0
        self.config.validation.commands = [[sys.executable, "-c", "pass"]]
        first = self.add()
        self.assertEqual(self.run_one(executor=Broken()).status, State.FAILED)
        later = self.db.add("Later task", str(self.repo), "main")
        done = self.run_one()
        self.assertEqual((done.id, done.status), (later.id, State.COMPLETED))
        save(self.home / "config.yaml", self.config)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--home", str(self.home), "task", "retry", first.id]), 0)
        retried = self.run_one()
        self.assertEqual((retried.id, retried.status), (first.id, State.COMPLETED), retried.report.get("error"))
        branch = retried.branch
        self.assertEqual(git(self.repo, "rev-parse", branch), retried.commit_sha)
        self.assertEqual(git(self.repo, "rev-parse", f"{retried.commit_sha}^"), done.commit_sha)

    def test_a_takeover_sees_files_as_they_were_before_the_step(self):
        class Plans(MockArchitect):
            def decide(self, request):
                decision = super().decide(request)
                if decision.status == "implement":
                    return Decision("implement", "Edit the readme", Plan("Edit", "Demo task", ["README.md"]))
                return decision

        class Damaging(MockExecutor):
            def implement(self, plan, worktree):
                (worktree / "README.md").write_text("mangled\n")
                return Result(["aider"], 0, "", "", False, 0)

        seen = {}

        class Watching(MockExecutor):
            def implement(self, plan, worktree):
                seen.update(self.feedback.get("originals", {}))
                (worktree / "README.md").write_text("Example\nDemo task\n")
                return Result(["mock"], 0, "", "", False, 0)

        self.config.execution.max_attempts = 1
        self.config.validation.commands = [[sys.executable, "-c",
                                            "from pathlib import Path; assert 'Demo' in Path('README.md').read_text()"]]
        self.add()
        task = self.run_one(architect=Plans(), executor=Damaging(), editors={"mock": Watching()})
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        self.assertEqual(seen, {"README.md": "Example\n"})
        from nightshift.executors.architect import takeover_prompt
        self.assertIn("=== README.md (original) ===\nExample", takeover_prompt(Plan("s", "i", ["README.md"]),
                                                                              {"originals": seen}))

    def test_files_the_checks_leave_behind_are_not_part_of_the_change(self):
        # Godot writes a .uid file beside each new script the first time it runs it.
        self.config.validation.commands = [[sys.executable, "-c",
                                            "import pathlib; pathlib.Path('nightshift-demo.txt.uid').write_text('uid')"]]
        self.add()
        task = self.run_one()
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        self.assertNotIn("nightshift-demo.txt.uid", git(self.repo, "ls-tree", "-r", "--name-only", task.commit_sha))

    def test_a_failed_task_can_be_retried(self):
        class Unplanned(MockArchitect):
            calls = 0

            def decide(self, request):
                Unplanned.calls += 1
                if Unplanned.calls <= 2:  # the plan, and the one re-ask after it
                    return Decision("implement", "No files", Plan("No files", "Do it", []))
                return super().decide(request)

        item = self.add()
        self.assertEqual(self.run_one(architect=Unplanned()).status, State.FAILED)
        save(self.home / "config.yaml", self.config)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--home", str(self.home), "task", "retry", item.id]), 0)
        self.assertEqual(self.run_one(architect=Unplanned()).status, State.COMPLETED)

    def test_retry_moves_the_last_run_to_history_and_starts_afresh(self):
        class Broken(MockExecutor):
            def implement(self, plan, worktree):
                return Result(["aider"], 1, "", "boom", False, 0)

        self.config.execution.max_attempts, self.config.execution.architect_takeover = 2, 0
        item = self.add()
        failed = self.run_one(executor=Broken())
        self.assertEqual(failed.status, State.FAILED)
        save(self.home / "config.yaml", self.config)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--home", str(self.home), "task", "retry", item.id]), 0)
        from nightshift.reporting import render_ledger
        retried = self.db.get(item.id)
        self.assertNotIn("error", retried.report)
        self.assertEqual(retried.run_attempts, [])
        ledger = render_ledger(retried)
        self.assertNotIn("## Latest attempt", ledger)
        self.assertIn("## Previous runs", ledger)
        self.assertIn("Run 1: failed", ledger)
        # The full number of attempts again, even though the first run used them all.
        task = self.run_one()
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        self.assertEqual([attempt["run"] for attempt in task.report["attempts"]], [0, 0, 1])

    def test_planning_only_lead_hands_the_takeover_to_an_editing_architect(self):
        class Broken(MockExecutor):
            def implement(self, plan, worktree):
                return Result(["aider"], 1, "", "nope", False, 0)

        self.config.execution.max_attempts = 1
        self.config.validation.commands = []
        self.add()
        task = self.run_one(executor=Broken(), architects=[ArchitectConnection("agy", MockArchitect()),
                                                           ArchitectConnection("claude", MockArchitect())],
                            editors={"agy": None, "claude": MockExecutor()})
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(task.architect, "agy")
        self.assertEqual([attempt["by"] for attempt in task.report["attempts"]], ["local", "architect:claude"])

    def test_takeover_needs_an_architect_that_can_edit_files(self):
        class Broken(MockExecutor):
            def implement(self, plan, worktree):
                return Result(["aider"], 1, "", "nope", False, 0)

        class PlanOnly(MockArchitect):
            pass

        self.config.execution.max_attempts = 1
        self.config.validation.commands = []
        self.add()
        task = self.run_one(executor=Broken(), architects=[ArchitectConnection("agy", PlanOnly())],
                            editors={"agy": None})
        self.assertEqual(task.status, State.FAILED)
        self.assertIn("can take over", task.report["error"]["message"])

    def test_claude_takeover_gets_file_tools_only_in_the_worktree(self):
        from nightshift.executors.architect import ClaudeEditor
        settings = Config().architect.for_provider("claude")
        runner = Runner()
        editor = ClaudeEditor(settings, runner)
        editor.feedback = {"tests": [{"argv": ["pytest"], "returncode": 1, "stdout": "1 failed", "stderr": "",
                                      "timed_out": False}]}
        response = Result(["claude"], 0, json.dumps({"is_error": False, "result": "Done."}), "", False, 3)
        with (tempfile.TemporaryDirectory() as directory, patch("nightshift.executors.architect.require_flags"),
              patch.object(runner, "run", return_value=response) as run):
            outcome = editor.implement(Plan("Fix", "Fix the parser", ["src/parse.py"]), Path(directory))
        self.assertTrue(outcome.ok)
        argv, cwd, _ = run.call_args.args
        self.assertEqual(cwd, Path(directory))
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Edit,Write")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "acceptEdits")
        prompt = run.call_args.kwargs["input_text"]
        self.assertIn("- src/parse.py", prompt)
        self.assertIn("1 failed", prompt)
        error = Result(["claude"], 0, json.dumps({"is_error": True}), "", False, 1)
        with (tempfile.TemporaryDirectory() as directory, patch("nightshift.executors.architect.require_flags"),
              patch.object(runner, "run", return_value=error)):
            self.assertFalse(editor.implement(Plan("Fix", "Fix", ["a.py"]), Path(directory)).ok)

    @patch("nightshift.supervisor.SAME_PLAN_RETRY", False)
    def test_repair_receives_failure_and_can_complete(self):
        class RepairingArchitect(MockArchitect):
            def decide(self, request):
                if request.attempt == 2 and request.feedback.get("outcome") == "failed":
                    if request.feedback["tests"][0]["returncode"] != 1:
                        raise AssertionError("Missing test failure")
                return super().decide(request)

        class RepairingExecutor(MockExecutor):
            calls = 0

            def implement(self, plan, worktree):
                self.calls += 1
                if self.calls == 1:
                    (worktree / plan.files[0]).write_text("bad\n")
                    return Result(["mock"], 0, "", "", False, 0)
                return super().implement(plan, worktree)

        self.add()
        task = self.run_one(architect=RepairingArchitect(), executor=RepairingExecutor())
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(task.attempts, 2)

    def test_a_repair_plan_that_drops_an_edited_file_puts_it_back(self):
        class Narrowing(MockArchitect):
            def decide(self, request):
                decision = super().decide(request)
                if decision.plan and request.attempt == 1:
                    decision.plan.files.append("notes.txt")
                return decision

        class FirstAttemptFails(MockExecutor):
            calls, touch = 0, False

            def implement(self, plan, worktree):
                self.calls += 1
                if self.calls == 1:
                    if self.touch:
                        (worktree / "notes.txt").write_text("draft\n")
                    return Result(["mock"], 1, "", "", False, 0)
                return super().implement(plan, worktree)

        self.add()
        self.assertEqual(self.run_one(architect=Narrowing(), executor=FirstAttemptFails()).status, State.COMPLETED)
        # A second task, building on the first, that edits notes.txt before its repair plan drops it.
        self.db.add("Second task", str(self.repo), "main")
        self.config.validation.commands = [[sys.executable, "-c", "pass"]]
        editor = FirstAttemptFails()
        editor.touch = True
        task = self.run_one(architect=Narrowing(), executor=editor)
        self.assertEqual(task.status, State.COMPLETED, task.report.get("error"))
        self.assertFalse(Path(task.worktree, "notes.txt").exists())
        self.assertNotIn("notes.txt", git(self.repo, "ls-tree", "-r", "--name-only", task.commit_sha))

    def test_recovery_detects_commit_made_before_db_write(self):
        self.add()
        real_commit = Git.commit

        def crash_after_commit(git_manager, *args):
            real_commit(git_manager, *args)
            raise KeyboardInterrupt

        with patch.object(Git, "commit", crash_after_commit), self.assertRaises(KeyboardInterrupt):
            self.run_one()
        task = self.db.list()[0]
        self.assertEqual(task.status, State.INTERRUPTED)
        branch = task.branch
        commit = git(self.repo, "rev-parse", branch)
        Supervisor(self.db, self.config, self.home).recover()
        recovered = self.db.get(task.id)
        self.assertEqual(recovered.status, State.COMPLETED)
        self.assertEqual(recovered.commit_sha, commit)
        self.assertEqual(git(self.repo, "rev-list", "--count", f"main..{branch}"), "1")

    def test_crash_after_a_step_commit_resumes_the_next_step(self):
        self.config.validation.commands = []
        self.db.add("Batch", str(self.repo), "main", ["First", "Second"])
        real_commit = Git.commit

        def crash_after_first_step(git_manager, task, path, tree, step=None):
            commit = real_commit(git_manager, task, path, tree, step)
            if step == 1:
                raise KeyboardInterrupt
            return commit

        with patch.object(Git, "commit", crash_after_first_step), self.assertRaises(KeyboardInterrupt):
            self.run_one()
        task = self.db.list()[0]
        self.assertEqual(task.status, State.INTERRUPTED)
        # The restart recognises the step's commit, then carries on with step two.
        task = self.run_one()
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(git(self.repo, "log", "--format=%s", f"main..{task.branch}").splitlines(),
                         ["Second", "First"])
        self.assertEqual(task.report["commits"], [task.report["steps"][0]["commit"], task.commit_sha])

    def test_git_ref_and_out_of_scope_guards(self):
        repo = self.repo
        class Unsafe(MockExecutor):
            def implement(self, plan, worktree):
                git(repo, "branch", "unrelated")
                git(worktree, "checkout", "-q", "unrelated")
                return super().implement(plan, worktree)
        self.add()
        task = self.run_one(executor=Unsafe())
        self.assertEqual(task.status, State.BLOCKED)
        self.assertEqual(git(self.repo, "rev-parse", "main"), self.base)
        self.assertEqual(git(self.repo, "rev-parse", "unrelated"), self.base)
        for name in ("../escape", ".git/config", "/tmp/file"):
            with self.assertRaises(NightShiftError):
                safe_path(Path(task.worktree), name)

    def test_out_of_scope_edit_is_undone(self):
        class OutOfScope(MockExecutor):
            def implement(self, plan, worktree):
                (worktree / "README.md").write_text("Unauthorized edit\n")
                (worktree / "stray.py").write_text("x = 1\n")
                return super().implement(plan, worktree)
        self.add()
        readme = (self.repo / "README.md").read_text()
        task = self.run_one(executor=OutOfScope())
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(task.report["attempts"][0]["outside_plan"], ["README.md", "stray.py"])
        committed = git(self.repo, "ls-tree", "-r", "--name-only", task.commit_sha).split()
        self.assertNotIn("stray.py", committed)
        self.assertEqual(git(self.repo, "show", f"{task.commit_sha}:README.md"), readme.strip())

    def test_giving_up_before_any_attempt_is_asked_for_again(self):
        class GivesUp(MockArchitect):
            requests = []

            def decide(self, request):
                GivesUp.requests.append(request)
                if len(GivesUp.requests) == 1:
                    return Decision("failed", "Not enough context", None)
                return super().decide(request)

        self.add()
        task = self.run_one(architect=GivesUp())
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(GivesUp.requests[1].feedback["outcome"], "blocked_once")

    def test_a_plan_naming_a_folder_is_asked_for_again(self):
        class Folder(MockArchitect):
            requests = []

            def decide(self, request):
                Folder.requests.append(request)
                if len(Folder.requests) == 1:
                    return Decision("implement", "Folder", Plan("Folder", "Do it", ["src/"]))
                return super().decide(request)

        self.add()
        task = self.run_one(architect=Folder())
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(Folder.requests[1].feedback["outcome"], "invalid_plan")

    def test_a_plan_that_breaks_the_rules_is_asked_for_again(self):
        class TooMany(MockArchitect):
            requests = []

            def decide(self, request):
                TooMany.requests.append(request)
                if len(TooMany.requests) == 1:
                    return Decision("implement", "Too many",
                                    Plan("Too many", "Do it", [f"f{n}.txt" for n in range(25)]))
                return super().decide(request)

        self.add()
        task = self.run_one(architect=TooMany())
        self.assertEqual(task.status, State.COMPLETED)
        retry = TooMany.requests[1].feedback
        self.assertEqual(retry["outcome"], "invalid_plan")
        self.assertIn("it listed 25", retry["detail"])

    def test_allowlist_is_rechecked(self):
        self.add()
        self.config.project.repository = str(self.root / "different")
        task = self.run_one()
        self.assertEqual(task.status, State.BLOCKED)
        self.assertIsNone(task.worktree)

    def test_cli_flow(self):
        home = str(self.root / "cli")
        def command(*args):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = main(["--home", home, *args])
            self.assertEqual(code, 0)
            return output.getvalue().strip()
        command("init")
        command("project", "add", str(self.repo))
        self.assertEqual(command("architect", "queue", "mock", "claude"), "mock → claude")
        self.assertEqual(command("architect", "queue"), "mock → claude")
        command("architect", "queue", "mock")
        task_id = command("task", "add", "CLI demo")
        self.assertIn(task_id, command("task", "list"))
        self.assertIn("completed", command("run", "--once"))
        self.assertEqual(json.loads(command("task", "show", task_id))["status"], "completed")
        self.assertIn("completed: 1", command("status"))
        self.assertTrue(Path(command("report")).is_file())
        batch_id = command("task", "add", "CLI checklist", "--step", "One", "--step", "Two")
        self.assertIn("- [ ] 1. One", command("task", "ledger", batch_id))
        self.assertIn("completed", command("run", "--once"))
        self.assertIn("- [x] 2. Two", command("task", "ledger", batch_id))

    def test_selecting_a_remote_tracking_branch_keeps_existing_refs_unchanged(self):
        git(self.repo, "checkout", "-qb", "feature")
        (self.repo / "feature.txt").write_text("Feature branch only\n")
        git(self.repo, "add", "feature.txt")
        git(self.repo, "commit", "-qm", "Feature")
        feature = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        ref = "refs/remotes/origin/feature"
        git(self.repo, "update-ref", ref, feature)
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", ref)
        save(self.home / "config.yaml", self.config)
        root_args = ["--home", str(self.home)]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main([*root_args, "project", "branches"]), 0)
        refs = json.loads(output.getvalue())
        self.assertIn(ref, refs)
        self.assertNotIn("refs/remotes/origin/HEAD", refs)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main([*root_args, "task", "add", "--base-ref", ref, "--", "Demo task"]), 0)
        item = self.db.get(output.getvalue().strip())
        self.assertEqual(item.base_ref, ref)
        task = self.run_one()
        self.assertEqual(task.status, State.COMPLETED)
        self.assertEqual(task.base_commit, feature)
        self.assertEqual(git(self.repo, "rev-parse", ref), feature)
        self.assertEqual(git(self.repo, "rev-parse", "main"), self.base)
        self.assertTrue(Path(task.worktree, "feature.txt").is_file())

    def test_fetch_origin_exposes_branches_without_creating_local_branches(self):
        origin = self.root / "origin"
        git(self.root, "clone", "-q", str(self.repo), str(origin))
        git(origin, "branch", "upstream")
        git(self.repo, "remote", "add", "origin", str(origin))
        save(self.home / "config.yaml", self.config)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--home", str(self.home), "project", "branches", "--fetch"])
        self.assertEqual(code, 0)
        self.assertIn("refs/remotes/origin/upstream", json.loads(output.getvalue()))
        self.assertEqual(git(self.repo, "branch", "--list", "upstream"), "")

    def test_github_connect_uses_default_branch_and_reuses_the_managed_clone(self):
        git(self.repo, "branch", "-m", "trunk")
        git(self.repo, "branch", "feature")
        credentials_home = self.root / "git-home"
        credentials_home.mkdir()
        git(self.root, "config", "--file", str(credentials_home / ".gitconfig"),
            f"url.{self.repo.as_uri()}.insteadOf", "https://github.com/demo/example.git")
        save(self.home / "config.yaml", Config())
        with patch.dict(os.environ, {"HOME": str(credentials_home)}):
            for value in ("https://github.com/Demo/Example.git", "demo/example"):
                self.assertEqual(main(["--home", str(self.home), "project", "connect", value]), 0)
        project = load(self.home / "config.yaml").project
        self.assertEqual(project.protected_branch, "trunk")
        self.assertEqual(Path(project.repository), self.home / "projects" / "demo" / "example")
        self.assertIn("refs/remotes/origin/feature", Git(Runner()).branch_refs(Path(project.repository)))

    def test_project_wizard_inspects_and_saves_selected_branch(self):
        git(self.repo, "branch", "feature")
        save(self.home / "config.yaml", Config())
        args = ["--home", str(self.home)]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main([*args, "project", "inspect", "--local", str(self.repo)]), 0)
        inspected = json.loads(output.getvalue())
        self.assertIn("refs/heads/feature", inspected["branches"])
        self.assertEqual(load(self.home / "config.yaml").project.repository, "")
        self.assertEqual(main([*args, "project", "add", str(self.repo), "--protected-branch", "main",
                               "--source-ref", "refs/heads/feature", "--test", "python3 -m pytest"]), 0)
        config = load(self.home / "config.yaml")
        self.assertEqual(config.project.source_ref, "refs/heads/feature")
        self.assertEqual(config.project.protected_branch, "main")
        self.assertEqual(config.validation.commands, [["python3", "-m", "pytest"]])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main([*args, "task", "add", "New note", "--brief=- Document setup"]), 0)
        task = self.db.get(output.getvalue().strip())
        self.assertEqual(task.base_ref, "refs/heads/feature")
        self.assertEqual(task.report["steps"][0]["description"], "Document setup")

    def test_local_autodetect_saves_only_after_a_chat_test(self):
        save(self.home / "config.yaml", self.config)
        args = ["--home", str(self.home), "local", "detect", "--url", "http://127.0.0.1:1234/v1"]
        with (patch("nightshift.cli.detect_loaded_model", return_value="local/coder"),
              patch("nightshift.cli.test_model", side_effect=NightShiftError("Chat test failed"))):
            self.assertEqual(main(args), 1)
        self.assertEqual(load(self.home / "config.yaml").executor.provider, "mock")
        with (patch("nightshift.cli.detect_loaded_model", return_value="local/coder"),
              patch("nightshift.cli.test_model") as probe):
            self.assertEqual(main(args), 0)
        self.assertEqual(probe.call_args.args[1], "local/coder")
        self.assertEqual(load(self.home / "config.yaml").executor.model, "local/coder")

    def test_uploaded_note_named_branch_and_overnight_log(self):
        self.config.validation.commands = []
        save(self.home / "config.yaml", self.config)
        path = self.root / "work.md"
        note = "# Work list\n\nUse the existing patterns.\n\n- [x] Already done\n- [ ] Write notes\n2. Add examples"
        path.write_text(note)
        args = ["--home", str(self.home)]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main([*args, "task", "add", "Overnight plan", "--note", str(path)]), 0)
        item = self.db.get(output.getvalue().strip())
        self.assertEqual(item.report["brief"], note)
        self.assertEqual([step["description"] for step in item.report["steps"]], ["Write notes", "Add examples"])
        self.assertEqual(item.branch, "")
        self.assertEqual(main([*args, "run", "--overnight", "--branch-name", "Night Run X"]), 0)
        done = self.db.get(item.id)
        self.assertEqual(done.status, State.COMPLETED)
        self.assertGreater(done.report["elapsed_seconds"], 0)
        self.assertEqual(done.branch, "nightshift/night-run-x")
        self.assertEqual(git(self.repo, "rev-parse", done.branch), done.commit_sha)
        self.assertEqual(git(self.repo, "rev-parse", "main"), self.base)
        log = (self.home / "nightshift-reports" / "overnight.log").read_text()
        self.assertIn("2 attempts", log)
        self.assertIn("validating", log)
        self.assertIn("1/1 tasks completed", (self.home / "overnight-runs.log").read_text())

    def test_local_config_and_overnight_preflight_preserve_pending_work(self):
        self.config.architect.order = ["codex"]
        save(self.home / "config.yaml", self.config)
        item = self.add()
        args = ["--home", str(self.home)]
        self.assertEqual(main([*args, "local", "configure", "--provider", "aider", "--model", "local/coder",
                               "--url", "http://127.0.0.1:1234/v1", "--test", ""]), 0)
        config = load(self.home / "config.yaml")
        self.assertEqual(config.executor.model, "local/coder")
        self.assertEqual(config.validation.commands, [])
        self.assertEqual(main([*args, "run", "--overnight"]), 1)
        self.assertEqual(self.db.get(item.id).status, State.PENDING)
        log = (self.home / "overnight-runs.log").read_text()
        self.assertIn("Not ready for tonight", log)
        self.assertIn("Set the command that checks each change", log)

    def test_readiness_skips_a_signed_out_architect_when_another_is_ready(self):
        from nightshift import readiness
        self.config.architect.order = ["claude", "mock"]
        self.config.validation.commands = [["true"]]

        def signed_out(name, *args):
            return "fail", "Claude Code is signed out."

        with patch("nightshift.readiness.architect_signed_in", side_effect=signed_out):
            checks = readiness.check(self.config, self.home)
        claude = next(item for item in checks if item.key == "architect:claude")
        self.assertEqual(claude.state, "warn")
        self.assertIn("Skipped tonight", claude.detail)
        self.assertEqual(claude.fix, "architect_sign_in:claude")
        self.assertEqual(readiness.unready_architects(checks), {"claude"})
        self.assertNotIn("architects", [item.key for item in readiness.blocking(checks)])
        with patch("nightshift.readiness.architect_signed_in", side_effect=signed_out):
            self.config.architect.order = ["claude"]
            checks = readiness.check(self.config, self.home)
        self.assertIn("architects", [item.key for item in readiness.blocking(checks)])

    def test_readiness_runs_the_validation_command_on_the_untouched_project(self):
        from nightshift import readiness
        runner = Runner()
        self.config.validation.commands = [[sys.executable, "-c",
            "import pathlib, sys; sys.exit(pathlib.Path('README.md').read_text() != 'Example\\n')"]]
        self.assertEqual(readiness.baseline(self.config, self.home, runner)[0], "ok")
        # A pass is remembered for that commit and command.
        with patch("nightshift.readiness.validate", side_effect=AssertionError("ran again")):
            self.assertEqual(readiness.baseline(self.config, self.home, runner)[0], "ok")
        self.config.validation.commands = [[sys.executable, "-c", "import sys; print('no tests here'); sys.exit(3)"]]
        state, detail = readiness.baseline(self.config, self.home, runner)
        self.assertEqual(state, "fail")
        self.assertIn("before any change", detail)
        self.assertIn("exit 3: no tests here", detail)
        # The project's own checkout is left alone.
        self.assertEqual(git(self.repo, "worktree", "list").count("\n"), 0)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_readiness_warns_when_the_biggest_file_wont_fit_the_model(self):
        from nightshift import readiness
        (self.repo / "main.gd").write_text("x" * 60_000)
        git(self.repo, "add", "main.gd")
        git(self.repo, "commit", "-qm", "Big file")
        executor = self.config.executor

        def warning(window):
            return readiness.context_warning(self.repo, executor, window, Runner(), self.home)

        # Too big for the context: load more.
        self.assertIn("at least 49,152", warning(16_384))
        # Fits the context, but can't be written back within an attempt: split it.
        self.assertIn("more than the model can rewrite in one 15-minute attempt", warning(262_144))
        executor.timeout_seconds = 3_600
        self.assertEqual(warning(262_144), "")

    def test_readiness_proves_push_access_without_changing_github(self):
        from nightshift import readiness
        origin = self.root / "origin.git"
        git(self.root, "init", "-q", "--bare", "-b", "main", str(origin))
        git(self.repo, "remote", "add", "origin", str(origin))
        self.config.execution.auto_push = True
        checks = {item.key: item for item in readiness.check(self.config, self.home)}
        self.assertEqual(checks["push"].state, "ok", checks["push"].detail)
        self.assertEqual(git(origin, "for-each-ref"), "")
        self.config.project.repository = str(self.repo)
        git(self.repo, "remote", "set-url", "origin", str(self.root / "missing.git"))
        checks = {item.key: item for item in readiness.check(self.config, self.home)}
        self.assertEqual(checks["push"].state, "fail")
        self.assertEqual(checks["push"].fix, "github_sign_in")

    def test_shift_record_metrics_and_badges(self):
        self.config.validation.commands = [[sys.executable, "-c", "pass"]]
        save(self.home / "config.yaml", self.config)
        self.db.add("Batch", str(self.repo), "main", ["One", "Two"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--home", str(self.home), "run", "--once", "--branch-name", "thu"]), 0)
        shift = self.db.shifts()[0]
        self.assertEqual(shift["status"], "finished")
        self.assertEqual(shift["branch"], "nightshift/thu")
        metrics = shift["metrics"]
        self.assertEqual(metrics["subtasks"], {"assigned": 2, "completed": 2, "failed": 0, "not_started": 0})
        self.assertEqual(metrics["completion_percent"], 100.0)
        self.assertEqual(metrics["first_pass_percent"], 100.0)
        self.assertEqual(metrics["commits"], 2)
        self.assertIsNone(metrics["pushed_commits"])
        self.assertEqual(metrics["architect_calls"], 4)  # a plan and a review per step
        self.assertEqual(metrics["corrective_interventions"], 0)
        self.assertIsNone(metrics["premium_tokens"])
        self.assertEqual(set(metrics["badges"]), {"flawless", "autonomous", "clean_sweep"})
        self.assertIn("cpu", shift["hardware"])
        self.assertEqual(shift["settings"]["start_commit"], self.base)
        handover = (self.home / "nightshift-reports" / "handover.md").read_text()
        self.assertIn("## NIGHT SHIFT COMPLETE", handover)
        self.assertIn("- Tasks completed: 1/1 (2/2 steps)", handover)
        self.assertIn("Estimated electricity cost: unavailable", handover)
        self.assertIn("**Flawless Shift**", handover)
        self.assertIn("## Architect decisions", handover)
        csv_text = (self.home / "nightshift-reports" / "benchmarks.csv").read_text()
        self.assertTrue(csv_text.startswith("shift,kind,benchmark"))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            main(["--home", str(self.home), "history", "--compare", "model"])
        self.assertEqual(json.loads(output.getvalue())[0]["group"], "mock")
        # The report folder is configurable, so deletion must leave anything else in it alone.
        reports = self.home / "nightshift-reports"
        (reports / "my-notes.txt").write_text("keep me\n")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--home", str(self.home), "history", "--delete", "--yes"]), 0)
        self.assertEqual(self.db.shifts(), [])
        self.assertEqual(self.db.list(), [])
        self.assertEqual(sorted(path.name for path in reports.iterdir()), ["my-notes.txt"])
        self.assertEqual(list((self.home / "ledgers").iterdir()), [])

    def test_controlled_benchmark_replays_the_suite_from_its_start_commit(self):
        self.config.validation.commands = [[sys.executable, "-c", "pass"]]
        save(self.home / "config.yaml", self.config)
        cli = lambda *a: main(["--home", str(self.home), *a])
        with contextlib.redirect_stdout(io.StringIO()):
            cli("task", "add", "Bench task", "--step", "One", "--step", "Two")
            self.assertEqual(cli("benchmark", "save", "small"), 0)
            self.assertEqual(self.db.list(), [])
            # main moves on after the suite was saved; benchmark runs still start from the saved commit.
            (self.repo / "later.txt").write_text("later\n")
            git(self.repo, "add", "later.txt")
            git(self.repo, "commit", "-qm", "Later")
            self.assertEqual(cli("benchmark", "run", "small"), 0)
            self.assertEqual(cli("benchmark", "run", "small"), 0)
        shifts = self.db.shifts()
        self.assertEqual([shift["kind"] for shift in shifts], ["benchmark", "benchmark"])
        self.assertEqual({shift["benchmark"] for shift in shifts}, {"small"})
        branches = {shift["branch"] for shift in shifts}
        self.assertEqual(len(branches), 2)
        for branch in branches:
            self.assertRegex(branch, r"^nightshift/bench-small-mock-")
            self.assertEqual(git(self.repo, "rev-parse", f"{branch}~2"), self.base)
        self.assertEqual(shifts[0]["metrics"]["subtasks"]["completed"], 2)

    def test_badges_follow_only_from_recorded_numbers(self):
        from nightshift.metrics import badges
        base = {"subtasks": {"assigned": 3, "completed": 3}, "retries": 1, "corrective_interventions": 1,
                "duration_seconds": 8 * 3600 + 1, "stopped": "", "commits": 3, "pushed_commits": 3,
                "recovered_units": 1, "handovers": 1, "resumed_after_handover": True}
        self.assertEqual(badges(base, pushing=True),
                         ["night_owl", "clean_sweep", "green_machine", "comeback", "baton_pass"])
        self.assertEqual(badges({**base, "stopped": "Stopped by you.", "pushed_commits": 2}, pushing=True),
                         ["clean_sweep", "comeback", "baton_pass"])

    def test_base_ref_migration_preserves_existing_queue(self):
        old_task = self.add()
        with self.db.connection() as connection:
            connection.execute("ALTER TABLE tasks DROP COLUMN base_ref")
        self.assertIsNone(self.db.queue_rows()[0]["base_ref"])
        self.assertIsNone(self.db.get(old_task.id).base_ref)
        save(self.home / "config.yaml", self.config)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--home", str(self.home), "task", "add", "New task", "--base-ref", "refs/heads/main"])
        self.assertEqual(code, 0)
        self.assertEqual(self.db.get(output.getvalue().strip()).base_ref, "refs/heads/main")
        self.assertEqual(self.db.get(old_task.id).description, "Demo task")


class Components(unittest.TestCase):
    def test_lm_studio_uses_only_loaded_chat_instances(self):
        base = "http://127.0.0.1:1234/v1"
        models = {"models": [
            {"type": "llm", "loaded_instances": []},
            {"type": "embedding", "loaded_instances": [{"id": "embedding"}]},
            {"type": "llm", "loaded_instances": [{"id": "local/coder"}]},
        ]}
        with patch("nightshift.inference.lmstudio.request_json", return_value=models) as request:
            self.assertEqual(detect_loaded_model(base), "local/coder")
        self.assertEqual(request.call_args.args[0], "http://127.0.0.1:1234/api/v1/models")
        def ollama(url, key, timeout, payload=None):
            return {"/api/version": {"version": "0.9"},
                    "/api/ps": {"models": [{"name": "qwen2.5-coder:14b"}]}}.get(url.removeprefix(
                        "http://127.0.0.1:11434"), {})
        with patch("nightshift.inference.lmstudio.request_json", side_effect=ollama):
            self.assertEqual(detect_loaded_model("http://127.0.0.1:11434/v1"), "qwen2.5-coder:14b")
        models["models"][0]["loaded_instances"] = [{"id": "another"}]
        with patch("nightshift.inference.lmstudio.request_json", return_value=models):
            with self.assertRaisesRegex(NightShiftError, "Load one chat model"):
                detect_loaded_model(base)
        with patch("nightshift.inference.lmstudio.request_json", return_value={"choices": []}):
            with self.assertRaisesRegex(NightShiftError, "did not return a chat response"):
                test_model(base, "local/coder")

    def test_runner_timeout_and_missing_dependency(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            result = Runner().run([sys.executable, "-c", "import time; print('start', flush=True); time.sleep(30)"],
                                  cwd, 0.25)
            self.assertTrue(result.timed_out)
            self.assertEqual(result.stdout.strip(), "start")
            with self.assertRaisesRegex(NightShiftError, "Executable unavailable"):
                Runner().run(["nightshift-nonexistent-command"], cwd, 1)

    def test_model_endpoint_must_stay_local(self):
        from nightshift.config import validate_endpoint
        for url in ("http://127.0.0.1:1234/v1", "http://localhost:1234/v1", "http://10.126.244.254:1234/v1",
                    "http://192.168.1.20:1234/v1", "http://[::1]:1234/v1"):
            validate_endpoint(url)
        for url in ("http://8.8.8.8:1234/v1", "https://example.com/v1", "http://lmstudio.lan:1234/v1",
                    "http://0.0.0.0:1234/v1", "http://10.0.0.5:1234/v2"):
            with self.subTest(url=url), self.assertRaises(NightShiftError):
                validate_endpoint(url)

    def test_invalid_yaml_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            for content in ("execution: {max_attempts: 0, architect_takeover: 0}", "execution: {pull_request: true}",
                            "execution: {auto_push: true, auto_commit: false}",
                            "executor: {provider: aider}", "validation: {commands: ['a && b']}",
                            "executor: {base_url: 'https://example.com/v1'}", "wrong: {}", "[broken"):
                with self.subTest(content=content):
                    path.write_text(content)
                    with self.assertRaises(NightShiftError):
                        load(path)

    def test_redaction_and_error_classification(self):
        with patch.dict(os.environ, {"TEST_API_KEY": "example-secret-value"}):
            value = redact("example-secret-value Authorization: Bearer keyvalue")
        self.assertNotIn("example-secret-value", value)
        self.assertNotIn("keyvalue", value)
        for kind, message in [("authentication", "401 Unauthorized"), ("rate_limit", "429 rate limit"),
                              ("authentication", "Failed to authenticate: OAuth session expired and could not be refreshed"),
                              ("transient", "503 network error"), ("permission", "permission denied")]:
            self.assertEqual(adapter_failure(Result(["test"], 1, "", message, False, 0), "Test").kind, kind)

    def test_claude_contract_uses_tools_disabled_and_stdin(self):
        runner = Runner()
        settings = Config().architect
        adapter = ClaudeArchitect(settings, runner)
        payload = {"structured_output": {"status": "implement", "summary": "Add docs",
                                          "instructions": "Write a README", "files": ["README.md"]}}
        result = Result(["claude"], 0, json.dumps({"type": "result", **payload}), "", False, 0)
        with patch.object(adapter, "check"), patch.object(runner, "run", return_value=result) as run:
            decision = adapter.decide(ArchitectRequest("Add docs", 1, [], {}))
        self.assertEqual(decision.plan.files, ["README.md"])
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertIn("Add docs", run.call_args.kwargs["input_text"])

    def test_ollama_runs_through_its_native_route_with_a_real_context_window(self):
        settings = Config().executor
        settings.model, settings.server = "qwen2.5-coder:14b", "ollama"
        settings.base_url, settings.temperature = "http://127.0.0.1:11434/v1", 0.2
        runner = Runner()
        executor = AiderExecutor(settings, runner)
        seen = {}

        def capture(argv, cwd, timeout, env=None, **kwargs):
            seen["argv"], seen["env"] = argv, env
            seen["settings"] = json.loads(Path(argv[argv.index("--model-settings-file") + 1]).read_text())
            return Result(["aider"], 0, "ok", "", False, 0)

        with (tempfile.TemporaryDirectory() as directory, patch.object(executor, "check"),
              patch("nightshift.executors.aider.list_models", return_value=[settings.model]),
              patch.object(runner, "run", side_effect=capture)):
            executor.implement(Plan("Docs", "Edit README.md", ["README.md"]), Path(directory))
        self.assertEqual(seen["argv"][seen["argv"].index("--model") + 1], "ollama_chat/qwen2.5-coder:14b")
        self.assertEqual(seen["env"]["OLLAMA_API_BASE"], "http://127.0.0.1:11434")
        self.assertEqual(seen["settings"], [{"name": "ollama_chat/qwen2.5-coder:14b",
                                             "extra_params": {"temperature": 0.2, "num_ctx": 16384}}])

    def test_aider_contract_passes_only_scoped_files_and_local_model(self):
        settings = Config().executor
        settings.model = "local/coder"
        runner = Runner()
        executor = AiderExecutor(settings, runner)
        result = Result(["aider"], 0, "ok", "", False, 0)
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(executor, "check"),
              patch("nightshift.executors.aider.list_models", return_value=[settings.model]),
              patch.object(runner, "run", return_value=result) as run):
            root = Path(directory)
            outcome = executor.implement(Plan("Update docs", "Edit README.md", ["README.md"]), root)
            self.assertTrue(outcome.ok)
            argv, cwd, _ = run.call_args.args
            self.assertEqual(cwd, root)
            self.assertIn("--no-git", argv)
            self.assertIn("--no-suggest-shell-commands", argv)
            self.assertEqual(argv[argv.index("--model") + 1], "openai/local/coder")
            self.assertEqual(argv[argv.index("--") + 1:], [str(root / "README.md")])
