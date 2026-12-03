import sys

from nightshift.cli import main
from nightshift.launching import configure_bundle_path

if __name__ == "__main__":
    configure_bundle_path()
    raise SystemExit(main(sys.argv[1:] or ["gui"]))
