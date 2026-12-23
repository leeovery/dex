"""Which steps of an item's write-up are still to do, read off what each one leaves behind.

A digest pass and a wiki pass count only when they were recorded since the
write-up fell due: an item whose sources changed still has both from the
time before.
"""

from collections import Counter
from collections.abc import Collection
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Self

from dex_engine import instance_map
from dex_engine.lint import digest_fault
from dex_engine.pipeline.ownership import renamed_to
from dex_engine.pipeline.run import never_harvested, passes_recorded
from dex_engine.pipeline.types import Config, Instance
from dex_engine.run.jobs import Missing
from dex_engine.run.memory import HandedItem

__all__ = ["WriteUps"]


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteUps:
    """What the instance holds of every item's write-up, read once.

    ``unharvested`` are the items with fetched pages and no harvest pass,
    and ``placed`` those some topic of the taxonomy lists, the one for
    uncategorized shares included.
    """

    instance: Instance
    live: AbstractSet[str]
    digests: Counter[str]
    wikis: Counter[str]
    unharvested: AbstractSet[str]
    placed: AbstractSet[str]

    @classmethod
    def read(cls, instance: Instance, config: Config, left: Collection[str] = ()) -> Self:
        """Read what is on disk.

        ``left`` are the sources looked at and left, by their hash: an item
        with a page and one of those is as ready to harvest as any other.

        Raises:
            ValueError: The taxonomy won't read.
        """
        live = {path.stem for path in instance.corpus_dir.glob("*/*.md")}
        topics, _ = instance_map.load_taxonomy(instance.taxonomy_path)
        return cls(
            instance=instance,
            live=live,
            digests=passes_recorded(instance, live, "digest"),
            wikis=passes_recorded(instance, live, "wiki"),
            unharvested=frozenset(never_harvested(instance, config, left)),
            placed=frozenset(item for topic in topics.values() for item in topic.items),
        )

    def goes_by(self, item: str) -> str | None:
        """The live id ``item`` goes by now, or ``None`` once it is excluded or gone."""
        return item if item in self.live else renamed_to(item, self.live)

    def due_now(self, item: str) -> HandedItem:
        """``item`` as it stands with its write-up just fallen due."""
        return HandedItem(item=item, digests=self.digests[item], wikis=self.wikis[item])

    def lacks_digest(self, due: HandedItem) -> bool:
        """Whether no digest that reads was recorded since the write-up fell due."""
        digest = self.instance.digests_dir / f"{due.item}.md"
        torn = digest.exists() and digest_fault(digest) is not None
        return torn or self.digests[due.item] <= due.digests

    def missing(self, due: HandedItem) -> tuple[Missing, ...]:
        """The steps not done since the write-up fell due, in the order they are done."""
        item = due.item
        steps = (
            (Missing.HARVEST, item in self.unharvested),
            (Missing.DIGEST, self.lacks_digest(due)),
            (Missing.PLACE, item not in self.placed),
            (Missing.WIKI, self.wikis[item] <= due.wikis),
        )
        return tuple(step for step, lacking in steps if lacking)
