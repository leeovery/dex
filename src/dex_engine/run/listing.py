"""Everything an instance owes, read off the state on disk: what a session does, and what waits.

Whatever an item is held up by, it is in one or the other. An item that is
in neither is one nobody would ever write up, with nothing saying so.
"""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from dex_engine.pipeline import ledger
from dex_engine.pipeline.ownership import unit_owners
from dex_engine.pipeline.results import ParkedUnit, RunResult, needs_you
from dex_engine.pipeline.run import (
    RunContext,
    digested_items,
    is_resting,
    items_owing_work,
    status_result,
)
from dex_engine.pipeline.types import Config, Instance, LedgerEntry, Status
from dex_engine.run import jobs
from dex_engine.run.jobs import Job

__all__ = ["Left", "Wait", "what_is_left"]


@dataclass(frozen=True, slots=True, kw_only=True)
class Wait:
    """Sources nobody has to act on yet, and what they wait on."""

    on: str
    urls: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class Left:
    """What an instance owes: the jobs only a session can do, and what waits on something else."""

    jobs: tuple[Job, ...] = ()
    waits: tuple[Wait, ...] = ()


def what_is_left(context: RunContext, enriched: RunResult) -> Left:
    """Read off the instance everything it owes, joined with what ``enriched`` changed."""
    instance = context.instance
    entries = ledger.load(instance.ledger_path)
    owners = unit_owners(instance.root, entries, context.drivers)
    standing = status_result(context)
    owing = items_owing_work(instance, entries, owners, context.config)
    # Nothing can be written up from an item file that won't read, and
    # mending it is a job of its own.
    held = owing | {Path(file["path"]).stem for file in enriched.broken}
    return Left(
        jobs=(
            *jobs.write_ups(
                instance,
                named=enriched.items,
                owing_digest=[*standing.orphans, *_undigested(instance)],
                owing_units=held,
            ),
            *jobs.parked(standing.parked),
            *jobs.undescribed(standing.undescribed),
            *(jobs.unreadable_item(file) for file in enriched.broken),
        ),
        waits=_waits(standing.parked, entries, context.config),
    )


def _undigested(instance: Instance) -> Collection[str]:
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
