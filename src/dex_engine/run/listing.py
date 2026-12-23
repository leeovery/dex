"""Everything an instance owes, read off the state on disk: what a session does, and what waits.

Whatever an item is held up by, it is in one or the other, or is named with
the sources of it that were looked at and left. An item that is nowhere is
one nobody would ever write up, with nothing saying so.
"""

import datetime
from collections.abc import Collection, Iterable, Iterator, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from pathlib import Path

from dex_engine.pipeline import ledger
from dex_engine.pipeline.ownership import unit_owners
from dex_engine.pipeline.results import ParkedUnit, RunResult, needs_you
from dex_engine.pipeline.run import (
    RunContext,
    digest_orphans,
    digested_items,
    is_resting,
    items_owing_work,
    status_result,
    units_owed,
    with_something_to_read,
)
from dex_engine.pipeline.types import Config, Instance, LedgerEntry, Status
from dex_engine.run import handover, jobs, memory
from dex_engine.run.jobs import Job, JobKind
from dex_engine.run.memory import HandedItem, Memory
from dex_engine.run.writeup import WriteUps

__all__ = ["Left", "Unread", "Wait", "what_is_left"]


@dataclass(frozen=True, slots=True, kw_only=True)
class Wait:
    """Sources nobody has to act on yet, and what they wait on."""

    on: str
    urls: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class Unread:
    """An item with nothing to read but its note, and the sources of it looked at and left."""

    item: str
    urls: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class Left:
    """What an instance owes: the jobs only a session can do, and what waits on something else.

    ``writing`` are the items whose write-up is due and not finished, and
    ``held`` the items a source, or a file that won't read, holds up.
    ``unread`` are those of them held up for good, by sources that were looked
    at and left. ``judged`` are the parked sources that stood before runs were
    remembered: sessions looked at every one, every day, until then.
    """

    jobs: tuple[Job, ...] = ()
    waits: tuple[Wait, ...] = ()
    writing: tuple[HandedItem, ...] = ()
    held: frozenset[str] = frozenset()
    unread: tuple[Unread, ...] = ()
    judged: tuple[memory.Job, ...] = ()


def what_is_left(context: RunContext, enriched: RunResult, remembered: Memory) -> Left:
    """Read off the instance everything it owes, joined with what ``enriched`` changed.

    An item an earlier pass listed is owed until each step of its write-up
    is done. One no pass has listed owes only its digest, because items
    written up before the other steps were recorded have no record of them.

    A source looked at and left holds no item back, so one is written up
    from whatever else there is of it, and its job names what could not be
    read. One with nothing but its note is not: a lens verdict on what
    nobody could read would only drop it.
    """
    instance, config = context.instance, context.config
    entries = ledger.load(instance.ledger_path)
    owners = unit_owners(instance.root, entries, context.drivers)
    standing = status_result(context)
    parked = jobs.parked(standing.parked)
    judged = _judged_before(remembered.begun, parked, entries)
    left = _left_of(
        units_owed(instance, entries, owners, config),
        parked,
        {*handover.looked_at(remembered), *judged},
    )
    sources = _by_item(left, owners)
    owing = items_owing_work(instance, entries, owners, config, left.keys())
    # Of these only sources that were left are outstanding.
    freed = sources.keys() - owing
    unread = freed - with_something_to_read(instance, freed, owners)
    # Nothing can be written up from an item file that won't read, and
    # mending it is a job of its own.
    held = owing | unread | {Path(file["path"]).stem for file in enriched.broken}
    never = _undigested(instance)
    undigested = {*digest_orphans(instance, config, left.keys()), *never} - held
    steps = WriteUps.read(instance, config, left.keys())
    changed = {item["id"] for item in enriched.items}
    writing = {item.item: item for item in _unfinished(steps, remembered.writing, held)}
    for item in undigested | changed:
        # One digested since it fell due, and owing another, has fallen due afresh.
        if item in changed or item not in writing or not steps.lacks_digest(writing[item]):
            writing[item] = steps.due_now(item)
    return Left(
        jobs=(
            *jobs.write_ups(
                instance,
                named=[item for item in enriched.items if item["id"] not in held],
                owing_digest=undigested,
                part_written=writing.keys() - held,
                missing=lambda item: steps.missing(writing[item]),
                left=sources,
            ),
            *parked,
            *jobs.undescribed(standing.undescribed),
            *(jobs.unreadable_item(file) for file in enriched.broken),
        ),
        waits=_waits(standing.parked, entries, config),
        writing=tuple(writing[item] for item in sorted(writing)),
        held=frozenset(held),
        unread=tuple(
            Unread(item=item, urls=tuple(one.url for one in sources[item]))
            for item in sorted(unread & never)
        ),
        judged=judged,
    )


def _left_of(
    owed: Mapping[str, LedgerEntry], parked: Iterable[Job], left: AbstractSet[memory.Job]
) -> dict[str, LedgerEntry]:
    """Those of the units ``owed`` whose job is one of those ``left``."""
    urls = {
        job.subject
        for job in parked
        if job.kind is JobKind.PARKED and left >= {*jobs.as_remembered(job)}
    }
    return {unit: entry for unit, entry in owed.items() if entry.url in urls}


def _by_item(
    units: Mapping[str, LedgerEntry], owners: Mapping[str, tuple[str, ...]]
) -> dict[str, list[LedgerEntry]]:
    held: dict[str, list[LedgerEntry]] = {}
    for unit, entry in units.items():
        for item in owners.get(unit, (entry.item,)):
            held.setdefault(item, []).append(entry)
    return held


def _unfinished(
    steps: WriteUps, writing: Iterable[HandedItem], held: Collection[str]
) -> Iterator[HandedItem]:
    """Those of ``writing`` with a step to do, or a source to wait for, by the id each has now."""
    for was in writing:
        now = steps.goes_by(was.item)
        if now is None:
            continue
        item = replace(was, item=now)
        if now in held or steps.missing(item):
            yield item


def _judged_before(
    begun: datetime.date | None, parked: Iterable[Job], entries: Mapping[str, LedgerEntry]
) -> tuple[memory.Job, ...]:
    if begun is None:
        return ()
    since = {entry.url for entry in entries.values() if entry.date >= begun}
    return tuple(
        one
        for job in parked
        if job.kind is JobKind.PARKED and job.subject not in since
        for one in jobs.as_remembered(job)
    )


def _undigested(instance: Instance) -> set[str]:
    """The items never written up, whatever became of their sources."""
    live = {path.stem for path in instance.corpus_dir.glob("*/*.md")}
    return live - digested_items(instance, live)


def _waits(
    parked: Iterable[ParkedUnit], entries: Mapping[str, LedgerEntry], config: Config
) -> tuple[Wait, ...]:
    waiting: dict[str, list[str]] = {}
    for unit in parked:
        if not needs_you(unit):
            waiting.setdefault(_waits_on(unit), []).append(unit["url"])
    for entry in entries.values():
        if entry.status is Status.QUEUED and not is_resting(entry, config):
            waiting.setdefault("their turn in the queue", []).append(entry.url)
    return tuple(Wait(on=on, urls=tuple(urls)) for on, urls in waiting.items())


def _waits_on(unit: ParkedUnit) -> str:
    if unit["status"] is Status.ERROR:
        return "a newer engine release"
    if unit["status"] is Status.WAITING and not unit.get("drainable"):
        return f"a provider for `{unit.get('need')}`"
    return "the engine's own retries"
