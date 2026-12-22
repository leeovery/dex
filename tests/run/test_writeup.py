"""Tests for run/writeup.py: which steps of a write-up the instance has a record of."""

import json

import pytest

from dex_engine import corpus
from dex_engine.pipeline import ledger
from dex_engine.pipeline.types import Config, Instance, Kind, LedgerEntry, Status
from dex_engine.pipeline.urls import work_hash
from dex_engine.run.jobs import Missing
from dex_engine.run.memory import HandedItem
from dex_engine.run.writeup import WriteUps
from tests.pipeline.test_run import NOW, TODAY

ITEM = "2026-08-18-renewals-slip-ab12cd"
URL = "https://example.test/renewals"
DUE = HandedItem(item=ITEM, digests=0, wikis=0)
DIGEST = (
    f"---\nid: {ITEM}\ndate: 2026-08-18\nsignal: high\ntopics: [renewals]\nentities: []\n---\n"
    "- Renewals slip.\n"
)


def read(instance: Instance) -> WriteUps:
    return WriteUps.read(instance, Config())


def add_item(instance: Instance, item: str = ITEM) -> None:
    corpus.write_item(
        instance.corpus_dir / "2026" / f"{item}.md",
        corpus.CorpusItem(
            id=item,
            source="inbox",
            channel="inbox",
            shared_by="Sarah Collins",
            date=TODAY,
            urls=[URL],
            kinds=["web"],
            body="Renewals slip.\n",
        ),
    )


def record(instance: Instance, *stages: str, item: str = ITEM) -> None:
    with instance.passes_path.open("a") as passes:
        for stage in stages:
            passes.write(json.dumps({"stage": stage, "item": item, "date": "2026-08-18"}) + "\n")


def place(instance: Instance, topic: str) -> None:
    topics = {topic: {"items": [ITEM]}}
    instance.taxonomy_path.write_text(json.dumps({"topics": topics, "entities": {}}))


@pytest.fixture
def item(instance: Instance) -> Instance:
    """An instance holding one item, with its page fetched and nothing written up."""
    add_item(instance)
    ledger.append(
        instance.ledger_path,
        LedgerEntry(
            hash=work_hash(URL),
            url=URL,
            item=ITEM,
            engine="0.3.0",
            date=TODAY,
            at=NOW,
            kind=Kind.WEB,
            status=Status.DONE,
            path=f"enrichment/{ITEM}/web-1.md",
        ),
    )
    (instance.enrichment_dir / ITEM).mkdir(parents=True)
    (instance.enrichment_dir / ITEM / "web-1.md").write_text("A page.\n")
    return instance


def test_with_nothing_done_every_step_is_missing_in_order(item):
    assert read(item).missing(DUE) == (
        Missing.HARVEST,
        Missing.DIGEST,
        Missing.PLACE,
        Missing.WIKI,
    )


@pytest.mark.parametrize("topic", ["renewals", "uncategorized-shares"])
def test_with_all_of_them_done_none_is(item, topic):
    record(item, "harvest", "digest", "wiki")
    place(item, topic)
    assert read(item).missing(DUE) == ()


def test_one_with_no_page_fetched_owes_no_harvest_pass(instance):
    add_item(instance)
    assert Missing.HARVEST not in read(instance).missing(DUE)


def test_a_pass_recorded_before_it_fell_due_is_of_the_write_up_before(item):
    record(item, "harvest", "digest", "wiki")
    place(item, "renewals")
    steps = read(item)
    due = steps.due_now(ITEM)
    assert due == HandedItem(item=ITEM, digests=1, wikis=1)
    assert steps.missing(due) == (Missing.DIGEST, Missing.WIKI)
    record(item, "digest", "wiki")
    assert read(item).missing(due) == ()


def test_a_digest_that_does_not_read_is_none(item):
    record(item, "digest")
    item.digests_dir.mkdir()
    digest = item.digests_dir / f"{ITEM}.md"
    digest.write_text(DIGEST)
    assert not read(item).lacks_digest(DUE)
    digest.write_text("no frontmatter\n")
    assert read(item).lacks_digest(DUE)


def test_one_renamed_since_goes_by_its_new_id_with_its_passes(item):
    record(item, "digest", "wiki")
    renamed = "2026-08-18-invoices-go-out-late-ab12cd"
    (item.corpus_dir / "2026" / f"{ITEM}.md").unlink()
    add_item(item, renamed)
    steps = read(item)
    assert steps.goes_by(ITEM) == renamed
    assert steps.due_now(renamed) == HandedItem(item=renamed, digests=1, wikis=1)


def test_one_excluded_since_goes_by_none(item):
    (item.corpus_dir / "2026" / f"{ITEM}.md").unlink()
    assert read(item).goes_by(ITEM) is None
