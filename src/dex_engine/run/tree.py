"""What is uncommitted in an instance's tree, and what changed in it between two looks."""

import hashlib
import os
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath

from dex_engine.run.git import Change, Git

__all__ = ["changed", "marks", "uncommitted"]

# Not `.claude/`: what an owner's own rules hide there is Claude Code's, never the engine's.
_ENGINE_WRITES = ("corpus", "enrichment", "inbox", "media", "state", "wiki")


def uncommitted(git: Git) -> dict[str, Change]:
    """Every uncommitted path, those the owner's own ignore rules hide included.

    Git answers for the whole tree by every rule on the machine, and an owner
    who ignores ``*.zip`` everywhere would never see a dead run's
    ``media/a.zip``. So the directories the engine writes are asked about
    again by the instance's rules alone. Of what only that finds, a dotfile
    or anything in a dot-directory is the desktop's or an editor's litter:
    the engine writes none.
    """
    found = {change.path: change for change in git.changes()}
    for change in git.changes(_ENGINE_WRITES):
        if not any(part.startswith(".") for part in PurePosixPath(change.path).parts):
            found.setdefault(change.path, change)
    return found


def marks(root: Path, paths: Iterable[str]) -> dict[str, str]:
    """Each path's content as one short string, the same while the content is."""
    return {path: _mark(root / path) for path in paths}


def changed(before: Mapping[str, str], after: Mapping[str, str]) -> set[str]:
    """The paths in ``after`` that ``before`` does not hold, or holds with other content."""
    return {path for path, mark in after.items() if before.get(path) != mark}


def _mark(path: Path) -> str:
    if path.is_symlink():
        return f"link {path.readlink()}"
    try:
        with path.open("rb") as file:
            content = hashlib.file_digest(file, "sha1").hexdigest()
            executable = os.fstat(file.fileno()).st_mode & 0o100
    except (FileNotFoundError, NotADirectoryError):
        return "gone"
    return f"{content}{' executable' if executable else ''}"
