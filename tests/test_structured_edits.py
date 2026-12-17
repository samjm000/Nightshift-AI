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

    def test_a_bad_edit_is_reported_and_the_rest_still_apply(self):
        problems = apply_edits([
            {"path": "calc.py", "search": "    return a - b\n", "replace": "    return a + b\n"},
            {"path": "calc.py", "search": "not there", "replace": "x"},
            {"path": "other.py", "search": "", "replace": "x"},
        ], self.plan, self.root)
        self.assertEqual(len(problems), 1)
        self.assertIn("Edit 2 to calc.py", problems[0])
        self.assertIn("a + b", (self.root / "calc.py").read_text())
        self.assertFalse((self.root / "other.py").exists())

    def test_edits_survive_whitespace_slips_and_skip_files_outside_the_plan(self):
        (self.root / "calc.py").write_text("class Calc:\n    def add(self, a, b):\n        return a - b\n\n"
                                           "    def sub(self, a, b):\n        return a - b\n")
        skipped = []
        problems = apply_edits([
            # Copied without the class's indentation and with a trailing space.
            {"path": "calc.py", "search": "def add(self, a, b): \n    return a - b",
             "replace": "def add(self, a, b):\n    total = a + b\n    return total"},
            {"path": "other.py", "search": "", "replace": "x"},
        ], self.plan, self.root, skipped)
        self.assertEqual(problems, [])
        self.assertEqual((self.root / "calc.py").read_text(),
                         "class Calc:\n    def add(self, a, b):\n        total = a + b\n        return total\n\n"
                         "    def sub(self, a, b):\n        return a - b\n")
        self.assertEqual(len(skipped), 1)
        self.assertFalse((self.root / "other.py").exists())
        # Two loose matches: ambiguous, so nothing applies, and the problem says how to fix it.
        (self.root / "calc.py").write_text("    x = 1\n        x = 1\n")
        problems = apply_edits([{"path": "calc.py", "search": "x = 1 ", "replace": "y"}], self.plan, self.root)
        self.assertEqual(len(problems), 1)
        self.assertEqual((self.root / "calc.py").read_text(), "    x = 1\n        x = 1\n")

    def test_edits_that_miss_are_asked_for_again_within_the_attempt(self):
        editor = StructuredEditor(codex("Qwen/Qwen3.5-397B-A17B-FP8").for_provider("codex"), None)
        (self.root / "calc.py").write_text("def add(a, b):\n    return a - b\n\ndef sub(a, b):\n    return a + b\n")
        prompts = []
        answers = [
            {"summary": "Fixed both.", "edits": [
                {"path": "calc.py", "search": "def add(a, b):\n    return a - b", "replace": "def add(a, b):\n    return a + b"},
                {"path": "calc.py", "search": "return b + a", "replace": "return a - b"}]},
            {"summary": "Fixed sub.", "edits": [
                {"path": "calc.py", "search": "def sub(a, b):\n    return a + b", "replace": "def sub(a, b):\n    return a - b"}]},
        ]

        def complete(prompt, schema, images=(), session=None):
            prompts.append(prompt)
            return answers[len(prompts) - 1]
        editor.architect.complete = complete
        result = editor.implement(self.plan, self.root)
        self.assertTrue(result.ok, result.stderr)
        self.assertEqual(len(prompts), 2)
        self.assertIn("Edit 2 to calc.py", prompts[1])
        # The retry shows the file with the first edit already in it, and only the file that missed.
        self.assertIn("def add(a, b):\n    return a + b", prompts[1])
        self.assertNotIn("=== test_calc.py", prompts[1])
        self.assertEqual((self.root / "calc.py").read_text(),
                         "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n")

    def test_edits_that_keep_missing_fail_after_the_retries(self):
        editor = StructuredEditor(codex("Qwen/Qwen3.5-397B-A17B-FP8").for_provider("codex"), None)
        prompts = []

        def complete(prompt, schema, images=(), session=None):
            prompts.append(prompt)
            return {"summary": "x", "edits": [{"path": "calc.py", "search": "nowhere", "replace": "y"}]}
        editor.architect.complete = complete
        result = editor.implement(self.plan, self.root)
        self.assertFalse(result.ok)
        self.assertEqual(len(prompts), 3)
        self.assertIn("appears 0 times", result.stderr)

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

    def test_editors_see_files_the_instructions_refer_to(self):
        from nightshift.executors.architect import with_files
        (self.root / "src").mkdir()
        (self.root / "src" / "helpers.py").write_text("def helper():\n    return 1\n")
        plan = Plan("copy", "Copy src/helpers.py into calc.py, matching README.md (which isn't there).",
                    ["calc.py"])
        prompt = with_files("Do it.", plan, self.root, "Here are the files.")
        self.assertIn("=== src/helpers.py (for reference only: read it, don't edit it) ===", prompt)
        self.assertIn("def helper()", prompt)
        self.assertNotIn("README.md (for reference", prompt)
        self.assertEqual(prompt.count("=== calc.py ==="), 1)


class FileOperations(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "pkg" / "sub").mkdir(parents=True)
        (self.root / "pkg" / "a.py").write_text("a\n")
        (self.root / "pkg" / "sub" / "b.py").write_text("b\n")

    def files(self, folder):
        return sorted(str(path.relative_to(self.root)) for path in (self.root / folder).rglob("*") if path.is_file())

    def test_operations_copy_move_and_delete_files_and_folders(self):
        from nightshift.file_operations import apply_operations
        touched, problems = apply_operations(self.root, [
            {"action": "copy", "from": "pkg/a.py", "to": "copy/a.py"},
            {"action": "move", "from": "pkg", "to": "lib"},
            {"action": "delete", "from": "copy/a.py", "to": ""},
        ], self.files, lambda name: True)
        self.assertEqual(problems, [])
        self.assertEqual(touched, {"copy/a.py", "lib/a.py", "lib/sub/b.py", "pkg/a.py", "pkg/sub/b.py"})
        self.assertFalse((self.root / "pkg").exists())
        self.assertFalse((self.root / "copy").exists())
        self.assertEqual((self.root / "lib" / "sub" / "b.py").read_text(), "b\n")
        # Done again (a later attempt on the step), a move that already happened changes nothing.
        self.assertEqual(apply_operations(self.root, [{"action": "move", "from": "pkg", "to": "lib"}],
                                          self.files, lambda name: True), (set(), []))

    def test_a_moved_package_leaves_no_cache_folder_behind(self):
        from nightshift.file_operations import apply_operations
        for folder in (self.root / "pkg" / "__pycache__", self.root / "pkg" / "sub" / "__pycache__"):
            folder.mkdir()
            (folder / "a.cpython-311.pyc").write_bytes(b"x")
        tracked = lambda folder: [name for name in self.files(folder) if "__pycache__" not in name]
        touched, problems = apply_operations(self.root, [{"action": "move", "from": "pkg", "to": "lib"}],
                                             tracked, lambda name: True)
        self.assertEqual(problems, [])
        self.assertFalse((self.root / "pkg").exists())

    def test_an_operation_onto_itself_is_a_problem_not_a_crash(self):
        from nightshift.file_operations import apply_operations
        touched, problems = apply_operations(self.root, [{"action": "move", "from": "pkg/a.py", "to": "pkg/a.py"}],
                                             self.files, lambda name: True)
        self.assertEqual(touched, set())
        self.assertIn("the same path", problems[0])

    def test_a_repeated_copy_keeps_the_edits_made_to_the_copy(self):
        from nightshift.file_operations import apply_operations
        (self.root / "copy.py").write_text("edited\n")
        touched, problems = apply_operations(self.root, [{"action": "copy", "from": "pkg/a.py", "to": "copy.py"}],
                                             self.files, lambda name: True, done={"copy.py"})
        self.assertEqual(problems, [])
        self.assertEqual((self.root / "copy.py").read_text(), "edited\n")

    def test_a_plan_s_size_counts_files_its_operations_create(self):
        from nightshift.executors.aider import operation_source
        plan = Plan("s", "i", ["lib/a.py"], [{"action": "copy", "from": "pkg", "to": "lib"}])
        self.assertEqual(operation_source(plan, "lib/a.py"), "pkg/a.py")

    def test_operations_that_fail_part_way_are_undone(self):
        from unittest.mock import patch
        from nightshift.file_operations import apply_operations
        (self.root / "pkg" / "b.py").write_text("bee\n")
        before = (self.root / "pkg" / "a.py").read_text()
        real = __import__("shutil").copyfile
        calls = []

        def flaky(source, target, **options):
            calls.append(target)
            if str(target).endswith("lib/b.py"):
                raise OSError("disk full")
            return real(source, target, **options)
        with patch("nightshift.file_operations.shutil.copyfile", side_effect=flaky):
            touched, problems = apply_operations(self.root, [
                {"action": "move", "from": "pkg/a.py", "to": "lib/a.py"},
                {"action": "move", "from": "pkg/b.py", "to": "lib/b.py"}], self.files, lambda name: True)
        self.assertEqual(touched, set())
        self.assertIn("undone", problems[0])
        self.assertEqual((self.root / "pkg" / "a.py").read_text(), before)
        self.assertEqual((self.root / "pkg" / "b.py").read_text(), "bee\n")
        self.assertFalse((self.root / "lib" / "a.py").exists())
        self.assertFalse((self.root / "lib").exists())

    def test_undoing_operations_removes_files_they_created_even_after_moving_them(self):
        from unittest.mock import patch
        from nightshift.file_operations import apply_operations
        real = __import__("shutil").copyfile

        def flaky(source, target, **options):
            if str(target).endswith("boom.py"):
                raise OSError("disk full")
            return real(source, target, **options)
        with patch("nightshift.file_operations.shutil.copyfile", side_effect=flaky):
            touched, problems = apply_operations(self.root, [
                {"action": "copy", "from": "pkg/a.py", "to": "new/b.py"},
                {"action": "move", "from": "new/b.py", "to": "c.py"},
                {"action": "copy", "from": "pkg/a.py", "to": "boom.py"}], self.files, lambda name: True)
        self.assertIn("undone", problems[0])
        self.assertFalse((self.root / "new").exists())
        self.assertFalse((self.root / "c.py").exists())

    def test_a_bad_operation_does_nothing(self):
        from nightshift.file_operations import apply_operations
        touched, problems = apply_operations(self.root, [
            {"action": "delete", "from": "pkg/a.py", "to": ""},
            {"action": "copy", "from": "../outside", "to": "x"},
            {"action": "copy", "from": "nowhere.py", "to": "x.py"},
            {"action": "copy", "from": "pkg/a.py", "to": ".env"},
        ], self.files, lambda name: not name.startswith(".env"))
        self.assertEqual(touched, set())
        self.assertEqual(len(problems), 3)
        self.assertTrue((self.root / "pkg" / "a.py").exists())

