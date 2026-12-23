"""What is uncommitted in an instance's tree, and what changed in it between two looks."""

import hashlib
import os
import re
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path

from dex_engine.run.git import Change, Git

__all__ = ["changed", "hidden", "marks", "uncommitted"]

# Not `.claude/`: what an owner's own rules hide there is Claude Code's, never the engine's.
_ENGINE_WRITES = ("corpus", "enrichment", "inbox", "media", "state", "wiki")
_NAME = r"[^/.][^/]*"
_ENGINE_NAMES = re.compile(
    "|".join(
        (
            rf"(?:corpus/{_NAME}|inbox|state/digests)/{_NAME}\.md",
            # A capture's own file keeps the name it was shared under, so
            # here it is what an editor or a desktop leaves that is told apart.
            rf"media/{_NAME}/(?!Thumbs\.db$|desktop\.ini$|.*(?:~|\.orig|\.tmp)$){_NAME}",
            rf"enrichment/{_NAME}/(?:media-\d+|[0-9a-f]{{6}}-asset-\d+)\.[^/.~]+",
            rf"enrichment/{_NAME}/[a-z]+-[0-9a-f]{{6}}\.md",
            r"state/(?:enrichment-ledger|passes|migrations|directives|issue-reports)\.jsonl",
            r"state/(?:taxonomy|entity-members|map|config)\.json",
            r"state/exclusions\.tsv",
            r"wiki/index\.md",
            r"wiki/(?:topics|entities|syntheses)/[a-z0-9-]+\.md",
        )
    )
)


def uncommitted(git: Git) -> dict[str, Change]:
    """Every path a commit of everything must take in, for nothing to be left behind.

    Git answers for the whole tree by every rule on the machine, and an owner
    who ignores ``*.zip`` everywhere would never see a dead run's
    ``media/ab12cd/a.zip``. So the directories the engine writes are asked
    about again by the instance's rules alone. What only that finds counts
    when it has a name the instance's own files have: the rest is litter the
    owner's rules are there for, which no session can commit away.
    """
    found = {change.path: change for change in git.changes()}
    for change in git.changes(_ENGINE_WRITES):
        if _ENGINE_NAMES.fullmatch(change.path):
            found.setdefault(change.path, change)
    return found


def hidden(git: Git, found: Collection[str]) -> frozenset[str]:
    """Those of ``found`` that git's own status hides, and ``git add`` refuses unless forced."""
    return frozenset(found) - {change.path for change in git.changes()}


def marks(root: Path, paths: Iterable[str]) -> dict[str, str]:
    """Each path's content as one short string, the same while the content is.

    A folder, or a file closed to this user, has none to read and says only
    that.
    """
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
    except (IsADirectoryError, PermissionError) as e:
        return type(e).__name__
    return f"{content}{' executable' if executable else ''}"
