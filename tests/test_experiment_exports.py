import json
import contextlib
import csv
import io
import tempfile
import unittest
from pathlib import Path

from nightshift import experiments
from nightshift.cli import main, parser
from nightshift.config import Config, save
from nightshift.database import Database
from nightshift.tasks import State


PLANNING = {"input": 10, "cached": 4, "cache_write": 2, "output": 6, "reasoning": 3, "total": 22}
WRITING = {"input": 20, "cached": 5, "cache_write": 0, "output": 8, "reasoning": 4, "total": 28}
OVERHEAD = {"input": 3, "cached": 0, "cache_write": 0, "output": 2, "reasoning": 1, "total": 5}


class ExperimentTokenExports(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "experiments" / "tiny"
        self.home.mkdir(parents=True)
        (self.home / "benchmarks").mkdir()
        self.db = Database(self.home / "queue.sqlite3")
        self.db.init()
        save(self.root / "config.yaml", Config())
        Database(self.root / "queue.sqlite3").init()
        start, end = "2026-12-12T01:00:00+00:00", "2026-12-12T02:00:00+00:00"
        shift_id = self.db.start_shift("nightshift/run-one", {}, {})
        metrics = {"architect_tokens": {"planning": PLANNING, "writing": WRITING,
                                        "total": {"input": 30, "cached": 9, "cache_write": 2,
                                                  "output": 14, "reasoning": 7, "total": 50}}}
        self.db.finish_shift(shift_id, "finished", metrics, [])
        self.plan = {"name": "tiny", "tasks": 2, "arms": {"local": "google/gemma-4-12b"}, "runs": [{
            "id": "local-r1", "arm": "local", "repeat": 1, "status": "done", "shift_id": shift_id,
            "branch": "nightshift/run-one", "started_at": start, "finished_at": end,
            "score": {"tasks": {"1": True, "2": False}, "tasks_passed": 1},
            "overhead_calls": 1, "overhead_tokens": OVERHEAD,
        }]}
        experiments.write_plan(self.home, self.plan)
        (self.home / "benchmarks" / "tiny.json").write_text(json.dumps({"tasks": [
            {"description": "one", "steps": ["step one", "step two"]},
            {"description": "two", "steps": []},
        ]}))
        first = self.db.add("one", "/tmp/repo", "main", ["step one", "step two"], extra={
            "benchmark": "tiny", "benchmark_task_index": 1, "experiment_run_id": "local-r1",
            "branch": "nightshift/run-one",
        })
        report = first.report
        report["architect_calls"] = [
            {"step": 1, "tokens": PLANNING, "outcome": "success", "corrective": False, "retry_index": 0},
            {"step": 1, "tokens": None, "outcome": "failed", "corrective": False, "retry_index": 0},
            {"step": 1, "tokens": None, "outcome": "success", "corrective": False, "retry_index": 1},
        ]
        report["attempts"] = [{"step": 1, "by": "local", "outcome": "passed"},
                              {"step": 2, "by": "architect:codex", "outcome": "passed",
                               "architect_tokens": WRITING, "lines": {"added": 4, "removed": 1}}]
        self.db.update(first, State.PLANNING, report=report)
        self.db.update(self.db.get(first.id), State.IMPLEMENTING)
        self.db.update(self.db.get(first.id), State.VALIDATING)
        self.db.update(self.db.get(first.id), State.COMPLETED)
        self.db.add("two", "/tmp/repo", "main", extra={
            "benchmark": "tiny", "benchmark_task_index": 2, "experiment_run_id": "local-r1",
            "branch": "nightshift/run-one",
        })

    def test_run_export_has_planning_writing_and_overhead_breakdown(self):
        row = experiments.export(self.home)[0]
        self.assertEqual(row["planning_input_tokens"], 10)
        self.assertEqual(row["planning_cached_read_tokens"], 4)
        self.assertEqual(row["planning_cache_write_tokens"], 2)
        self.assertEqual(row["planning_output_tokens"], 6)
        self.assertEqual(row["planning_reasoning_tokens"], 3)
        self.assertEqual(row["overhead_calls"], 1)
        self.assertEqual(row["overhead_total_tokens"], 5)
        self.assertEqual(row["total_tokens"], 55)
        self.assertEqual(row["failed_architect_calls"], 1)
        self.assertEqual(row["architect_retries"], 1)

    def test_per_task_export_keys_acceptance_and_rows_by_suite_index(self):
        rows = experiments.export(self.home, per_task=True)
        self.assertEqual([row["task_index"] for row in rows], [1, 2])
        self.assertEqual([row["hidden_test_passed"] for row in rows], [True, False])
        self.assertEqual([row["final_status"] for row in rows], ["done", "not_reached"])
        self.assertEqual(rows[0]["planning_total_tokens"], PLANNING["total"])
        self.assertEqual(rows[0]["writing_total_tokens"], WRITING["total"])
        self.assertEqual(rows[1]["total_tokens"], None)
        args = parser().parse_args(["experiment", "export", "tiny", "--csv", "--per-task"])
        self.assertTrue(args.per_task)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["--home", str(self.root), "experiment", "export", "tiny",
                                   "--csv", "--per-task"]), 0)
        csv_rows = list(csv.DictReader(io.StringIO(output.getvalue())))
        self.assertEqual([row["task_index"] for row in csv_rows], ["1", "2"])

    def test_per_step_export_splits_calls_and_takeovers(self):
        rows = experiments.export(self.home, per_step=True)
        first_task = [row for row in rows if row["task_index"] == 1]
        self.assertEqual([row["step_index"] for row in first_task], [1, 2])
        self.assertEqual(first_task[0]["planning_total_tokens"], PLANNING["total"])
        self.assertEqual(first_task[1]["writing_total_tokens"], WRITING["total"])
        self.assertEqual(first_task[1]["architect_takeovers"], 1)
        self.assertEqual(first_task[0]["failed_architect_calls"], 1)
        self.assertEqual(first_task[0]["architect_retries"], 1)

    def test_overhead_probe_events_are_assigned_inside_each_run_window(self):
        (self.home / "architect-overhead.json").write_text(json.dumps([
            {"phase": "readiness", "time": "2026-12-12T00:59:59+00:00", "tokens": OVERHEAD},
            {"phase": "readiness", "time": "2026-12-12T01:01:00+00:00", "tokens": OVERHEAD},
            {"phase": "readiness", "time": "2026-12-12T02:00:01+00:00", "tokens": OVERHEAD},
        ]))
        count, tokens = experiments._readiness_overhead(
            self.home, self.plan["runs"][0]["started_at"], self.plan["runs"][0]["finished_at"])
        self.assertEqual(count, 1)
        self.assertEqual(tokens["total"], OVERHEAD["total"])


if __name__ == "__main__":
    unittest.main()
