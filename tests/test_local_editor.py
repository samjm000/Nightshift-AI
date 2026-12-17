import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nightshift.config import Config, ExecutorSettings
from nightshift.errors import NightShiftError
from nightshift.executors.aider import AiderExecutor
from nightshift.executors.architect import apply_edits
from nightshift.executors.local import LocalEditor, local_executor, parse_answer
from nightshift.process import Runner
from nightshift.providers.base import Plan
from nightshift.reporting import executor_tokens


def settings(**changes):
    values = dict(provider="aider", model="local/coder", base_url="http://127.0.0.1:1234/v1",
                  timeout_seconds=60, server="openai", context_window=32_768)
    return ExecutorSettings(**(values | changes))


def reply(answer, sent=100, received=20):
    return {"choices": [{"message": {"content": answer if isinstance(answer, str) else json.dumps(answer)}}],
            "usage": {"prompt_tokens": sent, "completion_tokens": received}}


class LocalEditorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "calc.py").write_text("def add(a, b):\n    return a - b\n")
        self.plan = Plan("fix", "Make add add.", ["calc.py"])
        self.editor = LocalEditor(settings(), Runner())
        self.editor.check_model = lambda: None

    def run_with(self, response):
        sent = []

        def fake(url, api_key, timeout, payload=None):
            sent.append((url, payload))
            if isinstance(response, Exception):
                raise response
            return response
        with patch("nightshift.executors.local.request_json", side_effect=fake):
            return self.editor.implement(self.plan, self.root), sent

    def test_the_model_s_edits_are_applied_and_its_tokens_counted(self):
        result, sent = self.run_with(reply({"summary": "Fixed add.", "edits": [
            {"path": "calc.py", "search": "    return a - b", "replace": "    return a + b"}]}, 300, 40))
        self.assertTrue(result.ok, result.stderr)
        self.assertIn("a + b", (self.root / "calc.py").read_text())
        self.assertEqual(executor_tokens(result.stdout), (300, 40))
        url, payload = sent[0]
        self.assertTrue(url.endswith("/chat/completions"))
        self.assertEqual(payload["response_format"]["type"], "json_schema")
        prompt = payload["messages"][1]["content"]
        self.assertIn("=== calc.py ===", prompt)
        self.assertIn("Make add add.", prompt)

    def test_edits_that_dont_match_fail_the_attempt_and_change_nothing(self):
        result, _ = self.run_with(reply({"summary": "x", "edits": [
            {"path": "calc.py", "search": "return a * b", "replace": "return a + b"}]}))
        self.assertFalse(result.ok)
        self.assertIn("search text appears 0 times", result.stderr)
        self.assertIn("a - b", (self.root / "calc.py").read_text())

    def test_a_missed_edit_is_asked_for_again_and_tokens_add_up(self):
        replies = [reply({"summary": "x", "edits": [
                        {"path": "calc.py", "search": "return a * b", "replace": "return a + b"}]}, 300, 40),
                   reply({"summary": "y", "edits": [
                        {"path": "calc.py", "search": "    return a - b", "replace": "    return a + b"}]}, 200, 30)]
        prompts = []

        def fake(url, api_key, timeout, payload=None):
            prompts.append(payload["messages"][1]["content"])
            return replies[len(prompts) - 1]
        with patch("nightshift.executors.local.request_json", side_effect=fake):
            result = self.editor.implement(self.plan, self.root)
        self.assertTrue(result.ok, result.stderr)
        self.assertEqual(len(prompts), 2)
        self.assertIn("need another go", prompts[1])
        self.assertIn("=== calc.py ===", prompts[1])
        self.assertIn("a + b", (self.root / "calc.py").read_text())
        self.assertEqual(executor_tokens(result.stdout), (500, 70))

    def test_an_edit_that_breaks_python_is_sent_back_before_the_tests(self):
        replies = [reply({"summary": "x", "edits": [
                        {"path": "calc.py", "search": "    return a - b", "replace": "return a + b"}]}),
                   reply({"summary": "y", "edits": [
                        {"path": "calc.py", "search": "return a + b", "replace": "    return a + b"}]})]
        prompts = []

        def fake(url, api_key, timeout, payload=None):
            prompts.append(payload["messages"][1]["content"])
            return replies[len(prompts) - 1]
        with patch("nightshift.executors.local.request_json", side_effect=fake):
            result = self.editor.implement(self.plan, self.root)
        self.assertTrue(result.ok, result.stderr)
        self.assertIn("calc.py no longer parses: IndentationError", prompts[1])
        self.assertIn("    2: return a + b", prompts[1])
        self.assertEqual((self.root / "calc.py").read_text(), "def add(a, b):\n    return a + b\n")

    def test_python_that_stays_broken_fails_the_attempt_and_a_file_broken_before_isnt_blamed(self):
        self.plan = Plan("fix", "Make add add.", ["calc.py", "old.py"])
        (self.root / "old.py").write_text("def broken(:\n")
        result, sent = self.run_with(reply({"summary": "x", "edits": [
            {"path": "calc.py", "search": "    return a - b", "replace": "return a + b"},
            {"path": "old.py", "search": "def broken(:", "replace": "def broken(:  # still"}]}))
        self.assertFalse(result.ok)
        self.assertEqual(len(sent), 3)
        self.assertIn("calc.py no longer parses", result.stderr)
        self.assertNotIn("old.py no longer parses", result.stderr)

    def scripted(self, *answers):
        prompts = []

        def fake(url, api_key, timeout, payload=None):
            prompts.append(payload["messages"][1]["content"])
            answer = answers[min(len(prompts), len(answers)) - 1]
            if isinstance(answer, Exception):
                raise answer
            return reply(answer)
        with patch("nightshift.executors.local.request_json", side_effect=fake):
            return self.editor.implement(self.plan, self.root), prompts

    def test_a_retry_carries_the_task_and_the_edits_that_missed(self):
        miss = {"path": "calc.py", "search": "return a * b", "replace": "return a + b"}
        result, prompts = self.scripted({"summary": "x", "edits": [miss]}, {"summary": "y", "edits": [
            {"path": "calc.py", "search": "    return a - b", "replace": "    return a + b"}]})
        self.assertTrue(result.ok, result.stderr)
        self.assertIn("Make add add.", prompts[1])
        self.assertIn('"search": "return a * b"', prompts[1])

    def test_an_edit_left_out_of_the_retry_is_still_owed(self):
        (self.root / "two.py").write_text("x = 1\n")
        self.plan = Plan("fix", "Change both.", ["calc.py", "two.py"])
        result, prompts = self.scripted(
            {"summary": "x", "edits": [{"path": "calc.py", "search": "nope", "replace": "a"},
                                       {"path": "two.py", "search": "nope", "replace": "b"}]},
            {"summary": "y", "edits": [{"path": "calc.py", "search": "    return a - b",
                                        "replace": "    return a + b"}]})
        self.assertFalse(result.ok)
        self.assertIn("to two.py", result.stderr)
        self.assertNotIn("to calc.py", result.stderr)

    def test_an_edit_sent_again_after_it_applied_is_not_applied_twice(self):
        (self.root / "calc.py").write_text("def add(a, b):\n    total = a + b\n    return total\n")
        self.plan = Plan("fix", "x", ["calc.py"])
        insert = {"path": "calc.py", "search": "    total = a + b\n",
                  "replace": "    total = a + b\n    total += 0\n"}
        result, prompts = self.scripted(
            {"summary": "x", "edits": [insert, {"path": "calc.py", "search": "nope", "replace": "z"}]},
            {"summary": "y", "edits": [insert]})
        self.assertEqual((self.root / "calc.py").read_text().count("total += 0"), 1)

    def test_a_server_that_refuses_one_request_fails_the_attempt_not_the_night(self):
        result, _ = self.scripted(NightShiftError("Inference endpoint returned HTTP 400.", "inference"))
        self.assertFalse(result.ok)
        self.assertIn("refused this request", result.stderr)
        with self.assertRaises(NightShiftError):
            self.scripted(NightShiftError("Inference endpoint unavailable or invalid: Connection refused",
                                          "inference"))

    def test_retries_share_the_attempt_s_time(self):
        import time
        self.editor.deadline = time.monotonic() - 1
        result, prompts = self.scripted({"summary": "x", "edits": []})
        self.assertFalse(result.ok)
        self.assertTrue(result.timed_out)
        self.assertEqual(prompts, [])
        self.editor.deadline = None

    def test_re_sending_an_applied_edit_does_not_settle_a_missed_one(self):
        good = {"path": "calc.py", "search": "def add(a, b):", "replace": "def add(a, b):  # adds"}
        miss = {"path": "calc.py", "search": "nope", "replace": "z"}
        result, prompts = self.scripted({"summary": "x", "edits": [good, miss]}, {"summary": "y", "edits": [good]})
        self.assertFalse(result.ok)
        self.assertIn("Edit 2 to calc.py", result.stderr)
        self.assertEqual((self.root / "calc.py").read_text().count("# adds"), 1)

    def test_an_edit_whose_replacement_is_already_in_the_file_is_not_silently_dropped(self):
        (self.root / "calc.py").write_text("def add(a, b):\n    return a - b\n\ndef keep():\n    return a + b\n")
        result, _ = self.scripted({"summary": "x", "edits": [
            {"path": "calc.py", "search": "nowhere", "replace": "    return a + b"}]})
        self.assertFalse(result.ok)

    def test_misses_in_two_files_keep_their_own_problems(self):
        (self.root / "two.py").write_text("x = 1\n")
        self.plan = Plan("fix", "Change both.", ["calc.py", "two.py"])
        result, prompts = self.scripted({"summary": "x", "edits": [
            {"path": "calc.py", "search": "nope-a", "replace": "a"},
            {"path": "two.py", "search": "nope-b", "replace": "b"},
            {"path": "calc.py", "search": "nope-c", "replace": "c"}]})
        self.assertIn('"search": "nope-b"', prompts[1])
        self.assertIn("Edit 2 to two.py", result.stderr)

    def test_spaces_in_a_tab_indented_file_are_left_to_the_indentation_repair(self):
        (self.root / "calc.py").write_text("def add(a, b):\n\tx = a\n\ty = b\n\tz = 0\n\treturn a - b\n")
        result, _ = self.scripted({"summary": "x", "edits": [
            {"path": "calc.py", "search": "\treturn a - b", "replace": "\tc = 1\n    return a + b"}]})
        self.assertTrue(result.ok, result.stderr)

    def test_a_repair_pass_that_resends_the_first_pass_s_edits_does_not_apply_them_twice(self):
        insert = {"path": "calc.py", "search": "def add(a, b):", "replace": "def add(a, b):\n    a = a"}
        self.editor.applied = set()
        first, _ = self.scripted({"summary": "x", "edits": [insert]})
        again, _ = self.scripted({"summary": "y", "edits": [insert]})
        self.editor.applied = None
        self.assertTrue(again.ok, again.stderr)
        self.assertEqual((self.root / "calc.py").read_text().count("a = a"), 1)

    def test_a_real_indentation_error_in_a_tab_file_is_still_sent_back(self):
        (self.root / "calc.py").write_text("def add(a, b):\n\tx = a\n\ty = b\n\tz = 0\n\treturn a - b\n")
        result, prompts = self.scripted({"summary": "x", "edits": [
            {"path": "calc.py", "search": "\treturn a - b", "replace": "\tif a:\n\treturn a - b"}]})
        self.assertFalse(result.ok)
        self.assertIn("no longer parses", prompts[1])

    def test_a_server_unavailable_several_times_running_stops_the_night(self):
        down = NightShiftError("Inference endpoint returned HTTP 502.", "inference")
        first, _ = self.scripted(down)
        second, _ = self.scripted(down)
        self.assertFalse(first.ok)
        self.assertFalse(second.ok)
        with self.assertRaises(NightShiftError):
            self.scripted(down)
        self.editor.unavailable = 0

    def test_an_applied_edit_re_indented_since_is_not_applied_again(self):
        (self.root / "calc.py").write_text("def add(a, b):\n\tx = a\n\ty = b\n\tz = 0\n\treturn a - b\n")
        insert = {"path": "calc.py", "search": "def add(a, b):", "replace": "def add(a, b):\n    w = 1"}
        self.editor.applied = set()
        self.scripted({"summary": "x", "edits": [insert]})
        from nightshift.indentation import repair
        text = (self.root / "calc.py").read_text()
        (self.root / "calc.py").write_text(repair("def add(a, b):\n\tx = a\n\ty = b\n\tz = 0\n", text)[0])
        self.scripted({"summary": "y", "edits": [insert]})
        self.editor.applied = None
        self.assertEqual((self.root / "calc.py").read_text().count("w = 1"), 1)

    def test_no_edits_is_no_change_with_the_model_s_reason(self):
        result, _ = self.run_with(reply({"summary": "Already adds.", "edits": []}))
        self.assertTrue(result.ok)
        self.assertIn("Already adds.", result.stdout)

    def test_a_reply_that_isn_t_edits_fails_the_attempt(self):
        result, _ = self.run_with(reply("I can't do that."))
        self.assertFalse(result.ok)
        self.assertIn("wasn't the edits", result.stderr)
        self.assertEqual(parse_answer('Sure: ```json\n{"summary": "s", "edits": []}\n```')["summary"], "s")

    def test_a_slow_model_times_out_the_attempt_but_a_dead_server_stops_the_night(self):
        result, _ = self.run_with(NightShiftError("Inference endpoint unavailable or invalid: timed out", "inference"))
        self.assertFalse(result.ok)
        self.assertTrue(result.timed_out)
        with self.assertRaises(NightShiftError):
            self.run_with(NightShiftError("Inference endpoint unavailable or invalid: refused", "inference"))

    def test_ollama_gets_its_native_route_with_the_context_size(self):
        self.editor = LocalEditor(settings(server="ollama", base_url="http://127.0.0.1:11434/v1"), Runner())
        self.editor.check_model = lambda: None
        result, sent = self.run_with({"message": {"content": json.dumps({"summary": "s", "edits": []})},
                                      "prompt_eval_count": 5, "eval_count": 2})
        url, payload = sent[0]
        self.assertTrue(url.endswith("/api/chat"))
        self.assertEqual(payload["options"]["num_ctx"], 32_768)
        self.assertEqual(executor_tokens(result.stdout), (5, 2))

    def test_the_setting_chooses_the_editor(self):
        self.assertIsInstance(local_executor(settings(), Runner()), LocalEditor)
        aider = local_executor(settings(editor="aider"), Runner())
        self.assertIsInstance(aider, AiderExecutor)
        self.assertNotIsInstance(aider, LocalEditor)
        self.assertEqual(Config().executor.editor, "nightshift")


class CloseMatches(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.plan = Plan("x", "x", ["mod.py"])
        (self.root / "mod.py").write_text(
            "class Loader:\n"
            "    def load(self, path):\n"
            "        rows = read_csv(path, encoding='utf-8')\n"
            "        rows = [row for row in rows if row]\n"
            "        return normalise(rows)\n"
            "\n"
            "    def save(self, rows, path):\n"
            "        write_csv(path, rows)\n")

    def test_a_search_with_a_small_slip_still_finds_its_lines(self):
        problems = apply_edits([{"path": "mod.py",
                                 "search": "def load(self, path):\n    rows = read_csv(path, encoding=\"utf-8\")\n"
                                           "    rows = [row for row in rows if row]\n    return normalise(rows)",
                                 "replace": "def load(self, path):\n    return normalise(read_csv(path))"}],
                               self.plan, self.root)
        self.assertEqual(problems, [])
        self.assertIn("    def load(self, path):\n        return normalise(read_csv(path))\n\n    def save",
                      (self.root / "mod.py").read_text())

    def test_short_or_unlike_searches_are_not_guessed(self):
        for search in ("rows = read_csv(path, encoding='latin-1')",
                       "def load(self, other):\n    x = 1\n    y = 2\n    return z"):
            self.assertEqual(len(apply_edits([{"path": "mod.py", "search": search, "replace": "x"}],
                                             self.plan, self.root)), 1)


if __name__ == "__main__":
    unittest.main()
