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
