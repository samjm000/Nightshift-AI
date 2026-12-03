"""Keep the computer from sleeping while a night runs, and let it sleep again afterwards.

The display may still turn off; only idle system sleep is held off. Nothing here needs
administrator rights, and the hold ends with the run even if NightShift crashes, because
each mechanism is tied to this process.
"""
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def method() -> str:
    """How this computer will be kept awake, or an empty string if it can't be."""
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        return "caffeinate"
    if sys.platform == "win32":
        return "windows"
    if os.environ.get("WSL_DISTRO_NAME") and shutil.which("powershell.exe"):
        return "wsl"
    if sys.platform.startswith("linux") and shutil.which("systemd-inhibit"):
        return "systemd-inhibit"
    return ""


def describe() -> str:
    return {
        "caffeinate": "macOS stays awake while NightShift runs (caffeinate).",
        "windows": "Windows stays awake while NightShift runs.",
        "wsl": "Windows stays awake while NightShift runs (requested from WSL).",
        "systemd-inhibit": "Linux stays awake while NightShift runs (systemd-inhibit).",
    }.get(method(), "")


@contextmanager
def keep_awake(reason: str = "NightShift is running tasks"):
    """Hold off idle sleep for the duration of the block. Never raises: a run is better than no run."""
    how = method()
    helper = None
    try:
        if how == "caffeinate":
            # -i: no idle sleep; -s: no sleep on AC power; -w: end when this process ends.
            helper = subprocess.Popen(["caffeinate", "-i", "-s", "-w", str(os.getpid())],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)
        elif how == "windows":
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        elif how == "wsl":
            # A Windows-side PowerShell holds the request until it is stopped, or WSL exits.
            script = ("$s='[DllImport(\"kernel32.dll\")]public static extern uint SetThreadExecutionState(uint f);';"
                      "$t=Add-Type -MemberDefinition $s -Name P -Namespace W -PassThru;"
                      "[void]$t::SetThreadExecutionState(0x80000001);"
                      "while($true){Start-Sleep -Seconds 60}")
            helper = subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)
        elif how == "systemd-inhibit":
            helper = subprocess.Popen(["systemd-inhibit", "--what=idle:sleep", "--who=NightShift AI",
                                       f"--why={reason}", "--mode=block", "sleep", "infinity"],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)
    except (OSError, AttributeError):
        helper = None
    try:
        yield how
    finally:
        if helper is not None and helper.poll() is None:
            helper.terminate()
            try:
                helper.wait(timeout=5)
            except subprocess.TimeoutExpired:
                helper.kill()
        if how == "windows":
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
            except (OSError, AttributeError):
                pass
