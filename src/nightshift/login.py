import os
import shutil
import subprocess
import sys
from pathlib import Path

from .config import ArchitectSettings
from .errors import NightShiftError


def architect_login(settings: ArchitectSettings, home: Path) -> list[str]:
    match settings.provider:
        case "claude":
            return [settings.executable, "auth", "login"]
        case "codex":
            return [settings.executable, "login"]
        case "agy":
            return [settings.executable]
        case "grok":
            profile = home / "provider-homes" / "grok"
            if profile.resolve() != profile:
                raise NightShiftError("Use a local, non-symlinked Grok profile directory.", "permission")
            profile.mkdir(mode=0o700, parents=True, exist_ok=True)
            if sys.platform == "win32":
                return ["cmd.exe", "/c", f"set GROK_HOME={profile}&& {settings.executable} login"]
            return ["env", f"GROK_HOME={profile}", settings.executable, "login"]
        case _:
            raise NightShiftError("The mock architect is ready without authentication.", "configuration")


def open_login_terminal(command: str) -> bool:
    if sys.platform == "darwin":
        args = [
            "osascript", "-e", "on run argv", "-e", 'tell application "Terminal"',
            "-e", "activate", "-e", "do script item 1 of argv", "-e", "end tell", "-e", "end run",
            command,
        ]
    elif sys.platform == "win32":
        # A new console window that stays open after sign-in so any message can be read.
        args = ["cmd.exe", "/c", "start", "NightShift sign-in", "cmd.exe", "/k", command]
    elif (distribution := os.environ.get("WSL_DISTRO_NAME")) and shutil.which("wt.exe"):
        # Windows Terminal treats semicolons as separators in its command line.
        # Pass the shell command in a separate argument and keep terminal errors visible.
        script = 'if ! sh -c "$1"\nthen\n  printf "\\nSign-in failed. Press Enter to close. "\n  read -r reply\nfi'
        args = ["wt.exe", "new-tab", "wsl.exe", "--distribution", distribution, "--cd", "~",
                "--exec", "sh", "-c", script, "nightshift-login", command]
    elif terminal := shutil.which("x-terminal-emulator"):
        args = [terminal, "-e", "sh", "-lc", command]
    else:
        return False
    from .process import own_group
    try:
        subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, **own_group())
    except OSError:
        return False
    return True
