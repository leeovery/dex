"""The state files a run is built on that will not read, and what is wrong in each.

Every reader of one refuses it whole, so a line torn by an interrupted
write would fail every run at a different step until someone mended it. Found
together here, each is something to mend instead.
"""

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from dex_engine import directives, instance_map, migrations, numbered_log
from dex_engine.pipeline import ledger
from dex_engine.pipeline.types import Instance

__all__ = ["Unreadable", "unreadable"]


@dataclass(frozen=True, slots=True, kw_only=True)
class Unreadable:
    """A state file that will not read: its path from the root, and each fault in it."""

    path: str
    faults: tuple[str, ...]


def unreadable(instance: Instance) -> tuple[Unreadable, ...]:
    """Every state file of ``instance`` that will not read; a missing one is only empty."""
    logs: tuple[tuple[Path, Callable[[str], object]], ...] = (
        (migrations.log_path(instance.root), numbered_log.number_in),
        (directives.log_path(instance.root), numbered_log.number_in),
        (instance.ledger_path, ledger.from_line),
        (instance.passes_path, _object),
    )
    whole: tuple[tuple[Path, Callable[[Path], object]], ...] = (
        (instance.taxonomy_path, instance_map.load_taxonomy),
        (instance.entity_members_path, instance_map.load_entity_members),
    )
    found = [
        *((path, tuple(_line_faults(path, read))) for path, read in logs),
        *((path, tuple(_faults(path, read))) for path, read in whole),
    ]
    return tuple(
        Unreadable(path=str(path.relative_to(instance.root)), faults=faults)
        for path, faults in found
        if faults
    )


def _line_faults(path: Path, read: Callable[[str], object]) -> Iterator[str]:
    if not path.exists():
        return
    # Decoded a line at a time, so bytes that are not text are one line's fault.
    for number, line in enumerate(path.read_bytes().split(b"\n"), start=1):
        if not line.strip():
            continue
        try:
            read(line.decode("utf-8"))
        except json.JSONDecodeError as e:
            yield f"line {number}: torn, not whole JSON ({e.msg}): {e.doc!r}"
        except ValueError as e:
            yield f"line {number}: {e}"


def _faults(path: Path, read: Callable[[Path], object]) -> Iterator[str]:
    try:
        read(path)
    except ValueError as e:
        yield str(e)


def _object(line: str) -> dict[str, object]:
    raw = json.loads(line)
    if not isinstance(raw, dict):
        raise ValueError(f"record must be a JSON object: {line!r}")
    return raw
