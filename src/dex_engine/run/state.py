"""The files a run is built on that will not read, and what is wrong in each.

Every reader of one refuses it whole, so a line torn by an interrupted
write would fail every run at a different step until someone mended it. Found
together here, each is something to mend instead.
"""

import json
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from dex_engine import corpus, directives, instance_map, migrations, numbered_log
from dex_engine.lint import digest_fault
from dex_engine.pin import PIN_FILE, read_pin
from dex_engine.pipeline import issues, ledger
from dex_engine.pipeline.types import Config, Instance
from dex_engine.sync import check_pin

__all__ = ["Unreadable", "unreadable", "unreadable_among"]


@dataclass(frozen=True, slots=True, kw_only=True)
class Unreadable:
    """A file that will not read: its path from the root, and each fault in it."""

    path: str
    faults: tuple[str, ...]


def unreadable(instance: Instance) -> tuple[Unreadable, ...]:
    """Every such file of ``instance`` that will not read; a missing one is only empty."""
    logs: tuple[tuple[Path, Callable[[str], object]], ...] = (
        (migrations.log_path(instance.root), numbered_log.number_in),
        (directives.log_path(instance.root), numbered_log.number_in),
        (instance.ledger_path, ledger.from_line),
        (instance.passes_path, _object),
        (instance.state_dir / issues.MEMORY_FILE, _object),
        (instance.state_dir / "exclusions.tsv", _no_marker),
    )
    whole: tuple[tuple[Path, Callable[[Path], object]], ...] = (
        (instance.root / PIN_FILE, _pin),
        (instance.config_path, Config.load),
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


_ITEM_OR_DIGEST = re.compile(r"(?:corpus/[^/.][^/]*|state/digests)/[^/.][^/]*\.md")


def unreadable_among(instance: Instance, paths: Iterable[str]) -> tuple[Unreadable, ...]:
    """Those of ``paths`` that are items or digests on disk and will not read."""
    found = (
        (path, _fault(instance.root / path))
        for path in sorted(paths)
        if _ITEM_OR_DIGEST.fullmatch(path) and (instance.root / path).exists()
    )
    return tuple(Unreadable(path=path, faults=(fault,)) for path, fault in found if fault)


def _fault(path: Path) -> str | None:
    if path.parent.name == "digests":
        return digest_fault(path)
    try:
        corpus.parse(path.read_text(encoding="utf-8"))
    except ValueError as e:
        return str(e)
    return None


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
        yield str(e).removeprefix(f"{path}: ")


def _pin(path: Path) -> None:
    pin = read_pin(path.parent)
    if pin is not None:
        check_pin(pin)


# Every line but these reads as an exclusion, so a merge's markers would pass for some.
_CONFLICT_MARKER = re.compile(r"(?:<{7}|={7}|>{7})(?: |$)")


def _no_marker(line: str) -> None:
    if _CONFLICT_MARKER.match(line):
        raise ValueError(f"a conflict's marker, left by a merge nobody settled: {line!r}")


def _object(line: str) -> dict[str, object]:
    raw = json.loads(line)
    if not isinstance(raw, dict):
        raise ValueError(f"record must be a JSON object: {line!r}")
    return raw
