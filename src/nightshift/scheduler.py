import sys
from contextlib import contextmanager
from pathlib import Path

from .errors import NightShiftError


@contextmanager
def run_lock(home: Path):
    """One NightShift command at a time per data directory, released automatically if the process dies."""
    with (home / "run.lock").open("a+") as lock:
        try:
            if sys.platform == "win32":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise NightShiftError("Another NightShift process owns the run lock.", "transient") from exc
        try:
            yield
        finally:
            if sys.platform == "win32":
                import msvcrt
                lock.seek(0)
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass


# ---- the running night: recorded so the terminal and the window can find and stop it ------------

NIGHT_FILE = "night.json"


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    import os
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def record_night(home: Path, log: str = "") -> None:
    import json
    import os
    from .database import timestamp
    path = home / NIGHT_FILE
    staged = path.with_name(NIGHT_FILE + ".tmp")
    staged.write_text(json.dumps({"pid": os.getpid(), "started_at": timestamp(), "log": log}), encoding="utf-8")
    staged.replace(path)


def clear_night(home: Path) -> None:
    import os
    night = _read_night(home)
    if night is not None and night.get("pid") == os.getpid():
        (home / NIGHT_FILE).unlink(missing_ok=True)


def _read_night(home: Path) -> dict | None:
    import json
    try:
        night = json.loads((home / NIGHT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return night if isinstance(night, dict) and isinstance(night.get("pid"), int) else None


def current_night(home: Path) -> dict | None:
    """The night running now, started from the terminal or the window: pid, started_at and log.
    None when nothing is running; a record left by a crashed night counts as nothing."""
    night = _read_night(home)
    return night if night is not None and _alive(night["pid"]) else None


def stop_night(home: Path) -> dict:
    """Ask the running night to stop the way Ctrl+C would: the current step is saved as
    interrupted, the reports are written, and Retry carries on from it."""
    import os
    import signal
    night = current_night(home)
    if night is None:
        raise NightShiftError("No night is running.", "configuration")
    try:
        os.kill(night["pid"], signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGINT)
    except OSError as exc:
        raise NightShiftError(f"Couldn't stop the night (process {night['pid']}): {exc}", "permission") from exc
    return night
