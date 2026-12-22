"""Filing the jobs no session could finish: the one way the maintainer hears of them.

What is filed is worded here and in :class:`Missing`, and holds only the
kind of job, that it was handed out three times, and what it lacked. No job
is ever given to this module, so nothing of the instance's can be. The leak
rejectors stand in the way as they do for a session's own report.
"""

import dataclasses
import datetime
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from dex_engine.pipeline import issues
from dex_engine.pipeline.observed import Observation, file_observed
from dex_engine.run.jobs import JobKind, Missing
from dex_engine.run.memory import Unfinished

__all__ = ["Filing", "file_unfinished", "observation"]

# One wording for each kind, because the filer tells reports apart by it:
# every run that gives up on a kind of job adds to one issue.
_CALLED = {
    JobKind.BRANCH: "wrong branch",
    JobKind.LEFTOVERS: "uncommitted files",
    JobKind.ANOMALY: "migration repair",
    JobKind.CONFLICT: "pull conflict",
    JobKind.REPAIR: "file repair",
    JobKind.CAPTURE: "unusable capture",
    JobKind.WRITE_UP: "write-up",
    JobKind.READ: "source to read",
    JobKind.DESCRIBE: "media description",
    JobKind.PARKED: "parked source",
    JobKind.CHECK: "health check",
}


@dataclass(frozen=True, slots=True, kw_only=True)
class Filing:
    """What came of filing: what is still to be filed, what was done, and what went wrong."""

    unfiled: tuple[Unfinished, ...] = ()
    notes: tuple[str, ...] = ()
    trouble: tuple[str, ...] = ()


def observation(job: Unfinished) -> Observation | None:
    """What is filed of ``job``, or ``None`` for one remembered in words this engine has not."""
    try:
        called = _CALLED[JobKind(job.kind)]
        missing = [Missing(word) for word in job.missing]
    except (ValueError, KeyError):
        return None
    return Observation(
        verb="run",
        expected="a session finishes a job within three handovers",
        observed=f"a job of the kind '{called}' was handed out three times, unfinished",
        steps=(
            "each handover ended with the job still owed and nothing about it changed",
            f"still missing after the third: {', '.join(missing)}",
        ),
    )


def file_unfinished(  # noqa: PLR0913 — every input is injected, none ambient
    unfiled: Sequence[Unfinished],
    *,
    enabled: bool,
    state_dir: Path,
    engine_version: str,
    today: Callable[[], datetime.date],
    gh: issues.GhRunner,
) -> Filing:
    """File each job once, keeping those that could not be for a later run.

    Args:
        unfiled: What is to be filed.
        enabled: The ``report_issues`` config gate.
        state_dir: Where the record of what was filed is kept.
        engine_version: The running engine's version.
        today: Injected clock.
        gh: The ``gh`` seam.
    """
    filing = Filing()
    budget = issues.MAX_NEW_ISSUES_PER_RUN
    for job in unfiled:
        seen = observation(job)
        if seen is None:
            continue
        if not budget:
            filing = dataclasses.replace(filing, unfiled=(*filing.unfiled, job))
            continue
        outcome = file_observed(
            seen,
            enabled=enabled,
            state_dir=state_dir,
            engine_version=engine_version,
            today=today,
            gh=gh,
        )
        budget -= outcome.filed
        said = tuple(f"{_CALLED[JobKind(job.kind)]}: {note}" for note in outcome.notes)
        filing = (
            dataclasses.replace(
                filing, unfiled=(*filing.unfiled, job), trouble=(*filing.trouble, *said)
            )
            if outcome.failed
            else dataclasses.replace(filing, notes=(*filing.notes, *said))
        )
    return filing
