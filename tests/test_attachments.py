import base64
import json
import struct
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch

from nightshift import attachments
from nightshift.config import ArchitectSettings
from nightshift.errors import NightShiftError
from nightshift.process import Result, Runner
from nightshift.providers import antigravity
from nightshift.providers.base import ArchitectRequest
from nightshift.providers.claude import ClaudeArchitect
from nightshift.providers.codex import CodexArchitect
from nightshift.providers.contract import build_prompt

import test_webapp

PLAN = {"status": "implement", "summary": "Match the mock-up", "instructions": "Move the button", "files": ["ui.py"]}


def png() -> bytes:
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * 4 for _ in range(4))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class TaskAttachments(unittest.TestCase):
    # A connected window bridge, without re-running the window's own tests.
    setUp = test_webapp.WindowBridge.setUp
    connect = test_webapp.WindowBridge.connect

    def files(self):
        folder = self.home.parent / "picked"
        folder.mkdir(exist_ok=True)
        (folder / "mockup.png").write_bytes(png())
        (folder / "notes.md").write_text("The shop sells potions.\n", encoding="utf-8")
        return folder

    def test_files_travel_with_their_own_task(self):
        self.connect()
        folder = self.files()
        added = self.api.add_task("Redesign the shop", [str(folder / "mockup.png"), str(folder / "notes.md")])
        self.assertTrue(added["ok"], added["message"])
        other = self.api.add_task("Fix the save button")
        task_id = added["task_id"]
        details = self.api.task_details(task_id)
        self.assertEqual([(f["name"], f["kind"]) for f in details["attachments"]],
                         [("mockup.png", "image"), ("notes.md", "text")])
        rows = {row["id"]: row for row in self.api.state("")["tasks"]}
        self.assertEqual((rows[task_id]["attachments"], rows[other["task_id"]]["attachments"]), (2, 0))
        # The task keeps its own copy, so the original can move.
        (folder / "mockup.png").unlink()
        text, images = attachments.for_prompt(self.home, task_id, self.api.db.get(task_id).report["attachments"])
        self.assertIn("The shop sells potions.", text)
        self.assertEqual([label for label, _ in images], ["mockup.png"])
        # Same name again gets its own name, and removing one leaves the other.
        (folder / "mockup.png").write_bytes(png())
        self.assertTrue(self.api.attach_files(task_id, [str(folder / "mockup.png")])["ok"])
        self.assertIn("mockup-2.png", [f["name"] for f in self.api.task_details(task_id)["attachments"]])
        self.assertTrue(self.api.detach_file(task_id, "mockup.png")["ok"])
        self.assertEqual([f["name"] for f in self.api.task_details(task_id)["attachments"]], ["notes.md", "mockup-2.png"])
        self.assertTrue(self.api.remove_task(task_id)["ok"])
        self.assertFalse(attachments.folder(self.home, task_id).exists())

    def test_a_bad_file_adds_nothing(self):
        self.connect()
        folder = self.files()
        (folder / "song.mp3").write_bytes(b"x")
        result = self.api.add_task("Add music", [str(folder / "mockup.png"), str(folder / "song.mp3")])
        self.assertFalse(result["ok"])
        self.assertIn("attach pictures", result["message"])
        self.assertEqual(self.api.state("")["tasks"], [])
        self.assertEqual(list((self.home / "attachments").glob("*/*")), [])

    def test_started_tasks_keep_their_attachments(self):
        self.connect()
        folder = self.files()
        task_id = self.api.add_task("Redesign the shop", [str(folder / "mockup.png")])["task_id"]
        self.api.db.update(self.api.db.get(task_id), attempts=1)
        self.assertFalse(self.api.attach_files(task_id, [str(folder / "notes.md")])["ok"])
        self.assertFalse(self.api.detach_file(task_id, "mockup.png")["ok"])


class AttachmentRules(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_limits(self):
        big = self.root / "huge.png"
        big.write_bytes(b"\0" * (attachments.MAX_IMAGE_BYTES + 1))
        with self.assertRaisesRegex(NightShiftError, "up to 5 MB"):
            attachments.attach(self.root, "t", [], big)
        text = self.root / "long.txt"
        text.write_text("x" * (attachments.MAX_TEXT_BYTES + 1))
        with self.assertRaisesRegex(NightShiftError, "up to 64 KB"):
            attachments.attach(self.root, "t", [], text)
        small = self.root / "a.png"
        small.write_bytes(png())
        with self.assertRaisesRegex(NightShiftError, "up to 10"):
            attachments.attach(self.root, "t", [{"name": str(n)} for n in range(10)], small)

    def test_zip_shows_text_and_pictures_and_lists_the_rest(self):
        bundle = self.root / "level.zip"
        with zipfile.ZipFile(bundle, "w") as zipped:
            zipped.writestr("level/player.gd", "extends CharacterBody2D\n")
            zipped.writestr("level/map.png", png())
            zipped.writestr("level/music.ogg", b"\0" * 100)
            zipped.writestr("../../escape.txt", "outside")
            zipped.writestr("__MACOSX/level/._player.gd", "junk")
        entry = attachments.attach(self.root, "t", [], bundle)
        self.assertEqual(entry["kind"], "archive")
        self.assertEqual([(m["path"], m["kind"]) for m in entry["members"]],
                         [("level/player.gd", "text"), ("level/map.png", "image"), ("level/music.ogg", "other")])
        self.assertFalse((self.root / "escape.txt").exists())
        self.assertFalse(any("escape" in str(path) for path in self.root.rglob("*")))
        text, images = attachments.for_prompt(self.root, "t", [entry])
        self.assertIn("extends CharacterBody2D", text)
        self.assertIn("level/music.ogg (not shown)", text)
        self.assertEqual([label for label, _ in images], ["level.zip: level/map.png"])
        attachments.detach(self.root, "t", [entry], "level.zip")
        self.assertEqual(list(attachments.folder(self.root, "t").iterdir()), [])

    def test_a_broken_zip_is_refused(self):
        bundle = self.root / "broken.zip"
        bundle.write_bytes(b"PK not a zip")
        with self.assertRaisesRegex(NightShiftError, "couldn't open the zip"):
            attachments.attach(self.root, "t", [], bundle)
        self.assertEqual(list(attachments.folder(self.root, "t").iterdir()), [])

    def test_file_picker_filter_is_one_pywebview_accepts(self):
        from webview.util import parse_file_type
        from nightshift.webapp.api import ATTACHMENT_FILTER
        _, patterns = parse_file_type(ATTACHMENT_FILTER)
        self.assertIn("*.zip", patterns.split(";"))
        self.assertIn("*.png", patterns.split(";"))

    def test_antigravity_rules_are_merged_into_its_settings(self):
        settings = self.root / ".gemini" / "antigravity-cli" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"trustedWorkspaces": ["/Users/me"], "permissions": {"deny": ["custom(*)"]}}))
        self.assertEqual(antigravity.settings_profile(self.root), "")
        self.assertEqual(antigravity.apply_rules("editing", self.root), "editing")
        saved = json.loads(settings.read_text())
        self.assertEqual(saved["trustedWorkspaces"], ["/Users/me"])
        self.assertIn("custom(*)", saved["permissions"]["deny"])
        self.assertEqual(antigravity.apply_rules("planning", self.root), "planning")
        self.assertEqual(len(saved["permissions"]["deny"]), len(set(saved["permissions"]["deny"])))
        settings.write_text("{not json")
        with self.assertRaisesRegex(NightShiftError, "expected format"):
            antigravity.apply_rules("editing", self.root)

    def test_video_without_ffmpeg_says_how_to_get_it(self):
        video = self.root / "bug.mp4"
        video.write_bytes(b"not really a video")
        with patch("shutil.which", return_value=None), self.assertRaisesRegex(NightShiftError, "brew install ffmpeg"):
            attachments.attach(self.root, "t", [], video)
        self.assertFalse((attachments.folder(self.root, "t") / "bug.mp4").exists())

    def test_prompt_names_pictures_but_never_their_paths(self):
        request = ArchitectRequest("Match the mock-up", 1, [], {}, images=[("mockup.png", "/Users/me/secret/mockup.png")])
        shown = build_prompt(request, images_shown=True)
        self.assertIn("mockup.png", shown)
        self.assertIn("follow this message", shown)
        self.assertNotIn("/Users/me", shown)
        self.assertIn("can't be shown", build_prompt(request))


class ArchitectsSeePictures(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.image = Path(temp.name) / "mockup.png"
        self.image.write_bytes(png())
        self.request = ArchitectRequest("Match the mock-up", 1, [], {}, images=[("mockup.png", str(self.image))])

    def test_claude_streams_the_pictures_with_the_prompt(self):
        runner = Runner()
        adapter = ClaudeArchitect(ArchitectSettings("claude", executable="claude"), runner)
        adapter.checked = True

        def response(argv, cwd, _timeout, **kwargs):
            self.assertEqual(argv[argv.index("--input-format") + 1], "stream-json")
            self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
            self.assertEqual(argv[argv.index("--tools") + 1], "")
            message = json.loads(kwargs["input_text"])
            text, image = message["message"]["content"]
            self.assertIn("mockup.png", text["text"])
            self.assertEqual(image["source"]["media_type"], "image/png")
            self.assertEqual(base64.b64decode(image["source"]["data"]), png())
            events = [{"type": "system"}, {"type": "result", "is_error": False, "structured_output": PLAN}]
            return Result(argv, 0, "\n".join(json.dumps(event) for event in events), "", False, 0)

        with patch.object(runner, "run", side_effect=response):
            self.assertEqual(adapter.decide(self.request).plan.files, ["ui.py"])

    def test_claude_without_pictures_sends_plain_text_and_reports_plan_usage(self):
        runner = Runner()
        adapter = ClaudeArchitect(ArchitectSettings("claude", executable="claude"), runner)
        adapter.checked = True
        readings = []
        adapter.on_usage = readings.append
        limits = {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
            "five_hour": {"utilization": 0.42, "resetsAt": 1796836200},
            "seven_day": {"utilization": 0.9, "resetsAt": 1796932800}}}}

        def response(argv, cwd, _timeout, **kwargs):
            self.assertNotIn("--input-format", argv)
            self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
            self.assertIn("Fix it", kwargs["input_text"])
            stdout = "\n".join(json.dumps(event) for event in (
                limits, {"type": "result", "structured_output": PLAN}))
            return Result(argv, 0, stdout, "", False, 0)

        with patch.object(runner, "run", side_effect=response):
            adapter.decide(ArchitectRequest("Fix it", 1, [], {}))
        self.assertEqual(readings, [{"windows": {"five_hour": {"used": 42.0, "resets_at": 1796836200},
                                                 "weekly": {"used": 90.0, "resets_at": 1796932800}}}])

    def test_codex_attaches_each_picture(self):
        runner = Runner()
        adapter = CodexArchitect(ArchitectSettings("codex", executable="codex"), runner)
        adapter.checked = True

        def response(argv, cwd, _timeout, **kwargs):
            self.assertIn(f"--image={self.image}", argv)
            self.assertEqual(argv[-1], "-")
            self.assertIn("follow this message", kwargs["input_text"])
            Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(PLAN))
            return Result(argv, 0, "", "", False, 0)

        with patch.object(runner, "run", side_effect=response):
            self.assertEqual(adapter.decide(self.request).plan.files, ["ui.py"])


if __name__ == "__main__":
    unittest.main()
