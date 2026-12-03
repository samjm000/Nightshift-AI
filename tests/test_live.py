"""Opt-in smoke tests. Each adapter can be tested independently."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from nightshift.config import ArchitectSettings, ExecutorSettings
from nightshift.errors import NightShiftError
from nightshift.executors.aider import AiderExecutor
from nightshift.inference.lmstudio import list_models
from nightshift.process import Runner
from nightshift.providers.base import ArchitectRequest, Plan
from nightshift.providers.claude import ClaudeArchitect

try:
    import pytest
except ImportError:
    pass
else:
    pytestmark = pytest.mark.live


@unittest.skipUnless(os.environ.get("NIGHTSHIFT_LIVE") == "1", "Set NIGHTSHIFT_LIVE=1 to use real agents")
class LiveAdapters(unittest.TestCase):
    def test_claude(self):
        executable = os.environ.get("NIGHTSHIFT_CLAUDE", "claude")
        if not shutil.which(executable):
            self.skipTest("Claude executable unavailable")
        runner = Runner()
        with tempfile.TemporaryDirectory() as directory:
            result = runner.run([executable, "auth", "status"], Path(directory), 15)
        if not result.ok or not json.loads(result.stdout).get("loggedIn"):
            self.skipTest("Claude login unavailable")
        architect = ClaudeArchitect(ArchitectSettings("claude", 60, executable), runner)
        try:
            decision = architect.decide(ArchitectRequest(
                "Plan to add a one-line hello.txt to a demonstration repository. Return implement.",
                1, [], {},
            ))
        except NightShiftError as exc:
            if exc.kind in {"authentication", "rate_limit", "transient", "timeout"}:
                self.skipTest(f"Claude service unavailable ({exc.kind})")
            raise
        self.assertEqual(decision.status, "implement")
        self.assertIn("hello.txt", decision.plan.files)

    def test_aider(self):
        executable = os.environ.get("NIGHTSHIFT_AIDER", "aider")
        model = os.environ.get("NIGHTSHIFT_TEST_MODEL")
        if not shutil.which(executable) or not model:
            self.skipTest("Aider executable or NIGHTSHIFT_TEST_MODEL unavailable")
        url = os.environ.get("NIGHTSHIFT_TEST_BASE_URL", "http://127.0.0.1:1234/v1")
        try:
            models = list_models(url, os.environ.get("NIGHTSHIFT_INFERENCE_API_KEY"))
        except NightShiftError as exc:
            self.skipTest(f"Inference service unavailable ({exc.kind})")
        if model not in models:
            self.skipTest("Configured test model unavailable")
        settings = ExecutorSettings("aider", model, url, 120, executable)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "hello.txt"
            target.write_text("before\n")
            result = AiderExecutor(settings, Runner()).implement(
                Plan("Update greeting", "Replace the full file content with one line: NightShift ready.", [target.name]),
                root,
            )
            self.assertTrue(result.ok, result.stderr)
            self.assertEqual(target.read_text().strip(), "NightShift ready.")
