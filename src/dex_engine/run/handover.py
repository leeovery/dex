"""What became of the jobs sessions were handed, once a pass knows what is still owed.

A job is known by what it is about, and by a fingerprint of how that
stands. One no longer owed is closed, and one whose fingerprint changed is
under way. One that is as it was has been tried once more, whether its
session came back without finishing it or never came back; but a parked
source, or a failure of the health check, was looked at and left if the
session did come back.

What was left stays off the list until it changes, and so does what was
tried too often. A job that all the rest of a run would build on is listed
again however often it was tried, because setting it aside would only hide
it.

A pass that ends early can tell what became of some jobs and not of others,
which stay on the list they were given on until a pass gets that far.
"""

import dataclasses
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Self

from dex_engine.render import kernel
from dex_engine.run import memory
from dex_engine.run.jobs import CHECK, Job, JobKind, JobRow, Missing, as_remembered
from dex_engine.run.memory import Handover, Memory, Tries, Unfinished

__all__ = [
    "TRIES",
    "Reckoning",
    "came_back",
    "check_logged",
    "given",
    "not_looked_at",
    "reckon",
    "work_done",
]

TRIES = 3


@dataclass(frozen=True, slots=True, kw_only=True)
class Reckoning:
    """What a pass makes of the jobs it found owed, held against those handed out.

    Attributes:
        kept: The memory, with every job this settled off its list.
        owed: The jobs for a session, each saying how often it was tried.
        closed: What was handed out and is owed no longer.
        left: What still stands, and was looked at and left.
        set_aside: What still stands and was tried too often, with what it lacks.
        unanswered: The lists some of this was on that no session came back from.
        spent: Whether the session just back has tried all of ``owed``, and
            would only be told the same by trying again.
    """

    kept: Memory
    owed: tuple[Job, ...] = ()
    closed: tuple[memory.Job, ...] = ()
    left: tuple[memory.Job, ...] = ()
    set_aside: Mapping[memory.Job, tuple[Missing, ...]] = dataclasses.field(default_factory=dict)
    unanswered: tuple[Handover, ...] = ()
    spent: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class _Found:
    """What a pass found owed: each thing with its job, and what is settled by not being there."""

    standing: Mapping[memory.Job, Job]
    names: AbstractSet[tuple[str, str]]
    settles: Callable[[memory.Job], bool]

    @classmethod
    def of(cls, jobs: Iterable[Job], settles: Callable[[memory.Job], bool]) -> Self:
        standing = {one: job for job in jobs for one in as_remembered(job)}
        return cls(standing=standing, names={_name(one) for one in standing}, settles=settles)

    def tells_of(self, one: memory.Job) -> bool:
        """Whether this pass knows what became of ``one``."""
        return _name(one) in self.names or self.settles(one)

    def bears_out(self, one: memory.Job) -> bool:
        """Whether ``one`` still stands unchanged, as far as this pass knows."""
        return one in self.standing or not self.tells_of(one)


def given(kept: Memory) -> tuple[Handover, ...]:
    """Every list with a job on it that no pass has checked, the oldest first."""
    return (*kept.carried, *([kept.handover] if kept.handover else []))


def came_back(kept: Memory) -> tuple[Memory, tuple[memory.Job, ...]]:
    """The memory once a session is back from the last list, and what its word alone closes.

    That is what a migration left, because nothing on disk shows it repaired.
    """
    if kept.handover is None:
        return kept, ()
    closed = tuple(one for one in kept.handover.jobs if one.kind == JobKind.ANOMALY)
    said = {one.subject for one in closed}
    rest = tuple(one for one in kept.handover.jobs if one not in closed)
    handover = dataclasses.replace(kept.handover, jobs=rest, back=True)
    anomalies = tuple(line for line in kept.anomalies if line not in said)
    return dataclasses.replace(kept, handover=handover, anomalies=anomalies), closed


def check_logged(kept: Memory, *, back: bool) -> Memory:
    """The memory once a session logged the health check it was handed, on the lists it is on.

    What it failed on was looked at and left by a session that never came
    back to say so. One that is ``back`` has what it left checked again.
    """
    lists = [one for one in given(kept) if one.back == back]
    seen = [
        one for handover in lists for one in handover.jobs if one.kind == CHECK.kind and not back
    ]

    def without(handover: Handover) -> Handover:
        jobs = tuple(one for one in handover.jobs if one != CHECK and one not in seen)
        return dataclasses.replace(handover, jobs=jobs) if handover in lists else handover

    return dataclasses.replace(
        kept,
        handover=without(kept.handover) if kept.handover else None,
        carried=tuple(map(without, kept.carried)),
        left=_distinct((*kept.left, *(one for one in seen if one != CHECK))),
    )


def not_looked_at(kept: Memory, found: Iterable[memory.Job]) -> tuple[memory.Job, ...]:
    """Those of ``found`` neither left nor set aside, by the session just back or before it."""
    handed = {one for handover in given(kept) if handover.back for one in handover.jobs}
    return tuple(one for one in found if one not in {*handed, *kept.left, *kept.set_aside})


def reckon(
    kept: Memory, found: Sequence[Job], *, settles: Callable[[memory.Job], bool]
) -> Reckoning:
    """Hold what a pass found owed against what sessions were handed.

    Args:
        kept: The memory.
        found: The jobs found.
        settles: Whether a job that is not in ``found`` is owed no longer,
            where otherwise this pass cannot tell.
    """
    now = _Found.of(found, settles)
    checked = [
        (handover.back, one)
        for handover in given(kept)
        for one in handover.jobs
        if now.tells_of(one)
    ]
    again = [(back, one) for back, one in checked if one in now.standing]
    looked_at = [one for back, one in again if back and _may_be_left(one)]
    left = _distinct((*filter(now.bears_out, kept.left), *looked_at))

    before = {tries.job: tries.count for tries in kept.tries if now.bears_out(tries.job)}
    tried = Counter(
        one for _, one in again if one not in looked_at and one.kind != JobKind.DIRECTIVE
    )
    counts = Counter(before) + tried
    out_of_tries = [one for one in tried if before.get(one, 0) < TRIES <= counts[one]]
    dropped = [one for one in out_of_tries if not now.standing[one].stands]
    set_aside = _distinct((*filter(now.bears_out, kept.set_aside), *dropped))

    seen_before = {_name(one) for _, one in checked}
    owed = tuple(
        _told_of(_covering(job, rest), max(counts[one] for one in rest), seen_before)
        for job in found
        if (rest := tuple(one for one in as_remembered(job) if one not in {*left, *set_aside}))
    )
    only_now = {one for back, one in again if back and _exhausted(now.standing[one], counts[one])}
    return Reckoning(
        kept=dataclasses.replace(
            _unchecked(kept, now),
            tries=tuple(Tries(job=one, count=n) for one, n in counts.items() if one not in dropped),
            left=left,
            set_aside=set_aside,
            unfiled=_to_file(kept.unfiled, {one: now.standing[one] for one in out_of_tries}),
        ),
        owed=owed,
        closed=_distinct(one for _, one in checked if _name(one) not in now.names),
        left=tuple(one for one in left if one in now.standing),
        set_aside={one: now.standing[one].missing for one in set_aside if one in now.standing},
        unanswered=tuple(
            handover
            for handover in given(kept)
            if not handover.back and any(map(now.tells_of, handover.jobs))
        ),
        spent=bool(owed) and only_now.issuperset(one for job in owed for one in as_remembered(job)),
    )


def _name(one: memory.Job) -> tuple[str, str]:
    return one.kind, one.subject


def _distinct(jobs: Iterable[memory.Job]) -> tuple[memory.Job, ...]:
    return tuple(dict.fromkeys(jobs))


def _may_be_left(one: memory.Job) -> bool:
    """Whether a session can be done with ``one`` and leave it as it stands.

    Of a health check that is what it finds failing, and never the check.
    """
    return one.kind == JobKind.PARKED or (one.kind == JobKind.CHECK and one != CHECK)


def _exhausted(job: Job, count: int) -> bool:
    """Whether trying ``job`` again in one session gains nothing, though it is still listed.

    A directive is performed once by every run, however it ends.
    """
    return job.stands and (job.kind is JobKind.DIRECTIVE or count >= TRIES)


def _unchecked(kept: Memory, now: _Found) -> Memory:
    """The memory with only the jobs ``now`` cannot tell of still on their lists."""
    rest = [
        dataclasses.replace(
            handover, jobs=tuple(one for one in handover.jobs if not now.tells_of(one))
        )
        for handover in given(kept)
    ]
    last = rest.pop() if kept.handover else None
    return dataclasses.replace(
        kept,
        carried=tuple(handover for handover in rest if handover.jobs),
        handover=last if last and last.jobs else None,
    )


def _to_file(
    unfiled: tuple[Unfinished, ...], out_of_tries: Mapping[memory.Job, Job]
) -> tuple[Unfinished, ...]:
    """What is still to be filed, once for each kind: one issue gathers every job of it."""
    kinds = {one.kind: one for one in unfiled}
    for one, job in out_of_tries.items():
        kinds.setdefault(one.kind, Unfinished(kind=one.kind, missing=job.missing))
    return tuple(kinds.values())


def _covering(job: Job, rest: tuple[memory.Job, ...]) -> Job:
    return dataclasses.replace(job, findings=rest) if job.findings else job


# The kinds whose rows are all the files of one job.
_OF_MANY_FILES = frozenset({JobKind.LEFTOVERS, JobKind.CONFLICT})


def _told_of(job: Job, count: int, seen_before: AbstractSet[tuple[str, str]]) -> Job:
    """``job`` saying how often it was tried and what it still lacks, if it was ever listed."""
    listed = any(_name(one) in seen_before for one in as_remembered(job))
    # One with its digest in is owed only because an earlier pass listed it.
    listed |= job.kind is JobKind.WRITE_UP and Missing.DIGEST not in job.missing
    if count:
        said = f"handed out {_times(count)} before"
    elif job.kind is JobKind.DIRECTIVE:
        said = "given to a session before"
    else:
        said = "listed before, and changed since"
    if not count and not listed:
        return job
    said = f"{said}; still missing: {', '.join(job.missing)}"
    if job.kind in _OF_MANY_FILES:
        return dataclasses.replace(job, notes=(*job.notes, said))
    first, *others = job.rows
    row: JobRow = {**first, "details": [*first.get("details", []), said]}
    return dataclasses.replace(job, rows=(row, *others))


def _times(count: int) -> str:
    return {1: "once", 2: "twice"}.get(count, f"{count} times")


# ---------------------------------------------------------------------------
# The commit of what a session did
# ---------------------------------------------------------------------------

_LEFT_BEHIND = "recovered: files left by an earlier run"
# The kinds that are a list of their own, by what working one changes.
_ALONE = {
    JobKind.BRANCH: _LEFT_BEHIND,
    JobKind.LEFTOVERS: _LEFT_BEHIND,
    JobKind.ANOMALY: "repair: what a migration left",
    JobKind.CONFLICT: "merge: what else the conflict's settling changed",
}
_TOGETHER = {
    JobKind.WRITE_UP: ("write up", "item"),
    JobKind.READ: ("read", "source"),
    JobKind.DESCRIBE: ("describe the media of", "item"),
    JobKind.PARKED: ("judge", "source"),
    JobKind.CAPTURE: ("settle", "capture"),
    JobKind.REPAIR: ("repair", "file"),
}


def work_done(
    jobs: Sequence[memory.Job], directives: Mapping[str, str]
) -> tuple[str, tuple[str, ...]]:
    """The commit subject for the work a session did on ``jobs``, and what it names.

    Args:
        jobs: What the session was handed.
        directives: What to call each directive, by its number.
    """
    counts = Counter(one.kind for one in jobs)
    names = _distinct_names(one for one in jobs if one.kind != JobKind.CHECK)
    if JobKind.DIRECTIVE in counts:
        [number, *_] = [one.subject for one in jobs if one.kind == JobKind.DIRECTIVE]
        return f"directive {directives.get(number, number)}", ()
    for kind, subject in _ALONE.items():
        if kind in counts:
            return subject, names if kind in {JobKind.ANOMALY, JobKind.CONFLICT} else ()
    parts = [
        f"{verb} {kernel.plural(counts[kind], noun)}"
        for kind, (verb, noun) in _TOGETHER.items()
        if kind in counts
    ]
    if JobKind.CHECK not in counts:
        return f"run: {', '.join(parts) or 'the work a session left'}", names
    if not parts:
        return "health check: repairs", ()
    return f"run: {', '.join(parts)}, repair what the health check found", names


def _distinct_names(jobs: Iterable[memory.Job]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(one.subject for one in jobs))
