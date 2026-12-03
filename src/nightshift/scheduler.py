import fcntl
from contextlib import contextmanager
from pathlib import Path

from .errors import NightShiftError


@contextmanager
def run_lock(home: Path):
    with (home / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise NightShiftError("Another NightShift process owns the run lock.", "transient") from exc
        yield
