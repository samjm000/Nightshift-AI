import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nightshift.config import ArchitectSettings, Config, load, save
from nightshift.errors import NightShiftError
from nightshift.process import Result, Runner
from nightshift.providers.antigravity import DENY, AntigravityArchitect
from nightshift.providers.base import ArchitectRequest
from nightshift.providers.codex import CodexArchitect
from nightshift.providers.grok import GrokArchitect
from nightshift.providers.registry import architect_for

PLAN = {"status": "implement", "summary": "Add a greeting",
        "instructions": "Write one line", "files": ["hello.txt"]}
REQUEST = ArchitectRequest("Write a greeting", 1, [], {}, ledger="# Ledger\nPrevious task passed")


def ok(argv, stdout=""):
    return Result(argv, 0, stdout, "", False, 0)


class NewArchitectAdapters(unittest.TestCase):
    def test_codex_passes_schema_and_uses_restricted_execution(self):
        runner = Runner()
        adapter = CodexArchitect(ArchitectSettings("codex", executable="codex"), runner)
        adapter.checked = True

        def response(argv, cwd, _timeout, **kwargs):
            self.assertEqual(argv[:2], ["codex", "exec"])
            self.assertIn('approval_policy="never"', argv)
            self.assertIn("--ignore-user-config", argv)
            self.assertIn("shell_tool", argv)
            self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
            self.assertIn("Previous task passed", kwargs["input_text"])
            self.assertNotIn("Write a greeting", argv)
            schema = Path(argv[argv.index("--output-schema") + 1])
            self.assertEqual(schema.parent, cwd)
            self.assertFalse(json.loads(schema.read_text())["additionalProperties"])
            Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(PLAN))
            return ok(argv)

        with patch.object(runner, "run", side_effect=response):
            self.assertEqual(adapter.decide(REQUEST).plan.files, ["hello.txt"])

    def test_antigravity_requires_deny_rules_before_sending_context(self):
        runner = Runner()
        adapter = AntigravityArchitect(ArchitectSettings("agy", executable="agy"), runner)
        adapter.checked = True
        with tempfile.TemporaryDirectory() as directory, patch("pathlib.Path.home", return_value=Path(directory)):
            with patch.object(runner, "run") as run, self.assertRaisesRegex(NightShiftError, "deny rules"):
                adapter.decide(REQUEST)
            run.assert_not_called()
            settings = Path(directory) / ".gemini" / "antigravity-cli" / "settings.json"
            settings.parent.mkdir(parents=True)
            settings.write_text(json.dumps({"permissions": {"deny": sorted(DENY)}}))
            envelope = {"event": "result", "result": {"status": "SUCCESS", "structured_output": PLAN}}

            def response(argv, _cwd, _timeout, **kwargs):
                self.assertEqual(argv[argv.index("--mode") + 1], "plan")
                self.assertIn("--sandbox", argv)
                message = json.loads(kwargs["input_text"])
                self.assertEqual(message["event"], "user")
                self.assertIn("Previous task passed", message["message"]["content"])
                self.assertNotIn("Write a greeting", argv)
                return ok(argv, json.dumps(envelope))

            with patch.object(runner, "run", side_effect=response):
                self.assertEqual(adapter.decide(REQUEST).plan.files, ["hello.txt"])

    def test_grok_uses_owned_prompt_and_structured_result(self):
        runner = Runner()
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve() / "profile"
            adapter = GrokArchitect(ArchitectSettings("grok", executable="grok"), runner, home)
            adapter.checked = True

            def response(argv, cwd, _timeout, **kwargs):
                self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
                self.assertIn("MCPTool", argv)
                self.assertIn("--no-subagents", argv)
                prompt = Path(argv[argv.index("--prompt-file") + 1])
                self.assertEqual(prompt.parent, cwd)
                self.assertIn("Previous task passed", prompt.read_text())
                self.assertEqual(kwargs["env"]["GROK_HOME"], str(home))
                return ok(argv, json.dumps({"type": "result", "subtype": "success", "structured_output": PLAN}))

            with patch.object(runner, "run", side_effect=response):
                self.assertEqual(adapter.decide(REQUEST).plan.files, ["hello.txt"])

    def test_registry_keeps_provider_settings_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = Config()
            config.architect.provider = "claude"
            config.architect.args = ["--model", "sonnet"]
            config.architect.order = ["codex", "agy", "grok", "claude"]
            config.architect.providers = {"agy": {"executable": "/opt/bin/agy", "timeout_seconds": 150}}
            path = home / "config.yaml"
            save(path, config)
            settings = load(path).architect
            self.assertEqual(settings.preferred(), config.architect.order)
            codex = architect_for("codex", settings, Runner(), home)
            agy = architect_for("agy", settings, Runner(), home)
            grok = architect_for("grok", settings, Runner(), home)
            self.assertEqual(codex.settings.executable, "codex")
            self.assertEqual(codex.settings.args, [])
            self.assertEqual(agy.settings.executable, "/opt/bin/agy")
            self.assertEqual(agy.settings.timeout_seconds, 150)
            self.assertEqual(grok.settings.executable, "grok")

    def test_provider_error_envelope_is_classified_and_no_plan_accepted(self):
        runner = Runner()
        with tempfile.TemporaryDirectory() as directory:
            adapter = GrokArchitect(ArchitectSettings("grok", executable="grok"), runner, Path(directory).resolve())
            adapter.checked = True
            result = ok(["grok"], json.dumps({
                "type": "result", "subtype": "error", "is_error": True, "errors": ["429 rate limit"],
            }))
            with patch.object(runner, "run", return_value=result), self.assertRaises(NightShiftError) as error:
                adapter.decide(REQUEST)
            self.assertEqual(error.exception.kind, "rate_limit")


class AntigravityEditing(unittest.TestCase):
    def settings(self, home, deny, **extra):
        path = Path(home) / ".gemini" / "antigravity-cli" / "settings.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"permissions": {"deny": sorted(deny)}, **extra}))

    def test_rule_profiles(self):
        from nightshift.providers.antigravity import EDIT_DENY, settings_profile
        cases = [(DENY, {}, "planning"), (EDIT_DENY, {}, "editing"),
                 (EDIT_DENY - {"command(*)"}, {}, ""),
                 (EDIT_DENY, {"allowNonWorkspaceAccess": True}, ""),
                 (EDIT_DENY, {"toolPermission": "always-proceed"}, ""),
                 (EDIT_DENY, {"permissions_allow": ["write_file(*)"]}, "")]
        for deny, extra, expected in cases:
            with tempfile.TemporaryDirectory() as home:
                if "permissions_allow" in extra:
                    path = Path(home) / ".gemini" / "antigravity-cli" / "settings.json"
                    path.parent.mkdir(parents=True)
                    path.write_text(json.dumps({"permissions": {"deny": sorted(deny),
                                                                "allow": extra["permissions_allow"]}}))
                else:
                    self.settings(home, deny, **extra)
                self.assertEqual(settings_profile(Path(home)), expected, (deny, extra))

    def test_takeover_runs_accept_edits_in_the_worktree(self):
        from nightshift.executors.architect import AntigravityEditor
        from nightshift.providers.antigravity import EDIT_DENY
        from nightshift.providers.base import Plan
        runner = Runner()
        editor = AntigravityEditor(ArchitectSettings("agy", executable="agy"), runner)
        done = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Edited."}})
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as worktree:
            self.settings(home, EDIT_DENY)
            with (patch("pathlib.Path.home", return_value=Path(home)),
                  patch.object(runner, "run", side_effect=[
                      Result(["agy"], 0, "agy 1.6.0", "", False, 0), Result(["agy"], 0, done, "", False, 4)]) as run):
                self.assertTrue(editor.ready())
                self.assertTrue(editor.implement(Plan("Fix", "Fix it", ["a.py"]), Path(worktree)).ok)
            argv, cwd, _ = run.call_args.args
            self.assertEqual(cwd, Path(worktree))
            self.assertEqual(argv[argv.index("--mode") + 1], "accept-edits")
            self.assertIn("--sandbox", argv)
            (Path(worktree) / ".agents").mkdir()
            (Path(worktree) / ".agents" / "hooks.json").write_text("{}")
            with patch("pathlib.Path.home", return_value=Path(home)):
                refused = editor.implement(Plan("Fix", "Fix it", ["a.py"]), Path(worktree))
            self.assertFalse(refused.ok)
            self.assertIn("extensions", refused.stderr)

    def test_old_antigravity_or_planning_rules_cannot_take_over(self):
        from nightshift.executors.architect import editor_for
        from nightshift.providers.antigravity import EDIT_DENY
        config = Config().architect
        for deny, version in ((EDIT_DENY, "agy 1.5.2"), (DENY, "agy 1.6.0")):
            runner = Runner()
            with tempfile.TemporaryDirectory() as home:
                self.settings(home, deny)
                with (patch("pathlib.Path.home", return_value=Path(home)),
                      patch.object(runner, "run", return_value=Result(["agy"], 0, version, "", False, 0))):
                    self.assertIsNone(editor_for("agy", config, runner))
