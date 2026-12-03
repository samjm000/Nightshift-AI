"""Prove a packaged Night Shift AI build works: run the bundled app's engine the way the window
does (a child process with piped output) through a complete mock night.

    python packaging/smoke_test.py "dist/macos/Night Shift AI.app/Contents/MacOS/Night Shift AI"
    python packaging/smoke_test.py "dist/windows/Night Shift AI/Night Shift AI.exe"
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def run(app: str, *args: str) -> str:
    result = subprocess.run([app, *args], capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
    if result.returncode:
        raise SystemExit(f"{' '.join(args)} failed ({result.returncode}):\n{result.stdout}\n{result.stderr}")
    return result.stdout


def main(app: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        demo = json.loads(run(app, "--home", str(Path(directory) / "unused"), "demo"))
        home = Path(demo["home"])
        try:
            run(app, "--home", str(home), "run", "--once")
            status = run(app, "--home", str(home), "status")
            if "completed" not in status:
                raise SystemExit(f"The demo task did not complete:\n{status}")
            ready = json.loads(run(app, "--home", str(home), "ready", "--json"))
            print(f"Packaged app works: demo night completed, {len(ready)} readiness checks reported.")
        finally:
            shutil.rmtree(home.parent, ignore_errors=True)


if __name__ == "__main__":
    main(sys.argv[1])
