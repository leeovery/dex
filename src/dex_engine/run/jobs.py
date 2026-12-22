"""The jobs a pass leaves for the session: what each is, and how each is read off the instance.

A job is worked out afresh at every pass, from the state on disk joined with
what the pass did, so an item a dead session never finished is listed again
without anyone having remembered it.
"""

import dataclasses
import hashlib
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum, unique
from typing import NotRequired, TypedDict

from dex_engine.directives import Directive
from dex_engine.lint import LintOutcome
from dex_engine.pipeline.capture import item_path
from dex_engine.pipeline.results import (
    BrokenFile,
    ParkedUnit,
    UndescribedItem,
    WriteupItem,
    needs_you,
)
from dex_engine.pipeline.types import Instance
from dex_engine.render import kernel
from dex_engine.run import memory
from dex_engine.run.git import Change
from dex_engine.run.memory import Handover
from dex_engine.run.state import Unreadable
from dex_engine.run.tree import marks

__all__ = [
    "Job",
    "JobKind",
    "JobRow",
    "anomaly",
    "as_remembered",
    "astray",
    "conflict",
    "directive",
    "health_check",
    "leftovers",
    "lost_file",
    "one_line",
    "parked",
    "refused_capture",
    "undescribed",
    "unreadable_item",
    "unreadable_state",
    "utc_minute",
    "write_ups",
]


@unique
class JobKind(StrEnum):
    """What a job is about, in the order a report lists them.

    Remembered between runs by value, so a value never changes.
    """

    BRANCH = "branch"
    LEFTOVERS = "leftovers"
    ANOMALY = "anomaly"
    CONFLICT = "conflict"
    REPAIR = "repair"
    DIRECTIVE = "directive"
    CAPTURE = "capture"
    WRITE_UP = "write-up"
    READ = "read"
    DESCRIBE = "describe"
    PARKED = "parked"
    CHECK = "check"


class JobRow(TypedDict):
    """One line of a job's report section: what it names, whole, then what is said of it."""

    name: str
    tags: NotRequired[list[str]]
    details: NotRequired[list[str]]


@dataclass(frozen=True, slots=True, kw_only=True)
class Job:
    """One thing only a session can do.

    ``subject`` says which of its kind it is, and ``fingerprint`` stays the
    same while nothing about it changes. ``findings`` are what it covers
    that is settled or left one by one, each as it is remembered. ``notes``
    and ``report`` are what its section says beside its rows.
    """

    kind: JobKind
    subject: str
    fingerprint: str
    rows: tuple[JobRow, ...]
    findings: tuple[memory.Job, ...] = ()
    notes: tuple[str, ...] = ()
    report: str | None = None


def as_remembered(job: Job) -> tuple[memory.Job, ...]:
    """What a run remembers ``job`` by: each thing it found, or itself when it is one thing."""
    itself = memory.Job(kind=job.kind.value, subject=job.subject, fingerprint=job.fingerprint)
    return job.findings or (itself,)


def utc_minute(instant: datetime) -> str:
    """``instant`` as a report words it, to the minute."""
    return f"{instant.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


# ---------------------------------------------------------------------------
# The jobs that end a pass: everything after one would build on it.
# ---------------------------------------------------------------------------


def astray(  # noqa: PLR0913 — everything a session needs to tell whose the files are
    instance: Instance,
    wrong: Sequence[str],
    changes: Mapping[str, Change],
    *,
    hidden: Collection[str],
    handover: Handover | None,
    now: datetime,
) -> Job:
    """A checkout a run must not work in: what is wrong with it, and what is uncommitted there."""
    checkout: JobRow = {"name": "the checkout", "details": list(wrong)}
    return Job(
        kind=JobKind.BRANCH,
        subject="the checkout",
        fingerprint=_fingerprint(*wrong, *_content(instance, changes)),
        rows=(checkout, *_uncommitted(changes, hidden)),
        notes=(
            "nothing was synced, fetched, committed or pushed",
            *(_whose(handover, now) if changes else ()),
        ),
    )


def _whose(handover: Handover | None, now: datetime) -> list[str]:
    """What says whether another session is still at work on uncommitted files."""
    notes = [f"it is {utc_minute(now)} now, so a file changed within the hour may be in use"]
    if handover is not None:
        given = ", ".join(f"{job.kind} {job.subject}" for job in handover.jobs)
        notes.append(
            f"a list given at {utc_minute(handover.at)} never came back: {given or 'no jobs'}"
        )
    return notes


def _content(instance: Instance, changes: Mapping[str, Change]) -> list[str]:
    content = marks(instance.root, changes)
    return [f"{path} {changes[path].state} {mark}" for path, mark in content.items()]


def leftovers(  # noqa: PLR0913 — everything a session needs to tell whose the files are
    instance: Instance,
    changes: Mapping[str, Change],
    *,
    hidden: Collection[str],
    pending: Sequence[Directive],
    handover: Handover | None,
    now: datetime,
) -> Job:
    """The uncommitted files nobody has claimed, and what says whose they are."""
    halfway = [f"directive {one.number} is pending: {one.intent}" for one in pending]
    return Job(
        kind=JobKind.LEFTOVERS,
        subject="uncommitted files",
        fingerprint=_fingerprint(*_content(instance, changes)),
        rows=_uncommitted(changes, hidden),
        notes=(*_whose(handover, now), *halfway),
    )


_HIDDEN = "git ignores it on this machine, so committing it needs `git add -f`"


def _uncommitted(changes: Mapping[str, Change], hidden: Collection[str]) -> tuple[JobRow, ...]:
    rows: list[JobRow] = []
    for path, change in changes.items():
        when = change.changed_at
        changed = "no longer on disk" if when is None else f"changed {utc_minute(when)}"
        row: JobRow = {"name": path, "tags": [kernel.code(change.state), changed]}
        rows.append({**row, "details": [_HIDDEN]} if path in hidden else row)
    return tuple(rows)


def anomaly(said: str) -> Job:
    """One thing a migration skipped or found odd, as it said it."""
    return Job(
        kind=JobKind.ANOMALY, subject=said, fingerprint=_fingerprint(said), rows=({"name": said},)
    )


def conflict(paths: Sequence[str]) -> Job:
    """A pull that stopped part way: the files both sides changed."""
    return Job(
        kind=JobKind.CONFLICT,
        subject="the pull",
        fingerprint=_fingerprint(*paths),
        rows=tuple({"name": path} for path in paths),
        notes=("the merge is still in progress, and is finished by committing it",),
    )


# A file whose every line an older engine wrote says enough in its first few.
_FAULTS_SHOWN = 5


def unreadable_state(found: Unreadable) -> Job:
    """A file a run is built on that will not read, with the lines at fault."""
    shown = [one_line(fault) for fault in found.faults[:_FAULTS_SHOWN]]
    more = len(found.faults) - len(shown)
    return Job(
        kind=JobKind.REPAIR,
        subject=found.path,
        fingerprint=_fingerprint(*found.faults),
        rows=(
            {
                "name": found.path,
                "details": [*shown, *([f"and {kernel.plural(more, 'more line')}"] if more else [])],
            },
        ),
        notes=("nothing after this has run, because it would build on it",),
    )


def directive(pending: Directive) -> Job:
    """The first pending directive."""
    return Job(
        kind=JobKind.DIRECTIVE,
        subject=str(pending.number),
        fingerprint=_fingerprint(str(pending.number)),
        rows=({"name": f"directive {pending.number}", "details": [pending.intent]},),
    )


# ---------------------------------------------------------------------------
# The jobs a finished pass lists together.
# ---------------------------------------------------------------------------


def refused_capture(instance: Instance, path: str, why: str) -> Job:
    """A capture that could not become an item, still where it was."""
    return Job(
        kind=JobKind.CAPTURE,
        subject=path,
        fingerprint=_fingerprint(why, *marks(instance.root, [path]).values()),
        rows=({"name": path, "details": [one_line(why)]},),
    )


def lost_file(instance: Instance, path: str, why: str, note: str) -> Job:
    """A capture whose staged file can never be fetched, with what was written beside it."""
    said = one_line(note)
    details = [one_line(why), f"its note: {said}" if said else "it carries no note"]
    refused = refused_capture(instance, path, why)
    return dataclasses.replace(refused, rows=({"name": path, "details": details},))


def unreadable_item(file: BrokenFile) -> Job:
    """A file of one item's that every run passes over until it is mended."""
    return Job(
        kind=JobKind.REPAIR,
        subject=file["path"],
        fingerprint=_fingerprint(file["why"]),
        rows=({"name": file["path"], "details": [file["why"]]},),
    )


_STANDING = "its digest is missing, or older than what it holds"


def write_ups(
    instance: Instance,
    *,
    named: Iterable[WriteupItem],
    owing_digest: Iterable[str],
    owing_units: Collection[str],
) -> list[Job]:
    """The items to write up, one job each however many reasons raised it.

    Args:
        instance: The instance.
        named: What this pass's enrich run named, each with its reason.
        owing_digest: The items the state on disk says owe a digest.
        owing_units: The items a source is still owed on, which nobody
            writes up until it lands or is closed.
    """
    reasons: dict[str, list[str]] = {}
    for item in named:
        reasons.setdefault(item["id"], []).append(item["reason"])
    for item_id in owing_digest:
        reasons.setdefault(item_id, [_STANDING])
    return [
        Job(
            kind=JobKind.WRITE_UP,
            subject=item_id,
            fingerprint=_item_state(instance, item_id),
            rows=({"name": item_id, "details": why},),
        )
        for item_id, why in sorted(reasons.items())
        if item_id not in owing_units
    ]


def _item_state(instance: Instance, item_id: str) -> str:
    """What the item is written up from: its corpus file, and all that was fetched for it."""
    fetched = instance.enrichment_dir / item_id
    files = [
        item_path(instance, item_id),
        # The engine writes plain files here: the rest is an editor's or the desktop's.
        *(
            file
            for file in (sorted(fetched.iterdir()) if fetched.is_dir() else ())
            if file.is_file() and not file.name.startswith(".")
        ),
    ]
    content = marks(instance.root, [str(file.relative_to(instance.root)) for file in files])
    return _fingerprint(*(f"{path} {mark}" for path, mark in content.items()))


def parked(units: Iterable[ParkedUnit]) -> list[Job]:
    """The parked sources only a session can move, to read or to judge.

    One resting because the owner's config holds media back is neither.
    """
    return [
        _to_read(unit) if unit.get("cognitive") else _to_judge(unit)
        for unit in units
        if needs_you(unit) and not unit.get("resting")
    ]


def _to_read(unit: ParkedUnit) -> Job:
    need = str(unit.get("need", ""))
    return Job(
        kind=JobKind.READ,
        subject=unit["url"],
        fingerprint=_fingerprint(unit["status"], need, unit["reason"]),
        rows=(
            {
                "name": unit["item"],
                "tags": [kernel.code(need)] if need else [],
                "details": [unit["url"]],
            },
        ),
    )


def _to_judge(unit: ParkedUnit) -> Job:
    return Job(
        kind=JobKind.PARKED,
        subject=unit["url"],
        fingerprint=_fingerprint(unit["status"], unit["reason"]),
        rows=({"name": unit["item"], "details": [unit["reason"], unit["url"]]},),
    )


def undescribed(items: Iterable[UndescribedItem]) -> list[Job]:
    """The items holding more media than descriptions of it."""
    return [
        Job(
            kind=JobKind.DESCRIBE,
            subject=item["item"],
            fingerprint=_fingerprint(str(item["binaries"]), str(item["described"])),
            rows=(
                {
                    "name": item["item"],
                    "details": [_shortfall(item)],
                },
            ),
        )
        for item in items
    ]


def _shortfall(item: UndescribedItem) -> str:
    return f"{item['described']} of {kernel.plural(item['binaries'], 'media file')} described"


def health_check(outcome: LintOutcome, *, why: str) -> Job:
    """The health check, with the report it printed.

    Each failure is a finding of its own, so that mending one leaves the
    others as they were left.
    """
    findings = tuple(
        memory.Job(
            kind=JobKind.CHECK.value,
            subject=f"{fault.kind}: {fault.text}",
            fingerprint=_fingerprint(fault.kind, fault.text),
        )
        for fault in outcome.failures
    )
    return Job(
        kind=JobKind.CHECK,
        subject="health check",
        fingerprint=_fingerprint(*(finding.fingerprint for finding in findings)),
        findings=findings,
        rows=({"name": "health check", "details": [why]},),
        report=outcome.report,
    )


def one_line(text: str) -> str:
    """``text`` on one line, as every line of a report is."""
    return " ".join(text.split())


def _fingerprint(*parts: str) -> str:
    return hashlib.sha1("\0".join(parts).encode("utf-8")).hexdigest()[:12]  # noqa: S324 — a change key, not a security context
