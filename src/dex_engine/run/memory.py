"""What one run leaves for the next: ``cache/run.json``.

``cache/`` is gitignored and an owner may empty it, so a memory that is not
there, or will not read, is an empty one and never an error; the reader is
told which, because an instance that has never had a memory is not one that
remembers nothing. The rules about when a job counts as tried or left are
the caller's.
"""

import json
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path

from dex_engine import atomic

__all__ = [
    "MEMORY_FILE",
    "HandedCheck",
    "HandedItem",
    "Handover",
    "InConflict",
    "Job",
    "Memory",
    "MissingFile",
    "Recalled",
    "Tries",
    "Unfinished",
    "Unread",
    "read",
    "write",
]

MEMORY_FILE = "run.json"

_VERSION = 1


@dataclass(frozen=True, slots=True, kw_only=True)
class Job:
    """One job as it stood: its kind, what it is about, and a fingerprint of that thing's state."""

    kind: str
    subject: str
    fingerprint: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Handover:
    """A list of jobs given to a session, and when.

    ``jobs`` are those of it not known to have changed since, ``back`` says
    whether the session came back from it, and ``moved`` whether any job on
    it was finished, left or under way.
    """

    at: datetime
    jobs: tuple[Job, ...]
    back: bool = False
    moved: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class Tries:
    """How many times a session came back from a list with a job on it and none of it changed."""

    job: Job
    count: int


@dataclass(frozen=True, slots=True, kw_only=True)
class Unfinished:
    """A job to be filed as one nobody could finish: its kind, and what it still lacked."""

    kind: str
    missing: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class HandedItem:
    """An item to write up, with the digest and wiki passes it had when that fell due."""

    item: str
    digests: int
    wikis: int


@dataclass(frozen=True, slots=True, kw_only=True)
class HandedCheck:
    """A health check given to a session: the day, and the ``lint`` lines logged for it by then."""

    day: date
    lines: int


@dataclass(frozen=True, slots=True, kw_only=True)
class MissingFile:
    """A capture whose staged file was found nowhere, and the first day it was."""

    capture: str
    since: date


@dataclass(frozen=True, slots=True, kw_only=True)
class InConflict:
    """A file a checkout was found in conflict over, and a mark of each conflict it quotes."""

    path: str
    quoted: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class Memory:
    """Everything a run remembers.

    ``handover`` is the last list given out, ``None`` once every job on it was
    checked, and ``carried`` are earlier ones with a job no pass has got far
    enough to check. ``left`` is what was looked at and left as it stood,
    ``set_aside`` what was tried too often and is listed no more, and
    ``unfiled`` what was tried too often and is still to be filed. ``engine``
    is the release those tries were made under.
    ``writing`` are the items whose write-up has fallen due and is not known
    to be finished, ``anomalies`` what migrations reported that nobody has
    closed, and ``last_mechanical_check`` the day of the last health check
    that needed no Claude. ``check_asked`` says someone asked for a check, and
    ``check_handed`` is the one a session was given; both stand until it is
    answered. ``missing`` are the staged files nobody could find,
    ``in_conflict`` the files a checkout was in conflict over and no pass has
    seen settled, and ``begun`` is the day this memory started from nothing.
    """

    handover: Handover | None = None
    carried: tuple[Handover, ...] = ()
    tries: tuple[Tries, ...] = ()
    left: tuple[Job, ...] = ()
    set_aside: tuple[Job, ...] = ()
    unfiled: tuple[Unfinished, ...] = ()
    writing: tuple[HandedItem, ...] = ()
    anomalies: tuple[str, ...] = ()
    last_mechanical_check: date | None = None
    check_asked: bool = False
    check_handed: HandedCheck | None = None
    missing: tuple[MissingFile, ...] = ()
    in_conflict: tuple[InConflict, ...] = ()
    engine: str | None = None
    begun: date | None = None


class Unread(StrEnum):
    """Why a memory reads as empty."""

    MISSING = "missing"
    TORN = "torn"
    UNKNOWN_VERSION = "unknown version"


@dataclass(frozen=True, slots=True, kw_only=True)
class Recalled:
    """The memory as read; ``unread`` says why it is empty when the file did not give one."""

    memory: Memory
    unread: Unread | None = None


def read(cache_dir: Path) -> Recalled:
    """Read the memory kept in ``cache_dir``; never raises."""
    try:
        raw = json.loads((cache_dir / MEMORY_FILE).read_text(encoding="utf-8"))
        fields = _object(raw)
        if _number(fields["version"]) != _VERSION:
            return Recalled(memory=Memory(), unread=Unread.UNKNOWN_VERSION)
        return Recalled(memory=_memory(fields))
    except FileNotFoundError:
        return Recalled(memory=Memory(), unread=Unread.MISSING)
    except (OSError, ValueError, KeyError, RecursionError):
        return Recalled(memory=Memory(), unread=Unread.TORN)


def write(cache_dir: Path, memory: Memory) -> None:
    """Replace the memory kept in ``cache_dir`` whole, creating the directory if needed.

    Raises:
        OSError: The file can't be written.
    """
    fields = {
        "version": _VERSION,
        "handover": None if memory.handover is None else _handover_fields(memory.handover),
        "carried": [_handover_fields(handover) for handover in memory.carried],
        "tries": [{"job": _job_fields(tried.job), "count": tried.count} for tried in memory.tries],
        "left": [_job_fields(job) for job in memory.left],
        "set_aside": [_job_fields(job) for job in memory.set_aside],
        "unfiled": [{"kind": one.kind, "missing": list(one.missing)} for one in memory.unfiled],
        "writing": [
            {"item": one.item, "digests": one.digests, "wikis": one.wikis} for one in memory.writing
        ],
        "anomalies": list(memory.anomalies),
        "last_mechanical_check": _day_field(memory.last_mechanical_check),
        "check_asked": memory.check_asked,
        "check_handed": _handed_fields(memory.check_handed),
        "missing": [
            {"capture": one.capture, "since": one.since.isoformat()} for one in memory.missing
        ],
        "in_conflict": [
            {"path": one.path, "quoted": list(one.quoted)} for one in memory.in_conflict
        ],
        "engine": memory.engine,
        "begun": _day_field(memory.begun),
    }
    cache_dir.mkdir(parents=True, exist_ok=True)
    atomic.write_text(cache_dir / MEMORY_FILE, json.dumps(fields, indent=2) + "\n")


def _day_field(day: date | None) -> str | None:
    return None if day is None else day.isoformat()


def _handed_fields(handed: HandedCheck | None) -> dict[str, object] | None:
    return None if handed is None else {"day": handed.day.isoformat(), "lines": handed.lines}


def _handover_fields(handover: Handover) -> dict[str, object]:
    return {
        "at": handover.at.isoformat(),
        "jobs": [_job_fields(job) for job in handover.jobs],
        "back": handover.back,
        "moved": handover.moved,
    }


def _job_fields(job: Job) -> dict[str, str]:
    return {"kind": job.kind, "subject": job.subject, "fingerprint": job.fingerprint}


def _memory(fields: dict[str, object]) -> Memory:
    handover = fields["handover"]
    return Memory(
        handover=None if handover is None else _handover(handover),
        carried=tuple(_handover(raw) for raw in _array(fields["carried"])),
        tries=tuple(_tries(raw) for raw in _array(fields["tries"])),
        left=tuple(_job(raw) for raw in _array(fields["left"])),
        set_aside=tuple(_job(raw) for raw in _array(fields["set_aside"])),
        unfiled=tuple(_unfinished(raw) for raw in _array(fields["unfiled"])),
        writing=tuple(_handed_item(raw) for raw in _array(fields["writing"])),
        anomalies=tuple(_text(raw) for raw in _array(fields["anomalies"])),
        last_mechanical_check=_day(fields["last_mechanical_check"]),
        check_asked=_flag(fields["check_asked"]),
        check_handed=_handed(fields["check_handed"]),
        missing=tuple(_missing(raw) for raw in _array(fields["missing"])),
        in_conflict=tuple(_in_conflict(raw) for raw in _array(fields["in_conflict"])),
        engine=None if fields["engine"] is None else _text(fields["engine"]),
        begun=_day(fields["begun"]),
    )


def _day(raw: object) -> date | None:
    return None if raw is None else date.fromisoformat(_text(raw))


def _handed(raw: object) -> HandedCheck | None:
    if raw is None:
        return None
    fields = _object(raw)
    return HandedCheck(day=date.fromisoformat(_text(fields["day"])), lines=_number(fields["lines"]))


def _missing(raw: object) -> MissingFile:
    fields = _object(raw)
    return MissingFile(
        capture=_text(fields["capture"]), since=date.fromisoformat(_text(fields["since"]))
    )


def _handover(raw: object) -> Handover:
    fields = _object(raw)
    return Handover(
        at=datetime.fromisoformat(_text(fields["at"])),
        jobs=tuple(_job(job) for job in _array(fields["jobs"])),
        back=_flag(fields["back"]),
        moved=_flag(fields["moved"]),
    )


def _in_conflict(raw: object) -> InConflict:
    fields = _object(raw)
    return InConflict(
        path=_text(fields["path"]),
        quoted=tuple(_text(mark) for mark in _array(fields["quoted"])),
    )


def _unfinished(raw: object) -> Unfinished:
    fields = _object(raw)
    return Unfinished(
        kind=_text(fields["kind"]),
        missing=tuple(_text(word) for word in _array(fields["missing"])),
    )


def _handed_item(raw: object) -> HandedItem:
    fields = _object(raw)
    return HandedItem(
        item=_text(fields["item"]),
        digests=_number(fields["digests"]),
        wikis=_number(fields["wikis"]),
    )


def _tries(raw: object) -> Tries:
    fields = _object(raw)
    return Tries(job=_job(fields["job"]), count=_number(fields["count"]))


def _job(raw: object) -> Job:
    fields = _object(raw)
    return Job(
        kind=_text(fields["kind"]),
        subject=_text(fields["subject"]),
        fingerprint=_text(fields["fingerprint"]),
    )


def _object(raw: object) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise ValueError(f"expected an object, not {raw!r}")
    return {str(key): value for key, value in raw.items()}


def _array(raw: object) -> list[object]:
    if not isinstance(raw, list):
        raise ValueError(f"expected a list, not {raw!r}")
    return list(raw)


def _text(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"expected text, not {raw!r}")
    return raw


def _flag(raw: object) -> bool:
    if not isinstance(raw, bool):
        raise ValueError(f"expected true or false, not {raw!r}")
    return raw


def _number(raw: object) -> int:
    if not isinstance(raw, int) or isinstance(raw, bool):
        raise ValueError(f"expected a whole number, not {raw!r}")
    return raw
