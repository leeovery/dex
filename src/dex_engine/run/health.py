"""When the health check is due, and whether what it finds needs a session."""

import datetime
import re
from collections.abc import Iterator

from dex_engine.gitread import git_output
from dex_engine.pipeline.types import Instance

__all__ = ["due", "items_added_since", "last_judged"]

_EVERY = datetime.timedelta(days=7)
_LINT_LINE = re.compile(r"^## \[(\d{4}-\d{2}-\d{2})\] lint \|", re.MULTILINE)


def last_judged(instance: Instance, *, today: datetime.date) -> datetime.date | None:
    """The day of the last health check a session did: the newest ``lint`` line in the ops log.

    A line dated after ``today`` is a slip or a clock set wrong, and would
    keep a check from falling due until that day came.
    """
    try:
        log = (instance.wiki_dir / "log.md").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    days = (day for day in _days(_LINT_LINE.findall(log)) if day <= today)
    return max(days, default=None)


def _days(written: list[str]) -> Iterator[datetime.date]:
    for day in written:
        # A session writes the log by hand, and can name a day no month has.
        try:
            yield datetime.date.fromisoformat(day)
        except ValueError:
            continue


def due(
    last_mechanical: datetime.date | None,
    judged: datetime.date | None,
    *,
    today: datetime.date,
) -> bool:
    """Whether seven days have passed since the later of the two last checks."""
    checks = [day for day in (last_mechanical, judged) if day is not None]
    return not checks or today - max(checks) >= _EVERY


def items_added_since(instance: Instance, day: datetime.date | None) -> bool:
    """Whether a corpus item was committed after ``day``, or ever when there is no day.

    After, never on: a session logs its check once it has written up that
    day's items, so those are ones it saw. A renamed item is not a new one.
    """
    if day is None:
        return any(instance.corpus_dir.glob("*/*.md"))
    newest = git_output(
        instance.root,
        [
            "log",
            "--no-show-signature",
            "--find-renames",
            "--diff-filter=A",
            "--max-count=1",
            "--format=%cs",
            "--",
            ":(glob)corpus/*/*.md",
        ],
    )
    return bool(newest) and datetime.date.fromisoformat(newest.strip()) > day
