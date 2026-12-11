"""``python -m printlint`` — same as the ``printlint`` command (works when its Scripts/bin folder is not on PATH)."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
