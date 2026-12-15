import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nightshift import usage
from nightshift import readiness
from nightshift.config import ArchitectSettings, Config
from nightshift.errors import NightShiftError
from nightshift.executors.architect import CodexEditor
from nightshift.process import Result, Runner, redact
from nightshift.providers.base import ArchitectRequest, Decision, Plan
from nightshift.providers.codex import CodexArchitect
from nightshift.providers.codex_settings import environment, settings_info
from nightshift.readiness import architect_signed_in


ELM_ARGS = [
    "--model", "gpt-6-luna",
    "--config", 'model_provider="elm"',
    "--config", 'model_providers.elm.name="ELM"',
    "--config", 'model_providers.elm.base_url="https://elm.edina.ac.uk/api/v1"',
    "--config", 'model_providers.elm.env_key="ELM_API_KEY"',
    "--config", 'model_providers.elm.wire_api="responses"',
]
PLAN_DATA = {"status": "implement", "summary": "Add greeting", "instructions": "Write it",
             "files": ["hello.txt"], "steps": [], "assumptions": []}


class CodexElmSettings(unittest.TestCase):
    def test_only_model_and_provider_configuration_are_accepted(self):
        settings = ArchitectSettings("codex", executable="codex", args=ELM_ARGS)
        self.assertEqual(settings_info(settings), {
            "provider": "elm", "env_key": "ELM_API_KEY", "command_auth": False, "custom": True,
        })
        for args in (["--sandbox", "dangerously"], ["--config", 'approval_policy="on-request"'],
                     ["--config", 'model_providers.elm.env_key="PATH"'],
                     ["--config", 'model_providers.elm.auth.command=["sh", "-c", "echo unsafe"]'],
                     ["--config", 'model_provider="other"', "--config", 'model_providers.elm.name="ELM"']):
            with self.subTest(args=args), self.assertRaises(NightShiftError):
                settings_info(ArchitectSettings("codex", args=args))

    def test_keychain_command_is_narrowly_allowed(self):
        settings = ArchitectSettings("codex", args=[
            "--config", 'model_provider="elm"', "--config",
            'model_providers.elm.auth.command="/usr/bin/security"', "--config",
            'model_providers.elm.auth.args=["find-generic-password", "-s", "elm-api-key", "-w"]',
        ])
        self.assertTrue(settings_info(settings)["command_auth"])
        for auth in (['model_providers.elm.auth.command="/usr/bin/security"'],
                     ['model_providers.elm.auth.command="/bin/sh"',
                      'model_providers.elm.auth.args=["find-generic-password", "-s", "elm-api-key", "-w"]'],
                     ['model_providers.elm.auth.command="/usr/bin/security"',
                      'model_providers.elm.auth.args=["find-generic-password", "-s", "other", "-w"]']):
            args = ["--config", 'model_provider="elm"']
            for item in auth:
                args += ["--config", item]
            with self.subTest(auth=auth), self.assertRaises(NightShiftError):
                settings_info(ArchitectSettings("codex", args=args))

    def test_credential_environment_is_minimal(self):
        settings = ArchitectSettings("codex", args=ELM_ARGS)
        with patch.dict(os.environ, {"ELM_API_KEY": "elm-test-secret-value", "CODEX_HOME": "/tmp/codex",
                                     "UNRELATED_SETTING": "ignored"}):
            self.assertEqual(environment(settings), {"CODEX_HOME": "/tmp/codex",
                                                     "ELM_API_KEY": "elm-test-secret-value"})

    def test_elm_key_shape_is_redacted_from_messages(self):
        self.assertEqual(redact("Authorization: Bearer elm-test-secret-value"),
                         "Authorization: Bearer [REDACTED]")


class CodexElmExecution(unittest.TestCase):
    def test_planner_and_takeover_share_provider_args_and_credential(self):
        settings = ArchitectSettings("codex", executable="codex", args=ELM_ARGS)
        runner = Runner()
        captured = []

        def run(argv, cwd, _timeout, **kwargs):
            captured.append((argv, kwargs.get("env")))
            if "--output-last-message" in argv:
                Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(PLAN_DATA))
            return Result(argv, 0, "", "", False, 0)

        adapter = CodexArchitect(settings, runner)
        adapter.checked = True
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ELM_API_KEY": "elm-test-secret"}):
            with patch.object(runner, "run", side_effect=run):
                adapter.decide(ArchitectRequest("Write greeting", 1, [], {}))
                editor = CodexEditor(settings, runner)
                editor.implement(Plan("Add greeting", "Write it", ["hello.txt"]), Path(directory))
        self.assertEqual(len(captured), 2)
        for argv, env in captured:
            self.assertIn('model_provider="elm"', argv)
            self.assertIn('model_providers.elm.wire_api="responses"', argv)
            self.assertEqual(env.get("ELM_API_KEY"), "elm-test-secret")
        self.assertEqual(captured[0][0][captured[0][0].index("--sandbox") + 1], "read-only")
        self.assertEqual(captured[1][0][captured[1][0].index("--sandbox") + 1], "workspace-write")

    def test_custom_provider_readiness_uses_key_and_live_structured_call(self):
        config = Config()
        config.architect.providers = {"codex": {"args": ELM_ARGS}}
        runner = Runner()
        help_text = " ".join(("--" + flag) for flag in (
            "json", "sandbox", "ephemeral", "ignore-user-config", "ignore-rules", "skip-git-repo-check",
            "disable", "config", "output-schema", "output-last-message", "color", "image", "model"))
        with patch.dict(os.environ, {"ELM_API_KEY": "elm-test-secret"}), \
                patch("nightshift.readiness.shutil.which", return_value="/usr/bin/codex"), \
                patch("nightshift.readiness.live_check", return_value=("ok", "ELM answered in 1s.")) as live:
            with patch.object(runner, "run", return_value=Result(["codex", "exec", "--help"], 0,
                                                                    help_text, "", False, 0)) as run:
                state, detail = architect_signed_in("codex", config, runner, Path("/tmp"), Path("/tmp"))
        self.assertEqual((state, detail), ("ok", "ELM answered in 1s."))
        live.assert_called_once()
        self.assertTrue(all("login" not in call.args[0] for call in run.call_args_list))

    def test_custom_readiness_tokens_are_saved_as_experiment_overhead(self):
        config = Config()
        config.architect.providers = {"codex": {"args": ELM_ARGS}}
        adapter = type("Adapter", (), {
            "decide": lambda self, request: (
                setattr(self, "last_tokens", {"input": 25, "cached": 0, "cache_write": 0,
                                               "output": 48, "reasoning": 41, "total": 73}) or
                Decision("implement", "A plan", Plan("Add greeting", "Write it", ["hello.txt"]))),
        })()
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / "experiment.json").write_text("{}")
            with patch("nightshift.readiness.architect_for", return_value=adapter):
                self.assertEqual(readiness.live_check("codex", config, home)[0], "ok")
            records = json.loads((home / "architect-overhead.json").read_text())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["phase"], "readiness")
        self.assertEqual(records[0]["tokens"]["reasoning"], 41)


class CodexElmUsage(unittest.TestCase):
    def test_custom_provider_has_no_plan_probe_or_reserve(self):
        config = Config()
        config.architect.order = ["codex"]
        config.architect.providers = {"codex": {"args": ELM_ARGS}}
        self.assertFalse(usage.reports_plan_limits(config, "codex"))
        rows = usage.overview(Path("/tmp"), config)
        self.assertEqual(rows[0]["note"], "ELM: tokens counted, no plan limits")
        self.assertEqual(rows[0]["reserve"], {})
        with patch.object(usage, "probe") as probe:
            self.assertEqual(usage.guard(Path("/tmp"), config, "codex", Runner())(), "")
        probe.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class ElmModelList(unittest.TestCase):
    IDS = ["gpt-6.2-sol", "gpt-6-sol", "gpt-5.6-sol", "gpt-4o", "gpt-4o-mini-tts", "whisper-1", "o3",
           "claude-opus-5-5", "Qwen/Qwen3.5-397B-A17B-FP8", "text-embedding-3-large", "omni-moderation-latest",
           "gpt-3.5-turbo-instruct", "meta-llama/Llama-3.3-70B-Instruct", "gpt-realtime-mini", "codex-auto-review", "gpt-5.3-codex"]

    def test_only_chat_models_grouped_by_family_newest_first(self):
        from nightshift.providers.elm import group_models
        self.assertEqual(group_models(self.IDS), [
            {"label": "GPT-6", "models": ["gpt-6.2-sol", "gpt-6-sol"]},
            {"label": "GPT-5", "models": ["gpt-5.6-sol", "gpt-5.3-codex"]},
            {"label": "GPT-4", "models": ["gpt-4o"]},
            {"label": "OpenAI reasoning", "models": ["o3"]},
            {"label": "Claude", "models": ["claude-opus-5-5"]},
            {"label": "Open models", "models": ["meta-llama/Llama-3.3-70B-Instruct", "Qwen/Qwen3.5-397B-A17B-FP8"]},
        ])

    def test_model_list_errors_never_carry_the_key(self):
        import urllib.error
        from nightshift.providers import elm
        secret = "elm-test-secret-value-123"
        error = urllib.error.HTTPError("https://elm.example/models", 401, f"bad key {secret}", {}, None)
        with patch.object(elm, "_read_key", return_value=secret), \
                patch.object(elm.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(RuntimeError) as caught:
                elm.list_models()
        self.assertNotIn(secret, str(caught.exception))
        self.assertIn("401", str(caught.exception))


class CodexTimeoutTraceTests(unittest.TestCase):
    def test_a_timed_out_call_says_how_far_codex_got(self):
        from nightshift.providers.codex import codex_failure
        events = [{"type": "thread.started"}, {"type": "turn.started"},
                  {"type": "item.completed", "item": {"type": "reasoning", "text": "Reading the plan"}},
                  {"type": "error", "message": "stream disconnected before completion: retrying 3/5"}]
        result = Result(["codex"], -9, "\n".join(map(json.dumps, events)), "", True, 900.0)
        failure = codex_failure(result)
        self.assertEqual(failure.kind, "timeout")
        self.assertIn("1 reasoning", str(failure))
        self.assertIn("last error: stream disconnected before completion", str(failure))

    def test_an_error_event_without_a_message_is_quoted_whole(self):
        from nightshift.providers.codex import stream_trace
        trace = stream_trace(json.dumps({"type": "error", "detail": "upstream 504"}))
        self.assertIn("upstream 504", trace)

    def test_a_silent_timeout_says_nothing_was_streamed(self):
        from nightshift.providers.codex import codex_failure
        failure = codex_failure(Result(["codex"], -9, "", "", True, 900.0))
        self.assertEqual(str(failure), "Codex timed out. It streamed nothing before the time ran out.")
