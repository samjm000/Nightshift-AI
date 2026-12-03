import os
import sys

from nightshift.cli import main
from nightshift.launching import configure_bundle_path

if __name__ == "__main__":
    # A windowed app started by double-click has no console: give print() somewhere to go.
    for stream in ("stdout", "stderr"):
        if getattr(sys, stream) is None:
            setattr(sys, stream, open(os.devnull, "w", encoding="utf-8"))
    configure_bundle_path()
    raise SystemExit(main(sys.argv[1:] or ["gui"]))
