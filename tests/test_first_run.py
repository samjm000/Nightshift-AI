import contextlib
import hashlib
import io
import json
import shutil
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from nightshift.cli import main
from nightshift.database import Database
from nightshift.errors import NightShiftError
from nightshift.launching import worker_command
from nightshift.managed_tools import install_binary, install_github_cli, managed_github_cli
from nightshift.tasks import State


def release_archive() -> bytes:
    payload = b"#!/bin/sh\nprintf 'test binary\\n'\n"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        entry = tarfile.TarInfo("gh_release/bin/gh")
        entry.size = len(payload)
        archive.addfile(entry, io.BytesIO(payload))
    return buffer.getvalue()


class FirstRun(unittest.TestCase):
    def test_demo_runs_in_an_isolated_home(self):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            personal = Path(directory) / "personal"
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(["--home", str(personal), "demo"]), 0)
            self.assertFalse(personal.exists())
            demo = json.loads(output.getvalue())
            home = Path(demo["home"])
            self.addCleanup(shutil.rmtree, home.parent)
            db = Database(home / "queue.sqlite3")
            self.assertEqual(db.get(demo["task_id"]).status, State.PENDING)
            self.assertEqual(main(["--home", str(home), "run", "--once"]), 0)
            completed = db.get(demo["task_id"])
            self.assertEqual(completed.status, State.COMPLETED)
            self.assertIsNotNone(completed.commit_sha)
            self.assertEqual(len(completed.report["steps"]), 2)

    def test_packaged_worker_uses_the_bundle_executable(self):
        args = ["run", "--once"]
        with patch.object(sys, "frozen", True, create=True):
            command, env = worker_command(Path("/tmp/demo"), args)
        self.assertEqual(command, [sys.executable, "--home", "/tmp/demo", *args])
        self.assertEqual(env["PYINSTALLER_RESET_ENVIRONMENT"], "1")
        self.assertEqual(worker_command(Path("/tmp/demo"), args)[0][1:3], ["-m", "nightshift.cli"])

    def test_managed_github_cli_installs_only_the_verified_binary_once(self):
        data = release_archive()
        digest = hashlib.sha256(data).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            with (patch("nightshift.managed_tools.shutil.which", return_value=None),
                  patch("nightshift.managed_tools.github_asset", return_value=("https://github.com/test.tar.gz", digest)),
                  patch("nightshift.managed_tools.build_opener") as opener):
                opener.return_value.open.return_value = io.BytesIO(data)
                executable = Path(install_github_cli(home))
                self.assertEqual(install_github_cli(home), str(executable))
                opener.return_value.open.assert_called_once()
            self.assertEqual(executable, managed_github_cli(home))
            self.assertEqual([item.name for item in executable.parent.iterdir()], ["gh"])
            self.assertEqual(executable.stat().st_mode & 0o777, 0o700)

    def test_bad_digest_leaves_no_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            with (patch("nightshift.managed_tools.shutil.which", return_value=None),
                  patch("nightshift.managed_tools.github_asset", return_value=("https://github.com/test.tar.gz", "0" * 64)),
                  patch("nightshift.managed_tools.build_opener") as opener):
                opener.return_value.open.return_value = io.BytesIO(release_archive())
                with self.assertRaisesRegex(NightShiftError, "SHA-256"):
                    install_github_cli(home)
            self.assertFalse(managed_github_cli(home).exists())

    def test_macos_archive_extracts_only_the_binary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "release.zip"
            with zipfile.ZipFile(archive, "w") as release:
                release.writestr("gh_macos/bin/gh", b"test executable")
                release.writestr("gh_macos/share/README", b"irrelevant")
            dest = root / "gh"
            install_binary(archive, dest, zipped=True)
            self.assertEqual(dest.read_bytes(), b"test executable")
            self.assertFalse((root / "gh_macos").exists())
