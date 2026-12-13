import tempfile
import unittest
from pathlib import Path

from nightshift.config import ArchitectSettings
from nightshift.executors.architect import (CodexEditor, StructuredEditor, apply_edits, editor_for)
from nightshift.providers.base import Plan
from nightshift.providers.codex_settings import needs_structured_edits


def codex(model):
    return ArchitectSettings(order=["codex"], providers={"codex": {"args": ["--model", model]}})


class StructuredEdits(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "calc.py").write_text("def add(a, b):\n    return a - b\n")
        self.plan = Plan("fix", "fix add", ["calc.py", "test_calc.py"])

    def test_open_models_get_structured_edits_and_gpt_keeps_codex_patching(self):
        self.assertTrue(needs_structured_edits(codex("Qwen/Qwen3.5-397B-A17B-FP8").for_provider("codex")))
        self.assertFalse(needs_structured_edits(codex("gpt-6.2-sol").for_provider("codex")))
        self.assertIsInstance(editor_for("codex", codex("Qwen/Qwen3.5-397B-A17B-FP8"), None), StructuredEditor)
        self.assertIsInstance(editor_for("codex", codex("gpt-6.2-sol"), None), CodexEditor)

    def test_edits_replace_once_and_create_files(self):
        problems = apply_edits([
            {"path": "calc.py", "search": "    return a - b\n", "replace": "    return a + b\n"},
            {"path": "test_calc.py", "search": "", "replace": "from calc import add\n"},
        ], self.plan, self.root)
        self.assertEqual(problems, [])
        self.assertIn("a + b", (self.root / "calc.py").read_text())
        self.assertEqual((self.root / "test_calc.py").read_text(), "from calc import add\n")

    def test_a_bad_edit_applies_nothing(self):
        problems = apply_edits([
            {"path": "calc.py", "search": "    return a - b\n", "replace": "    return a + b\n"},
            {"path": "calc.py", "search": "not there", "replace": "x"},
            {"path": "other.py", "search": "", "replace": "x"},
        ], self.plan, self.root)
        self.assertEqual(len(problems), 2)
        self.assertIn("a - b", (self.root / "calc.py").read_text())
        self.assertFalse((self.root / "other.py").exists())

    def test_the_editor_applies_what_the_model_returns(self):
        editor = StructuredEditor(codex("Qwen/Qwen3.5-397B-A17B-FP8").for_provider("codex"), None)
        prompts = []

        def complete(prompt, schema, images=(), session=None):
            prompts.append(prompt)
            return {"summary": "Fixed add.", "edits": [
                {"path": "calc.py", "search": "a - b", "replace": "a + b"}]}
        editor.architect.complete = complete
        result = editor.implement(self.plan, self.root)
        self.assertTrue(result.ok, result.stderr)
        self.assertEqual(result.stdout, "Fixed add.")
        self.assertIn("=== calc.py ===", prompts[0])
        self.assertIn("(does not exist yet; create it)", prompts[0])
        self.assertIn("a + b", (self.root / "calc.py").read_text())


if __name__ == "__main__":
    unittest.main()
