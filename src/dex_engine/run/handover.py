"""What became of the jobs sessions were handed, once a pass knows what is still owed.

A job is known by what it is about, and by a fingerprint of how that
stands. One no longer owed is closed, and one whose fingerprint changed is
under way. A parked source, or a failure of the health check, that is as it
was when its session came back was looked at and left.

A try is counted by the list and never by the job: a session cut short works
the first few jobs of a long one, and says nothing about the rest. So a list
nobody came back from counts none, and one a session came back from counts
one against each of its jobs only if not one of them had changed.

What was left stays off the list until it changes, and so does what was
tried too often, which a new engine release brings back as well. A job that
all the rest of a run would build on is listed again however often it was
tried, because setting it aside would only hide it.

A pass finds what is owed a step at a time, and one that ends early can tell
what became of some jobs and not of others. So a list stands until one pass
has told of every job on it, and its tries are counted then.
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
    "Tally",
    "at_release",
    "came_back",
    "check_logged",
    "count_tries",
    "given",
    "looked_at",
    "not_looked_at",
    "reckon",
    "work_done",
]

TRIES = 3


@dataclass(frozen=True, slots=True, kw_only=True)
class Reckoning:
    """What one step of a pass makes of the jobs it found, held against those handed out.

    Attributes:
        kept: The memory, with every job this settled off its list.
        owed: The jobs for a session.
        closed: What was handed out and is owed no longer.
        left: What still stands, and was looked at and left.
        set_aside: What still stands and was set aside, with what it lacks.
        unchanged: What was handed out and stands as it did.
        listed: The kind and subject of all of the jobs handed out that this
            tells of, whatever became of them.
        unfinished: The lists no session came back from with some of this on
            them still owed.
    """

    kept: Memory
    owed: tuple[Job, ...] = ()
    closed: tuple[memory.Job, ...] = ()
    left: tuple[memory.Job, ...] = ()
    set_aside: Mapping[memory.Job, tuple[Missing, ...]] = dataclasses.field(default_factory=dict)
    unchanged: frozenset[memory.Job] = frozenset()
    listed: frozenset[tuple[str, str]] = frozenset()
    unfinished: tuple[Handover, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class Tally:
    """What a pass hands on once every list it could tell all of is counted.

    Attributes:
        kept: The memory, with those lists gone from it.
        owed: The jobs for a session, each saying how often it was tried.
        set_aside: What has just been tried too often, with what it lacks.
        spent: Whether the session just back has tried all of ``owed``, and
            would only be told the same by trying again.
    """

    kept: Memory
    owed: tuple[Job, ...] = ()
    set_aside: Mapping[memory.Job, tuple[Missing, ...]] = dataclasses.field(default_factory=dict)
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


def at_release(kept: Memory, engine: str) -> Memory:
    """The memory as ``engine`` takes it up.

    What an earlier release gave up on is owed again, its tries begun
    afresh: this one may have mended what stood in the way.
    """
    if kept.engine == engine:
        return kept
    return dataclasses.replace(kept, engine=engine, tries=(), set_aside=(), unfiled=())


def given(kept: Memory) -> tuple[Handover, ...]:
    """Every list no pass has told of every job on, the oldest first."""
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
    moved = kept.handover.moved or bool(closed)
    handover = dataclasses.replace(kept.handover, jobs=rest, back=True, moved=moved)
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
        if handover not in lists:
            return handover
        return _keeping(handover, lambda one: one != CHECK and one not in seen)

    return dataclasses.replace(
        kept,
        handover=without(kept.handover) if kept.handover else None,
        carried=tuple(map(without, kept.carried)),
        left=_distinct((*kept.left, *(one for one in seen if one != CHECK))),
    )


def looked_at(kept: Memory) -> frozenset[memory.Job]:
    """What was looked at and left, by the session just back or before it, if it still stands."""
    handed = (one for handover in given(kept) if handover.back for one in handover.jobs)
    return frozenset((*kept.left, *filter(_may_be_left, handed)))


def not_looked_at(kept: Memory, found: Iterable[memory.Job]) -> tuple[memory.Job, ...]:
    """Those of ``found`` neither left nor set aside, by the session just back or before it."""
    return tuple(one for one in found if one not in {*looked_at(kept), *kept.set_aside})


def reckon(
    kept: Memory, found: Sequence[Job], *, settles: Callable[[memory.Job], bool]
) -> Reckoning:
    """Hold what one step of a pass found owed against what sessions were handed.

    Args:
        kept: The memory.
        found: The jobs found.
        settles: Whether a job that is not in ``found`` is owed no longer,
            where otherwise this step cannot tell.
    """
    now = _Found.of(found, settles)
    lists = given(kept)
    told = _distinct(one for handover in lists for one in handover.jobs if now.tells_of(one))
    seen = looked_at(kept)
    just_left = (one for one in told if one in seen and one in now.standing)
    left = _distinct((*filter(now.bears_out, kept.left), *just_left))
    set_aside = tuple(filter(now.bears_out, kept.set_aside))
    gone = {*left, *set_aside}

    def stays(one: memory.Job) -> bool:
        return now.bears_out(one) and one not in left

    return Reckoning(
        kept=dataclasses.replace(
            kept,
            handover=_keeping(kept.handover, stays) if kept.handover else None,
            carried=tuple(_keeping(handover, stays) for handover in kept.carried),
            tries=tuple(tries for tries in kept.tries if now.bears_out(tries.job)),
            left=left,
            set_aside=set_aside,
        ),
        owed=tuple(
            _covering(job, rest)
            for job in found
            if (rest := tuple(one for one in as_remembered(job) if one not in gone))
        ),
        closed=tuple(one for one in told if _name(one) not in now.names),
        left=tuple(one for one in left if one in now.standing),
        set_aside={one: now.standing[one].missing for one in set_aside if one in now.standing},
        unchanged=frozenset(one for one in told if one in now.standing and one not in left),
        listed=frozenset(map(_name, told)),
        unfinished=tuple(
            handover
            for handover in lists
            if not handover.back and any(_name(one) in now.names for one in handover.jobs)
        ),
    )


def count_tries(kept: Memory, owed: Sequence[Job], made: Iterable[Reckoning]) -> Tally:
    """Count a try against each job of every list this pass has told all of, where one is due.

    Args:
        kept: The memory, as the last of ``made`` left it.
        owed: The jobs the pass ends with.
        made: What each step of it made of what it found.
    """
    made = tuple(made)
    standing = {one: job for job in owed for one in as_remembered(job)}
    # A job a step found and the pass then gave up listing is still to be told of.
    told = {one for each in made for one in each.unchanged} & {*standing, *kept.set_aside}
    counted = [handover for handover in given(kept) if told.issuperset(handover.jobs)]
    tried = Counter(
        one
        for handover in counted
        if handover.back and not handover.moved
        for one in handover.jobs
        if one in standing and one.kind != JobKind.DIRECTIVE
    )
    before = {tries.job: tries.count for tries in kept.tries}
    counts = Counter(before) + tried
    out_of_tries = [one for one in tried if before.get(one, 0) < TRIES <= counts[one]]
    dropped = {one: standing[one] for one in out_of_tries if not standing[one].stands}

    listed = frozenset[tuple[str, str]]().union(*(each.listed for each in made))
    still = tuple(
        _told_of(_covering(job, rest), max(counts[one] for one in rest), told, listed)
        for job in owed
        if (rest := tuple(one for one in as_remembered(job) if one not in dropped))
    )
    just_tried = {one for handover in given(kept) if handover.back for one in handover.jobs}
    return Tally(
        kept=dataclasses.replace(
            kept,
            handover=None if kept.handover in counted else kept.handover,
            carried=tuple(handover for handover in kept.carried if handover not in counted),
            tries=tuple(Tries(job=one, count=n) for one, n in counts.items() if one not in dropped),
            set_aside=_distinct((*kept.set_aside, *dropped)),
            unfiled=_to_file(kept.unfiled, {one: standing[one] for one in out_of_tries}),
        ),
        owed=still,
        set_aside={one: job.missing for one, job in dropped.items()},
        spent=bool(still)
        and all(
            one in just_tried and _exhausted(job, counts[one])
            for job in still
            for one in as_remembered(job)
        ),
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


def _keeping(handover: Handover, stays: Callable[[memory.Job], bool]) -> Handover:
    """The list with only the jobs that stay on it, moved if any went."""
    jobs = tuple(filter(stays, handover.jobs))
    return dataclasses.replace(
        handover, jobs=jobs, moved=handover.moved or len(jobs) < len(handover.jobs)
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


def _told_of(
    job: Job,
    count: int,
    unchanged: AbstractSet[memory.Job],
    listed: AbstractSet[tuple[str, str]],
) -> Job:
    """``job`` saying how often it was tried and what it still lacks, if it was ever listed."""
    parts = as_remembered(job)
    # One with its digest in is owed only because an earlier pass listed it.
    part_written = job.kind is JobKind.WRITE_UP and Missing.DIGEST not in job.missing
    if not (count or part_written or any(_name(one) in listed for one in parts)):
        return job
    if count:
        said = f"tried {_times(count)} before"
    elif job.kind is JobKind.DIRECTIVE:
        said = "given to a session before"
    else:
        changed = "" if unchanged >= {*parts} else ", and changed since"
        said = f"listed before{changed}"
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
    JobKind.CONFLICT: "merge: other files changed while the conflict was settled",
}
# What one of each other kind is called, and more than one.
_TOGETHER = {
    JobKind.WRITE_UP: ("write-up", "write-ups"),
    JobKind.READ: ("source to read", "sources to read"),
    JobKind.DESCRIBE: ("item to describe", "items to describe"),
    JobKind.PARKED: ("source to judge", "sources to judge"),
    JobKind.CAPTURE: ("capture to settle", "captures to settle"),
    JobKind.REPAIR: ("repair", "repairs"),
}


def work_done(
    jobs: Sequence[memory.Job], directives: Mapping[str, str]
) -> tuple[str, tuple[str, ...]]:
    """The commit subject for the work of a session handed ``jobs``, and what it names.

    Nothing has checked the work yet, so of a list of many jobs it says only
    what was on it.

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
    listed = [
        kernel.plural(counts[kind], *called) for kind, called in _TOGETHER.items() if kind in counts
    ]
    if JobKind.CHECK in counts:
        if not listed:
            return "health check: judged", ()
        listed.append("the health check")
    if not listed:
        return "run: a session's work", names
    return f"run: work on {', '.join(listed)}", names


def _distinct_names(jobs: Iterable[memory.Job]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(one.subject for one in jobs))
