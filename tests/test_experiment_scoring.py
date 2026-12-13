import tempfile
import unittest
from pathlib import Path

from nightshift.experiments import is_pytest, pytest_cases, pytest_files

REPORT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="1" failures="1" skipped="1" tests="6">
<testcase classname="pkg.tests.test_ok" name="test_a" time="0.01"/>
<testcase classname="pkg.tests.test_ok.TestGroup" name="test_b" time="0.01"/>
<testcase classname="pkg.tests.test_mixed" name="test_good" time="0.01"/>
<testcase classname="pkg.tests.test_mixed" name="test_bad" time="0.01"><failure message="assert 1 == 2"/></testcase>
<testcase classname="pkg.tests.test_skip" name="test_later" time="0"><skipped message="later"/></testcase>
<testcase classname="" name="pkg.tests.test_broken" time="0"><error message="collection failure"/></testcase>
</testsuite></testsuites>
"""


class PytestScoringTest(unittest.TestCase):
    def test_recognises_pytest_commands(self):
        self.assertTrue(is_pytest(["/env/bin/python", "-m", "pytest", "-q"]))
        self.assertTrue(is_pytest(["/env/bin/pytest", "-q"]))
        self.assertFalse(is_pytest(["python", "-m", "unittest", "discover"]))
        self.assertFalse(is_pytest(["builtin:godot-tests"]))

    def test_junit_report_gives_per_file_results(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tests = root / "pkg" / "tests"
            tests.mkdir(parents=True)
            for name in ("test_ok", "test_mixed", "test_skip", "test_broken"):
                (tests / f"{name}.py").write_text("")
            report = root / "junit.xml"
            report.write_text(REPORT)
            self.assertEqual(pytest_files(report, root), {
                "pkg/tests/test_ok.py": True,
                "pkg/tests/test_mixed.py": False,
                "pkg/tests/test_skip.py": True,
                "pkg/tests/test_broken.py": False,
            })

    def test_xunit1_file_paths_and_criteria_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            report = root / "junit.xml"
            report.write_text(
                '<testsuites><testsuite>'
                '<testcase classname="test_accept_1_split" file="acceptance_tests/test_accept_1_split.py" name="a"/>'
                '<testcase classname="test_accept_1_split" file="acceptance_tests/test_accept_1_split.py" name="b">'
                '<failure message="no"/></testcase>'
                '<testcase classname="test_accept_1_split" file="acceptance_tests/test_accept_1_split.py" name="c">'
                '<skipped/></testcase>'
                '</testsuite></testsuites>')
            self.assertEqual(pytest_cases(report, root), {"acceptance_tests/test_accept_1_split.py": [2, 3]})
            self.assertEqual(pytest_files(report, root), {"acceptance_tests/test_accept_1_split.py": False})

    def test_missing_or_garbled_report_gives_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(pytest_files(root / "absent.xml", root), {})
            (root / "bad.xml").write_text("<testsuites><testcase")
            self.assertEqual(pytest_files(root / "bad.xml", root), {})


if __name__ == "__main__":
    unittest.main()
