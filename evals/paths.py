"""Keeps the command-line tools inside this repository."""

from __future__ import annotations

import os
from pathlib import Path

ROOT = os.path.realpath(Path(__file__).parent.parent)


def inside_repo(path: Path) -> Path:
    """The real location of path. Stops if that is outside the repository, also by `..` or a link, so a
    mistyped argument (these tools are also run by coding agents) cannot read or overwrite other files."""
    full = os.path.realpath(path)
    if not full.startswith(ROOT + os.sep):
        raise SystemExit(f"{path} is outside {ROOT}. Copy the file into the repository, or choose a folder there.")
    return Path(full)
