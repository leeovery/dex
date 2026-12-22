"""What a run, a transcription drain and the standing view found, as data.

The rows are the ones the report surfaces render: each result carries the
report beside the rows it was rendered from, so a caller acting on the data
and an owner reading the report see one set of facts. A key a row does not
always hold is absent when it says nothing, never null, because that is how
the surfaces read it.
"""

from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict

from .types import Need, Status

__all__ = [
    "CognitiveJob",
    "IncompleteItem",
    "OutstandingUnits",
    "ParkedUnit",
    "RunPayload",
    "RunResult",
    "StatusPayload",
    "StatusResult",
    "UnchangedItem",
    "UndescribedItem",
    "WriteupItem",
]


class WriteupItem(TypedDict):
    """An item the session writes up, and what it has to write from."""

    id: str
    reason: str


class UnchangedItem(TypedDict):
    """How many of an item's units were re-fetched to what was already stored."""

    id: str
    count: int


class ParkedUnit(TypedDict):
    """One parked unit, and what its next try or its owner waits on.

    ``need`` is the capability a waiting unit waits on, so a ``cognitive``
    row always says what its reader has to do.
    """

    item: str
    url: str
    status: Status
    reason: str
    need: NotRequired[Need]
    attempts: NotRequired[int]
    attempt_cap: NotRequired[int]
    next_try: NotRequired[str]
    resting: NotRequired[Literal[True]]
    drainable: NotRequired[Literal[True]]
    cognitive: NotRequired[Literal[True]]


class OutstandingUnits(TypedDict):
    """How many of an item's units share one outstanding state."""

    status: Status
    needs: NotRequired[Need]
    count: int


class IncompleteItem(TypedDict):
    """A touched item still owed work: how much landed, and what has not."""

    item: str
    landed: int
    total: int
    outstanding: list[OutstandingUnits]


class CognitiveJob(TypedDict):
    """A unit no provider reads, so the session does."""

    item: str
    url: str
    need: Need


class UndescribedItem(TypedDict):
    """An item carrying more media files than descriptions of them."""

    item: str
    binaries: int
    described: int


class RunPayload(TypedDict):
    """The ``enrich-report`` surface's payload."""

    counts: dict[Status, int]
    items: list[WriteupItem]
    parked: list[ParkedUnit]
    unchanged: NotRequired[list[UnchangedItem]]
    incomplete: NotRequired[list[IncompleteItem]]
    cognitive: NotRequired[list[CognitiveJob]]
    undescribed_media: NotRequired[list[UndescribedItem]]
    notes: NotRequired[list[str]]
    issues_filed: NotRequired[int]


class StatusPayload(TypedDict):
    """The ``status`` surface's payload."""

    counts: dict[Status, int]
    waiting: NotRequired[dict[Need, int]]
    parked: NotRequired[list[ParkedUnit]]
    undescribed_media: NotRequired[list[UndescribedItem]]
    orphans: NotRequired[list[str]]


@dataclass(frozen=True, slots=True, kw_only=True)
class RunResult:
    """What one drain did and left owed, with the report that says so.

    Attributes:
        report: The rendered enrich-report.
        counts: How many units this run left in each status.
        items: The items to write up: new material, and the items no source
            answers for, each with its reason.
        parked: The units this run parked.
        incomplete: The items it touched that still owe a unit.
        cognitive: The jobs only a reader can do.
        undescribed: The items short of media descriptions.
        unchanged: The items whose units re-fetched to what was stored.
        notes: What had no row of its own.
        issues_filed: How many engine issues the run filed upstream.
    """

    report: str
    counts: dict[Status, int]
    items: tuple[WriteupItem, ...]
    parked: tuple[ParkedUnit, ...]
    incomplete: tuple[IncompleteItem, ...]
    cognitive: tuple[CognitiveJob, ...]
    undescribed: tuple[UndescribedItem, ...]
    unchanged: tuple[UnchangedItem, ...]
    notes: tuple[str, ...]
    issues_filed: int


@dataclass(frozen=True, slots=True, kw_only=True)
class StatusResult:
    """What the instance holds right now, with the report that says so.

    Attributes:
        report: The rendered status and capability reports.
        counts: How many units stand in each status.
        waiting: How many units wait on each capability.
        parked: Every parked unit, by item then URL.
        undescribed: The items short of media descriptions.
        orphans: The items whose enrichment is newer than their digest.
    """

    report: str
    counts: dict[Status, int]
    waiting: dict[Need, int]
    parked: tuple[ParkedUnit, ...]
    undescribed: tuple[UndescribedItem, ...]
    orphans: tuple[str, ...]
