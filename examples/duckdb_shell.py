"""Equivalent to `uv run krang shell`."""

import sys

from krang.cli import main

if __name__ == "__main__":
    sys.exit(main(["shell", *sys.argv[1:]]))
