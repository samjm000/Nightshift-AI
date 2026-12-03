import os
import sys
from pathlib import Path


def configure_bundle_path() -> None:
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return
    home = Path.home()
    additions = [home / ".local" / "bin", home / ".grok" / "bin", Path("/opt/homebrew/bin"),
                 Path("/usr/local/bin"), Path("/usr/bin"), Path("/bin")]
    current = [entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
    os.environ["PATH"] = os.pathsep.join(dict.fromkeys([*current, *(str(path) for path in additions if path.is_dir())]))


def worker_command(home: Path, args: list[str]) -> tuple[list[str], dict[str, str]]:
    command = [sys.executable]
    environment = os.environ.copy()
    if getattr(sys, "frozen", False):
        environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    else:
        command.extend(["-m", "nightshift.cli"])
    return [*command, "--home", str(home), *args], environment
