import contextlib
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from nightshift import usage
from nightshift.cli import main
from nightshift.config import Config, load, save
from nightshift.errors import NightShiftError


CLAUDE_STREAM = "\n".join(json.dumps(event) for event in (
    {"type": "system", "subtype": "init"},
    {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.06, "resetsAt": 4102444800, "status": "allowed"},
        "seven_day": {"utilization": 0.83, "resetsAt": 4103049600, "status": "allowed"}}}},
    {"type": "result", "structured_output": {}},
))
CODEX_SESSION = "\n".join(json.dumps(event) for event in (
    {"type": "session_meta", "payload": {}},
    {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
        "limit_id": "codex", "plan_type": "plus",
        "primary": {"used_percent": 3.0, "window_minutes": 300, "resets_at": 4102444800},
        "secondary": {"used_percent": 93.0, "window_minutes": 10080, "resets_at": 4103049600}}}},
))


class Readings(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)

    def test_claude_and_codex_readings(self):
        self.assertEqual(usage.from_claude(CLAUDE_STREAM), {"windows": {
            "five_hour": {"used": 6.0, "resets_at": 4102444800}, "weekly": {"used": 83.0, "resets_at": 4103049600}}})
        self.assertEqual(usage.from_codex_session(CODEX_SESSION), {"plan": "plus", "windows": {
            "five_hour": {"used": 3.0, "resets_at": 4102444800}, "weekly": {"used": 93.0, "resets_at": 4103049600}}})
        self.assertIsNone(usage.from_claude('{"type": "result"}'))
        self.assertIsNone(usage.from_codex_session("not json\n"))

    def test_reserve_is_reached_when_only_the_reserve_is_left(self):
        snapshot = usage.from_codex_session(CODEX_SESSION)
        self.assertIn("7% of its weekly limit is left, within your 10% reserve",
                      usage.at_reserve(snapshot, {"five_hour": 5, "weekly": 10}))
        self.assertEqual(usage.at_reserve(snapshot, {"five_hour": 5, "weekly": 5}), "")
        self.assertEqual(usage.at_reserve(None, {"five_hour": 90, "weekly": 90}), "")

    def test_a_window_past_its_reset_counts_as_fresh(self):
        snapshot = {"windows": {"weekly": {"used": 99.0, "resets_at": time.time() - 60}}}
        usage.record(self.home, "claude", snapshot, "call")
        current = usage.current(self.home, "claude")
        self.assertEqual(current["windows"]["weekly"]["used"], 0.0)
        self.assertEqual(usage.at_reserve(current, {"five_hour": 5, "weekly": 50}), "")

    def test_guard_refreshes_a_stale_reading_and_never_blocks_on_failure(self):
        config = Config()
        config.architect.reserves = {"codex": {"weekly": 10}}
        with patch.object(usage, "probe", return_value=usage.from_codex_session(CODEX_SESSION)) as probe:
            check = usage.guard(self.home, config, "codex", runner=None)
            self.assertIn("within your 10% reserve", check())
            self.assertIn("within your 10% reserve", check())
        self.assertEqual(probe.call_count, 1)  # the second check used the fresh reading
        with patch.object(usage, "probe", side_effect=NightShiftError("signed out", "authentication")):
            self.assertEqual(usage.guard(self.home, config, "claude", runner=None)(), "")
        self.assertEqual(usage.guard(self.home, config, "agy", runner=None)(), "")

    def test_codex_probe_reads_and_removes_only_its_own_session(self):
        codex_home = self.home / "codex"
        day = codex_home / "sessions" / "2026" / "12" / "09"
        day.mkdir(parents=True)
        mine = day / "rollout-mine.jsonl"
        mine.write_text("their own work\n" + CODEX_SESSION)

        def fake_run(argv, cwd, timeout, **kwargs):
            (day / "rollout-probe.jsonl").write_text(json.dumps({"prompt": usage.PROBE_PROMPT}) + "\n" + CODEX_SESSION)
            return None

        runner = type("R", (), {"run": staticmethod(fake_run)})()
        with patch.dict("os.environ", {"CODEX_HOME": str(codex_home)}):
            reading = usage.probe("codex", runner)
        self.assertEqual(reading["windows"]["weekly"]["used"], 93.0)
        self.assertTrue(mine.exists())
        self.assertFalse((day / "rollout-probe.jsonl").exists())

    def test_reserves_are_validated(self):
        usage.validate({"claude": {"five_hour": 10, "weekly": 20}})
        for bad in ({"claude": {"weekly": 95}}, {"claude": {"monthly": 5}}, {"nobody": {}}, {"claude": {"weekly": "5"}}):
            with self.assertRaises(NightShiftError):
                usage.validate(bad)


class UsageCommands(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "data"
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--home", str(self.home), "init"])
        config = load(self.home / "config.yaml")
        config.architect.order = ["claude", "codex", "agy"]
        config.executor.provider, config.executor.model = "aider", "local/coder"
        save(self.home / "config.yaml", config)

    def cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--home", str(self.home), *args])
        return code, out.getvalue()

    def test_set_and_show_reserves(self):
        code, out = self.cli("usage", "reserve", "codex", "--weekly", "20")
        self.assertEqual(code, 0)
        self.assertIn("5% of the 5-hour limit, 20% of the weekly limit", out)
        self.assertEqual(load(self.home / "config.yaml").architect.reserves, {"codex": {"weekly": 20}})
        self.assertEqual(self.cli("usage", "reserve", "codex", "--weekly", "95")[0], 1)
        usage.record(self.home, "codex", usage.from_codex_session(CODEX_SESSION), "probe")
        code, out = self.cli("usage")
        self.assertIn("93.0% used", out)
        self.assertIn("At your reserve", out)
        self.assertIn("Google Antigravity: doesn't report its limits.", out)
        self.assertIn("not read yet", out)  # Claude
        rows = json.loads(self.cli("usage", "--json")[1])
        self.assertEqual([row["key"] for row in rows], ["claude", "codex", "agy"])

    def test_the_window_shows_usage_and_saves_reserves(self):
        from nightshift.webapp.api import Api
        api = Api(self.home)
        usage.record(self.home, "claude", usage.from_claude(CLAUDE_STREAM), "call")
        rows = api.usage()["rows"]
        self.assertEqual(rows[0]["windows"]["weekly"]["used"], 83.0)
        self.assertTrue(api.set_reserve("claude", "weekly", 20)["ok"])
        self.assertIn("within your 20% reserve", api.usage()["rows"][0]["at_reserve"])
        self.assertFalse(api.set_reserve("claude", "monthly", 20)["ok"])


if __name__ == "__main__":
    unittest.main()
