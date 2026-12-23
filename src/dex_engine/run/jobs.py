"""The jobs a pass leaves for the session: what each is, and how each is read off the instance.

A job is worked out afresh at every pass, from the state on disk joined with
what the pass did, so an item a dead session never finished is listed again
without anyone having remembered it.
"""

import dataclasses
import hashlib
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum, unique
from pathlib import Path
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
from dex_engine.pipeline.types import Instance, LedgerEntry
from dex_engine.render import kernel
from dex_engine.run import memory
from dex_engine.run.git import Change
from dex_engine.run.memory import Handover
from dex_engine.run.state import Unreadable
from dex_engine.run.tree import marks

__all__ = [
    "CHECK",
    "GIT_LFS",
    "Job",
    "JobKind",
    "JobRow",
    "Missing",
    "anomaly",
    "as_remembered",
    "astray",
    "conflict",
    "directive",
    "failures",
    "health_check",
    "leftovers",
    "lost_file",
    "one_line",
    "parked",
    "refused_capture",
    "undescribed",
    "unfit_for_lfs",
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


@unique
class Missing(StrEnum):
    """What a job still lacks.

    Filed upstream when nobody could finish one, so each is fixed wording
    that holds nothing of the instance's, and remembered between runs by
    value.
    """

    BRANCH = "a checkout on its own branch with nothing half done in it"
    COMMIT = "a commit of the files left uncommitted"
    MIGRATION = "a session that came back from repairing it"
    MERGE = "a merge with no path left in conflict"
    READABLE = "a file that reads"
    LFS = "git-lfs set up in the clone"
    DIRECTIVE = "a record that it was done"
    CAPTURE = "an item made of the capture, or the capture settled without one"
    DIGEST = "a digest"
    HARVEST = "a harvest pass"
    PLACE = "a place in the taxonomy"
    WIKI = "a wiki pass"
    READING = "a reading of the source that closes it"
    DESCRIPTION = "a description of every media file"
    JUDGMENT = "a session that came back from judging the source"
    LINT = "a health check logged by a session"


class JobRow(TypedDict):
    """One line of a job's report section: what it names, whole, then what is said of it."""

    name: str
    tags: NotRequired[list[str]]
    details: NotRequired[list[str]]


@dataclass(frozen=True, slots=True, kw_only=True)
class Job:
    """One thing only a session can do.

    ``subject`` says which of its kind it is, and ``fingerprint`` stays the
    same while nothing about it changes. ``missing`` is what would finish
    it. ``findings`` are what it covers that is settled or left one by one,
    each as it is remembered. ``stands`` says it is listed however often it
    was tried, because all that comes after it in a run would build on it.
    ``notes`` and ``report`` are what its section says beside its rows.
    """

    kind: JobKind
    subject: str
    fingerprint: str
    rows: tuple[JobRow, ...]
    missing: tuple[Missing, ...]
    findings: tuple[memory.Job, ...] = ()
    stands: bool = False
    notes: tuple[str, ...] = ()
    report: str | None = None


def as_remembered(job: Job) -> tuple[memory.Job, ...]:
    """What a run remembers ``job`` by: each thing it found, or itself when it is one thing."""
    itself = memory.Job(kind=job.kind.value, subject=job.subject, fingerprint=job.fingerprint)
    return job.findings or (itself,)


def _fingerprint(*parts: str) -> str:
    return hashlib.sha1("\0".join(parts).encode("utf-8")).hexdigest()[:12]  # noqa: S324 — a change key, not a security context


def _of_file(instance: Instance, path: str, *said: str) -> str:
    """The fingerprint of what is ``said`` of the file at ``path``.

    Its content is part of it: a file worked on and still at fault can be so
    in the same words, and is under way all the same.
    """
    return _fingerprint(*said, *marks(instance.root, [path]).values())


def utc_minute(instant: datetime) -> str:
    """``instant`` as a report words it, to the minute."""
    return f"{instant.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


# ---------------------------------------------------------------------------
# The jobs that end a pass: everything after one would build on it.
# ---------------------------------------------------------------------------


_NOTHING_DONE = "nothing was synced, fetched, committed or pushed"


def astray(  # noqa: PLR0913 — everything a session needs to tell whose the files are
    instance: Instance,
    wrong: Sequence[str],
    changes: Mapping[str, Change],
    *,
    hidden: Collection[str],
    given: Sequence[Handover],
    now: datetime,
) -> Job:
    """A checkout a run must not work in: what is wrong with it, and what is uncommitted there."""
    checkout: JobRow = {"name": "the checkout", "details": list(wrong)}
    return Job(
        kind=JobKind.BRANCH,
        subject="the checkout",
        fingerprint=_fingerprint(*wrong, *_content(instance, changes)),
        rows=(checkout, *_uncommitted(changes, hidden)),
        missing=(Missing.BRANCH,),
        stands=True,
        notes=(
            _NOTHING_DONE,
            *(_whose(given, now) if changes else ()),
        ),
    )


def _whose(given: Sequence[Handover], now: datetime) -> list[str]:
    """What says whose uncommitted files are, and whether another session is still at them."""
    notes = [f"it is {utc_minute(now)} now, so a file changed within the hour may be in use"]
    for handover in given:
        jobs = ", ".join(f"{job.kind} {job.subject}" for job in handover.jobs)
        became = "came back, and is not checked yet" if handover.back else "was not finished"
        notes.append(f"a list given at {utc_minute(handover.at)} {became}: {jobs or 'no jobs'}")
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
    given: Sequence[Handover],
    now: datetime,
) -> Job:
    """The uncommitted files nobody has claimed, and what says whose they are."""
    halfway = [f"directive {one.number} is pending: {one.intent}" for one in pending]
    return Job(
        kind=JobKind.LEFTOVERS,
        subject="uncommitted files",
        fingerprint=_fingerprint(*_content(instance, changes)),
        rows=_uncommitted(changes, hidden),
        missing=(Missing.COMMIT,),
        stands=True,
        notes=(*_whose(given, now), *halfway),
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
        kind=JobKind.ANOMALY,
        subject=said,
        fingerprint=_fingerprint(said),
        rows=({"name": said},),
        missing=(Missing.MIGRATION,),
    )


_SETTLED = "holds no conflict markers: see that both sides are in it"


def conflict(
    instance: Instance,
    paths: Mapping[str, str | None],
    *,
    settled: Collection[str] = (),
    merging: bool = True,
) -> Job:
    """A pull's conflict: each path both sides changed, and what is still wrong with it.

    ``settled`` are those that hold no conflict markers while others do. They
    stay on the list, because a merge is committed whole and git does not
    say which paths were settled: one side taken whole looks the same.
    ``merging`` is false when there is no merge left to finish, and only
    the markers a session kept.
    """
    said = {**dict.fromkeys(settled, _SETTLED), **paths}
    return Job(
        kind=JobKind.CONFLICT,
        subject="the pull",
        fingerprint=_fingerprint(*said),
        findings=tuple(
            memory.Job(
                kind=JobKind.CONFLICT.value,
                subject=path,
                fingerprint=_of_file(instance, path, *([_SETTLED] if path in settled else [])),
            )
            for path in said
        ),
        rows=tuple(
            {"name": path, "details": [what]} if what else {"name": path}
            for path, what in said.items()
        ),
        missing=(Missing.MERGE,),
        stands=True,
        notes=(
            "leave the merge for `bin/dex run --done`, which commits it once no file is in conflict"
            if merging
            else "the conflict was called settled with these still in it",
        ),
    )


GIT_LFS = "git-lfs"


def unfit_for_lfs(said: str, *, settings: str, hook: Path) -> Job:
    """A clone git-lfs could not be set up in, with the first of what it ``said``.

    ``settings`` and the ``hook`` before a push are what set it up.
    """
    return Job(
        kind=JobKind.REPAIR,
        subject=GIT_LFS,
        # Not by what it said: git-lfs words one failure differently from run to run.
        fingerprint=_fingerprint(GIT_LFS, settings, *marks(hook.parent, [hook.name]).values()),
        rows=(
            {
                "name": GIT_LFS,
                "details": [
                    (
                        "the run could not set it up in this clone, and it said: "
                        f"{said.splitlines()[0]}"
                    ),
                    (
                        "set up, git has its filter and requires it, and the `pre-push` hook git "
                        'runs calls `git lfs pre-push "$@"`'
                    ),
                ],
            },
        ),
        missing=(Missing.LFS,),
        stands=True,
        notes=(_NOTHING_DONE,),
    )


# A file whose every line an older engine wrote says enough in its first few.
_FAULTS_SHOWN = 5


_NOTHING_AFTER = "nothing after this has run, because it would build on it"


def unreadable_state(
    instance: Instance, found: Unreadable, *, holds_up: str = _NOTHING_AFTER
) -> Job:
    """A file a run is built on that will not read, with the lines at fault."""
    shown = [one_line(fault) for fault in found.faults[:_FAULTS_SHOWN]]
    more = len(found.faults) - len(shown)
    return Job(
        kind=JobKind.REPAIR,
        subject=found.path,
        fingerprint=_of_file(instance, found.path, *found.faults),
        rows=(
            {
                "name": found.path,
                "details": [*shown, *([f"and {kernel.plural(more, 'more line')}"] if more else [])],
            },
        ),
        missing=(Missing.READABLE,),
        stands=True,
        notes=(holds_up,),
    )


def directive(pending: Directive) -> Job:
    """The first pending directive."""
    return Job(
        kind=JobKind.DIRECTIVE,
        subject=str(pending.number),
        fingerprint=_fingerprint(str(pending.number)),
        rows=({"name": f"directive {pending.number}", "details": [pending.intent]},),
        missing=(Missing.DIRECTIVE,),
        stands=True,
    )


# ---------------------------------------------------------------------------
# The jobs a finished pass lists together.
# ---------------------------------------------------------------------------


def refused_capture(instance: Instance, path: str, why: str) -> Job:
    """A capture that could not become an item, still where it was."""
    return Job(
        kind=JobKind.CAPTURE,
        subject=path,
        fingerprint=_of_file(instance, path, why),
        rows=({"name": path, "details": [one_line(why)]},),
        missing=(Missing.CAPTURE,),
    )


def lost_file(instance: Instance, path: str, why: str, note: str) -> Job:
    """A capture whose staged file can never be fetched, with what was written beside it."""
    said = one_line(note)
    details = [one_line(why), f"its note: {said}" if said else "it carries no note"]
    refused = refused_capture(instance, path, why)
    return dataclasses.replace(refused, rows=({"name": path, "details": details},))


def unreadable_item(instance: Instance, file: BrokenFile) -> Job:
    """A file of one item's that every run passes over until it is mended."""
    return Job(
        kind=JobKind.REPAIR,
        subject=file["path"],
        fingerprint=_of_file(instance, file["path"], file["why"]),
        rows=({"name": file["path"], "details": [file["why"]]},),
        missing=(Missing.READABLE,),
    )


_STANDING = "its digest is missing, or older than what it holds"
_PART_WRITTEN = "its digest is in, and the rest of its write-up is not"


def write_ups(  # noqa: PLR0913 — all that raises an item, and all its session is told of it
    instance: Instance,
    *,
    named: Iterable[WriteupItem],
    owing_digest: Iterable[str],
    part_written: Iterable[str],
    missing: Callable[[str], tuple[Missing, ...]],
    left: Mapping[str, Sequence[LedgerEntry]],
) -> list[Job]:
    """The items to write up, one job each however many reasons raised it.

    Args:
        instance: The instance.
        named: What this pass's enrich run named, each with its reason.
        owing_digest: The items the state on disk says owe a digest.
        part_written: The items that have their digest, and not all that
            comes with one.
        missing: The steps an item's write-up still lacks.
        left: The sources looked at and left of each item that has any.
    """
    reasons: dict[str, list[str]] = {}
    for item in named:
        reasons.setdefault(item["id"], []).append(item["reason"])
    for item_id in owing_digest:
        reasons.setdefault(item_id, [_STANDING])
    for item_id in part_written:
        reasons.setdefault(item_id, [_PART_WRITTEN])
    for item_id in reasons:
        reasons[item_id] += [_unreadable(entry) for entry in left.get(item_id, ())]
    return [
        _write_up(instance, item_id, why, missing(item_id))
        for item_id, why in sorted(reasons.items())
    ]


def _unreadable(entry: LedgerEntry) -> str:
    why = one_line(entry.reason or entry.error or "no reason recorded")
    return f"could not be read, which the digest is to say: {entry.url} ({why})"


def _write_up(
    instance: Instance, item_id: str, why: list[str], missing: tuple[Missing, ...]
) -> Job:
    """One item's write-up, another job once a source of it or a step of it is in."""
    return Job(
        kind=JobKind.WRITE_UP,
        subject=item_id,
        fingerprint=_fingerprint(_item_state(instance, item_id), *missing),
        rows=({"name": item_id, "details": why},),
        missing=missing,
    )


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
        missing=(Missing.READING,),
    )


def _to_judge(unit: ParkedUnit) -> Job:
    return Job(
        kind=JobKind.PARKED,
        subject=unit["url"],
        fingerprint=_fingerprint(unit["status"], unit["reason"]),
        rows=({"name": unit["item"], "details": [unit["reason"], unit["url"]]},),
        missing=(Missing.JUDGMENT,),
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
            missing=(Missing.DESCRIPTION,),
        )
        for item in items
    ]


def _shortfall(item: UndescribedItem) -> str:
    return f"{item['described']} of {kernel.plural(item['binaries'], 'media file')} described"


def failures(outcome: LintOutcome) -> tuple[memory.Job, ...]:
    """What the check found failing, each remembered on its own.

    So that mending one leaves the others as they were left.
    """
    return tuple(
        memory.Job(
            kind=JobKind.CHECK.value,
            subject=f"{fault.kind}: {fault.text}",
            fingerprint=_fingerprint(fault.kind, fault.text),
        )
        for fault in outcome.failures
    )


# A health check a session is to log, whatever it finds failing.
CHECK = memory.Job(
    kind=JobKind.CHECK.value,
    subject="health check",
    fingerprint=_fingerprint("health check"),
)


def health_check(outcome: LintOutcome, *, why: str, left: Collection[memory.Job] = ()) -> Job:
    """The health check, with the report it printed.

    ``why`` is why a session is to judge it and log that it did; empty when
    it needs none. ``left`` are the failures a session has looked at and left.
    """
    return Job(
        kind=JobKind.CHECK,
        subject=CHECK.subject,
        fingerprint=CHECK.fingerprint,
        findings=(*([CHECK] if why else []), *failures(outcome)),
        rows=({"name": CHECK.subject, "details": [why]},),
        missing=(Missing.LINT,),
        notes=tuple(
            f"looked at before and left, so not to be repaired again: {one.subject}" for one in left
        ),
        report=outcome.report,
    )


def one_line(text: str) -> str:
    """``text`` on one line, as every line of a report is."""
    return " ".join(text.split())
