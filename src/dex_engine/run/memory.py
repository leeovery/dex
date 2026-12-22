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
    "Handover",
    "Job",
    "Memory",
    "Recalled",
    "Tries",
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
    """A list of jobs given to a session, and when."""

    at: datetime
    jobs: tuple[Job, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class Tries:
    """How many times a job has been handed over and come back unfinished."""

    job: Job
    count: int


@dataclass(frozen=True, slots=True, kw_only=True)
class Memory:
    """Everything a run remembers.

    ``handover`` is the open one, ``None`` once a session has come back from
    it. ``left`` is what was looked at and left as it stood, ``anomalies``
    what migrations reported that nobody has closed, and
    ``last_mechanical_check`` the day of the last health check that needed
    no Claude. ``check_asked`` says someone asked for a check, and
    ``check_handed`` is the day one was given to a session; both stand until
    it is answered. ``begun`` is the day this memory started from nothing.
    """

    handover: Handover | None = None
    tries: tuple[Tries, ...] = ()
    left: tuple[Job, ...] = ()
    anomalies: tuple[str, ...] = ()
    last_mechanical_check: date | None = None
    check_asked: bool = False
    check_handed: date | None = None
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
        "tries": [{"job": _job_fields(tried.job), "count": tried.count} for tried in memory.tries],
        "left": [_job_fields(job) for job in memory.left],
        "anomalies": list(memory.anomalies),
        "last_mechanical_check": _day_field(memory.last_mechanical_check),
        "check_asked": memory.check_asked,
        "check_handed": _day_field(memory.check_handed),
        "begun": _day_field(memory.begun),
    }
    cache_dir.mkdir(parents=True, exist_ok=True)
    atomic.write_text(cache_dir / MEMORY_FILE, json.dumps(fields, indent=2) + "\n")


def _day_field(day: date | None) -> str | None:
    return None if day is None else day.isoformat()


def _handover_fields(handover: Handover) -> dict[str, object]:
    return {"at": handover.at.isoformat(), "jobs": [_job_fields(job) for job in handover.jobs]}


def _job_fields(job: Job) -> dict[str, str]:
    return {"kind": job.kind, "subject": job.subject, "fingerprint": job.fingerprint}


def _memory(fields: dict[str, object]) -> Memory:
    handover = fields["handover"]
    return Memory(
        handover=None if handover is None else _handover(handover),
        tries=tuple(_tries(raw) for raw in _array(fields["tries"])),
        left=tuple(_job(raw) for raw in _array(fields["left"])),
        anomalies=tuple(_text(raw) for raw in _array(fields["anomalies"])),
        last_mechanical_check=_day(fields["last_mechanical_check"]),
        check_asked=_flag(fields["check_asked"]),
        check_handed=_day(fields["check_handed"]),
        begun=_day(fields["begun"]),
    )


def _day(raw: object) -> date | None:
    return None if raw is None else date.fromisoformat(_text(raw))


def _handover(raw: object) -> Handover:
    fields = _object(raw)
    return Handover(
        at=datetime.fromisoformat(_text(fields["at"])),
        jobs=tuple(_job(job) for job in _array(fields["jobs"])),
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
