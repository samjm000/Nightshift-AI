import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from nightshift import readiness
from nightshift.config import Config
from nightshift.detection import candidates
from nightshift.git_manager import Git
from nightshift.process import Runner
from nightshift.test_runner import validate


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


class Guesses(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def guess(self, files: dict[str, str]) -> list[tuple[str, str]]:
        for name, text in files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)
        return [(" ".join(item.command), item.kind) for item in candidates(self.root, list(files))]

    def test_javascript_uses_the_lockfile_runner_and_skips_the_npm_placeholder(self):
        self.assertEqual(self.guess({"package.json": json.dumps({"scripts": {"test": "vitest run", "build": "vite build"}}),
                                     "pnpm-lock.yaml": ""}),
                         [("pnpm test", "tests"), ("pnpm run build", "build")])
        placeholder = 'echo "Error: no test specified" && exit 1'
        self.assertEqual(self.guess({"package.json": json.dumps({"scripts": {"test": placeholder}}), "tsconfig.json": "{}"}),
                         [("npx --no-install tsc --noEmit", "build")])

    def test_python_prefers_pytest_and_the_projects_own_environment(self):
        (self.root / ".venv" / "bin").mkdir(parents=True)
        (self.root / ".venv" / "bin" / "python").write_text("")
        python = str(self.root / ".venv" / "bin" / "python")
        self.assertEqual(self.guess({"pyproject.toml": "[tool.pytest.ini_options]\n", "tests/test_app.py": ""}),
                         [(f"{python} -m pytest -q -p no:cacheprovider", "tests"),
                          (f"{python} -m unittest discover -s tests", "tests"),
                          ("nightshift:python-syntax", "build")])

    def test_other_ecosystems(self):
        self.assertEqual(self.guess({"project.godot": "", "tests/test_walk.gd": "extends SceneTree"}),
                         [("nightshift:godot-tests", "tests"), ("nightshift:godot-check", "build")])
        self.assertEqual(self.guess({"project.godot": "", "scripts/player.gd": ""}),
                         [("nightshift:godot-check", "build")])
        self.assertEqual(self.guess({"Cargo.toml": ""})[0], ("cargo test", "tests"))
        self.assertEqual(self.guess({"go.mod": ""})[0], ("go test ./...", "tests"))
        self.assertEqual(self.guess({"Makefile": "build:\n\tcc x.c\ntest: build\n\t./x\n"}), [("make test", "tests")])
        self.assertEqual(self.guess({"README.md": ""}), [])


class Detecting(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-qb", "main")
        git(self.repo, "config", "user.name", "NightShift Tests")
        git(self.repo, "config", "user.email", "test@example.invalid")
        self.home = self.root / "data"
        self.home.mkdir()
        self.config = Config()
        self.config.project.repository = str(self.repo)
        self.config.executor.provider = "aider"

    def commit(self, files: dict[str, str]):
        for name, text in files.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "Change")

    def test_finds_the_tests_that_pass_and_remembers_them(self):
        self.commit({"app.py": "def add(a, b):\n    return a + b\n",
                     "tests/test_app.py": "import unittest\nfrom app import add\n\n"
                                          "class T(unittest.TestCase):\n    def test_add(self):\n"
                                          "        self.assertEqual(add(1, 2), 3)\n"})
        found = readiness.detect(self.config, self.home, Runner())
        self.assertTrue(found["found"], found)
        self.assertEqual((found["label"], found["kind"]), ("unittest", "tests"))
        self.config.validation.commands = [found["command"]]
        self.assertEqual(readiness.baseline(self.config, self.home, Runner())[0], "ok")
        self.assertEqual(git(self.repo, "worktree", "list").count("\n"), 0)

    def test_falls_back_to_a_build_check_when_the_tests_already_fail(self):
        self.commit({"app.py": "def add(a, b):\n    return a - b\n",
                     "tests/test_app.py": "import unittest\nfrom app import add\n\n"
                                          "class T(unittest.TestCase):\n    def test_add(self):\n"
                                          "        self.assertEqual(add(1, 2), 3)\n"})
        found = readiness.detect(self.config, self.home, Runner())
        self.assertEqual((found["label"], found["kind"]), ("Python syntax check", "build"))
        self.assertEqual([item["label"] for item in found["tried"]], ["unittest"])

    def test_nothing_found_says_so(self):
        self.commit({"README.md": "Notes\n"})
        self.assertEqual(readiness.detect(self.config, self.home, Runner()), {"found": False, "tried": []})

    def test_python_syntax_check_names_the_broken_file(self):
        (self.repo / "ok.py").write_text("x = 1\n")
        (self.repo / "broken.py").write_text("def f(:\n")
        result = validate(Runner(), self.repo, [["nightshift:python-syntax"]], 30)[0]
        self.assertFalse(result.ok)
        self.assertIn("broken.py", result.stdout)
        self.assertFalse(list(self.repo.rglob("__pycache__")))

    def test_worktrees_borrow_installed_packages_without_committing_them(self):
        self.commit({"package.json": "{}"})
        (self.repo / "node_modules" / "left-pad").mkdir(parents=True)
        worktree = self.root / "wt"
        git(self.repo, "worktree", "add", "-q", "--detach", str(worktree))
        Git(Runner()).link_dependencies(self.repo, worktree)
        self.assertTrue((worktree / "node_modules" / "left-pad").is_dir())
        self.assertEqual(Git(Runner()).status(worktree), [])

    def test_connecting_another_project_forgets_the_old_check(self):
        import contextlib
        import io
        from nightshift.cli import main
        from nightshift.config import load
        self.commit({"README.md": "x\n"})
        other = self.root / "other"
        other.mkdir()
        git(other, "init", "-qb", "main")
        subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-q",
                        "--allow-empty", "-m", "Start"], cwd=other, check=True)
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--home", str(self.home), "init"])
            main(["--home", str(self.home), "project", "add", "--test", "pytest", str(self.repo)])
            main(["--home", str(self.home), "project", "add", str(self.repo)])
            self.assertEqual(load(self.home / "config.yaml").validation.commands, [["pytest"]])
            main(["--home", str(self.home), "project", "add", str(other)])
        self.assertEqual(load(self.home / "config.yaml").validation.commands, [])


@unittest.skipUnless(shutil.which("godot"), "Godot isn't installed")
class GodotChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "project.godot").write_text('config_version=5\n\n[application]\nconfig/name="T"\n')
        (self.root / "tests").mkdir()

    def test_scene_tree_tests_pass_and_fail_by_exit_code(self):
        (self.root / "tests" / "test_ok.gd").write_text("extends SceneTree\n\nfunc _init():\n\tquit(0)\n")
        result = validate(Runner(), self.root, [["nightshift:godot-tests"]], 120)[0]
        self.assertTrue(result.ok, result.stdout)
        (self.root / "tests" / "test_bad.gd").write_text("extends SceneTree\n\nfunc _init():\n\tquit(1)\n")
        result = validate(Runner(), self.root, [["nightshift:godot-tests"]], 120)[0]
        self.assertFalse(result.ok)
        self.assertIn("FAILED  tests/test_bad.gd", result.stdout)

    def test_script_check_reads_godots_output(self):
        (self.root / "good.gd").write_text("extends Node\n\nfunc f():\n\tpass\n")
        self.assertTrue(validate(Runner(), self.root, [["nightshift:godot-check"]], 120)[0].ok)
        (self.root / "bad.gd").write_text("extends Node\nfunc f(:\n\tpass\n")
        result = validate(Runner(), self.root, [["nightshift:godot-check"]], 120)[0]
        self.assertFalse(result.ok)
        self.assertIn("bad.gd", result.stdout)


    def test_a_changed_script_that_doesnt_parse_is_named_before_the_tests_run(self):
        # As in BeastBorn: main.gd extends a chain; breaking the base makes main.gd fail to load.
        (self.root / "base.gd").write_text("extends Node\n\nfunc greet() -> String:\n\treturn \"hi\"\n")
        (self.root / "main.gd").write_text('extends "res://base.gd"\n\nfunc run() -> String:\n\treturn greet()\n')
        (self.root / "tests" / "test_main.gd").write_text(
            'extends SceneTree\n\nfunc _init():\n\tvar main = load("res://main.gd").new()\n'
            '\tquit(0 if main.run() == "hi" else 1)\n')
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "add", "."], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "base"],
                       cwd=self.root, check=True)
        self.assertTrue(validate(Runner(), self.root, [["nightshift:godot-tests"]], 120)[0].ok)
        (self.root / "base.gd").write_text("extends Node\n\nfunc greet() -> String:\n    return \"hi\"\n\treturn \"x\"\n")
        result = validate(Runner(), self.root, [["nightshift:godot-tests"]], 120)[0]
        self.assertFalse(result.ok)
        self.assertIn("don't parse, so the tests weren't run", result.stdout)
        self.assertIn("\nbase.gd\n", result.stdout)
        self.assertNotIn("FAILED  tests/test_main.gd", result.stdout)


if __name__ == "__main__":
    unittest.main()
