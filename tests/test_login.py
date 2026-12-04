import unittest
from unittest.mock import patch

from nightshift.login import open_login_terminal


class LoginTest(unittest.TestCase):
    def test_wsl_terminal_launch_failure(self):
        with (
            patch("nightshift.login.sys.platform", "linux"),
            patch.dict("nightshift.login.os.environ", {"WSL_DISTRO_NAME": "Ubuntu"}),
            patch("nightshift.login.shutil.which", return_value="wt.exe"),
            patch("nightshift.login.subprocess.Popen", side_effect=OSError) as mock_popen,
        ):
            self.assertFalse(open_login_terminal("claude auth login"))
            mock_popen.assert_called_once()
