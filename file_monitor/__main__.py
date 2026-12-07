"""Allow running the service via `python -m file_monitor`."""

import sys

from file_monitor.cli import main

if __name__ == "__main__":
    sys.exit(main())
