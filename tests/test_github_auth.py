import os
import tempfile
import unittest
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch

from nightshift.errors import NightShiftError
from nightshift.github_auth import GitHubDeviceLogin, check_github_account, require_github_cli
from nightshift.git_manager import Git
from nightshift.process import Result, Runner


def result(exit_code=0, stdout="", stderr=""):
    return Result([], exit_code, stdout, stderr, False, 0)


class GitHubAuthTests(unittest.TestCase):
    def test_missing_cli_has_ubuntu_install_instructions(self):
        with (patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu-24.04"}),
              patch("nightshift.github_auth.find_github_cli", return_value=None)):
            with self.assertRaisesRegex(NightShiftError, "sudo apt install gh"):
                require_github_cli()

    def test_existing_login_is_verified_without_writing_global_git_settings(self):
        runner = Runner()
        with (patch("nightshift.github_auth.require_github_cli", return_value="/tools/gh"),
              patch.dict(os.environ, {"GH_CONFIG_DIR": "/custom/gh", "GIT_CONFIG_GLOBAL": "/custom/git"}),
              patch.object(runner, "run", return_value=result(stdout="demo-user\n")) as run):
            self.assertEqual(check_github_account(runner, Path("/tmp")), "demo-user")
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["/tools/gh", "api", "--hostname", "github.com", "user", "--jq", ".login"])
        self.assertEqual(run.call_args.kwargs["env"]["GH_CONFIG_DIR"], "/custom/gh")
        self.assertEqual(run.call_args.kwargs["env"]["GIT_CONFIG_GLOBAL"], "/custom/git")

    def test_missing_account_skips_git_setup(self):
        runner = Runner()
        with (patch("nightshift.github_auth.require_github_cli", return_value="/tools/gh"),
              patch.object(runner, "run", return_value=result(
                  4, stderr="To get started with GitHub CLI, please run: gh auth login",
              )) as run):
            self.assertIsNone(check_github_account(runner, Path("/tmp")))
            run.assert_called_once()

    def test_git_uses_same_credentials_environment_as_sign_in(self):
        runner = Runner()
        with (patch.dict(os.environ, {"GH_CONFIG_DIR": "/custom/gh", "GIT_CONFIG_GLOBAL": "/custom/git"}),
              patch("nightshift.git_manager.find_github_cli", return_value="/private tools/gh") as tool,
              patch.object(runner, "run", return_value=result()) as run):
            Git(runner, Path("/nightshift-home")).fetch_origin(Path("/tmp"))
        tool.assert_called_once_with(Path("/nightshift-home"))
        self.assertIn("credential.https://github.com.helper=!'/private tools/gh' auth git-credential",
                      run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["env"]["GH_CONFIG_DIR"], "/custom/gh")
        self.assertEqual(run.call_args.kwargs["env"]["GIT_CONFIG_GLOBAL"], "/custom/git")
        self.assertEqual(run.call_args.kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")

    def test_device_code_arrives_without_terminal_or_browser(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            gh = home / "gh"
            gh.write_text(
                "#!/bin/sh\n"
                '[ "$*" = "auth login --hostname github.com --web --git-protocol https" ] || exit 2\n'
                "[ ! -t 0 ] || exit 3\n"
                "printf 'One-time code (AB12-' >&2\n"
                "sleep 0.05\n"
                "printf 'CD34) copied to clipboard\\n' >&2\n"
                "while [ ! -f authorized ]; do sleep 0.05; done\n",
            )
            gh.chmod(0o700)
            with patch("nightshift.github_auth.require_github_cli", return_value=str(gh)):
                flow = GitHubDeviceLogin(home)
            try:
                deadline = monotonic() + 4
                while flow.code is None and monotonic() < deadline:
                    self.assertIsNone(flow.poll())
                    sleep(0.01)
                self.assertEqual(flow.code, "AB12-CD34")
                (home / "authorized").touch()
                status = flow.poll()
                while status is None and monotonic() < deadline:
                    sleep(0.01)
                    status = flow.poll()
                self.assertEqual(status, 0)
            finally:
                flow.cancel()
