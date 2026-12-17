"""The instance's engine pin: THE one ``.dex-engine-pin`` read/write point.

``.dex-engine-pin`` is one line at the instance root — ``<tag> <commit>`` —
committed and instance-owned. Sync sets its value, the shim launches by it,
and the launchd-mode server watches its anchor's for a move. Kept apart from
sync because the server reads it too, and sync already imports the server's
connect module, so the server reaching into sync would be a cycle.
"""

from pathlib import Path

from dex_engine import atomic

__all__ = [
    "PIN_FILE",
    "pin_fields",
    "pin_written",
    "pins_release",
    "read_pin",
    "read_pin_commit",
    "write_pin",
]

PIN_FILE = ".dex-engine-pin"


def pin_fields(root: Path) -> list[str]:
    """The pin line's whitespace-separated fields; empty when unpinned.

    Split the way the shim splits it — on any whitespace, so a hand-edited
    line with CRLF or stray blanks reads the same here as there.
    """
    try:
        text = (root / PIN_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return text.split()


def read_pin(root: Path) -> str | None:
    """The pinned release tag, or ``None`` when unpinned (file absent/empty)."""
    fields = pin_fields(root)
    return fields[0] if fields else None


def read_pin_commit(root: Path) -> str | None:
    """The commit the pin records for its tag, or ``None`` when it carries none."""
    fields = pin_fields(root)
    return fields[1] if len(fields) > 1 else None


def pins_release(root: Path, version: str) -> bool:
    """Does the pin at ``root`` name the release ``version``, its tag read with or without its v?

    No pin names no release, and neither does one that will not read.
    """
    try:
        tag = read_pin(root)
    except (OSError, UnicodeDecodeError):
        return False
    return tag is not None and tag.removeprefix("v") == version.removeprefix("v")


def pin_written(root: Path) -> float | None:
    """When the pin was last written, as its mtime; ``None`` when it can't be dated."""
    try:
        return (root / PIN_FILE).stat().st_mtime
    except OSError:
        return None


def write_pin(root: Path, tag: str, commit: str | None = None) -> None:
    """Write the pin line — the one place the engine sets the pinned release.

    ``<tag> <commit>`` when the commit is known, the bare tag when it is
    not. Atomic (same-dir temp file, then replace), like every state write:
    a crash mid-write must never leave a truncated pin for the shim to read.
    """
    line = tag if commit is None else f"{tag} {commit}"
    atomic.write_text(root / PIN_FILE, line + "\n")
