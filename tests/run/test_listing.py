"""Tests for run/listing.py: whatever became of an item's sources, something is said of it."""

import dataclasses
import datetime
import itertools
import json
import shutil
from collections.abc import Mapping, Sequence

import pytest

from dex_engine import corpus
from dex_engine.capabilities import Capabilities
from dex_engine.pipeline import ledger
from dex_engine.pipeline.digest import item_digest
from dex_engine.pipeline.results import RunResult, WriteupItem
from dex_engine.pipeline.run import MAX_BLOCKED_ATTEMPTS, record_pass
from dex_engine.pipeline.types import (
    Availability,
    Cap,
    Config,
    Instance,
    Job,
    Kind,
    LedgerEntry,
    MediaFetch,
    Need,
    Status,
)
from dex_engine.pipeline.urls import work_hash
from dex_engine.run import memory
from dex_engine.run.jobs import JobKind, Missing, as_remembered
from dex_engine.run.listing import Left, Unread, what_is_left
from dex_engine.run.memory import HandedItem, Memory
from tests.conftest import FakeDriver
from tests.pipeline.test_run import NOW, TODAY, make_ctx

ONE_DAY = datetime.timedelta(days=1)
PAGE: dict[str, object] = {"kind": Kind.WEB}
MEDIA = {**PAGE, "job": Job.MEDIA}

# Every state a unit can stand in once a run is over, by what sets it apart.
STATES: dict[str, dict[str, object]] = {
    "queued": {**PAGE, "status": Status.QUEUED},
    "queued-rerun": {**PAGE, "status": Status.QUEUED, "rerun": True},
    "queued-media": {**MEDIA, "status": Status.QUEUED},
    "blocked": {**PAGE, "status": Status.BLOCKED, "attempts": 1, "reason": "busy"},
    "blocked-media": {**MEDIA, "status": Status.BLOCKED, "attempts": 1, "reason": "busy"},
    "blocked-for-good": {
        **PAGE,
        "status": Status.BLOCKED,
        "attempts": MAX_BLOCKED_ATTEMPTS,
        "reason": "busy",
    },
    "transcribe": {
        **PAGE,
        "status": Status.WAITING,
        "needs": Need.TRANSCRIBE,
        "reason": "no transcript",
    },
    "ocr": {**PAGE, "status": Status.WAITING, "needs": Need.OCR, "reason": "a scan"},
    "error": {**PAGE, "status": Status.ERROR, "error": "KeyError"},
    "error-media": {**MEDIA, "status": Status.ERROR, "error": "KeyError"},
    "manual": {**PAGE, "status": Status.MANUAL, "reason": "a paywall"},
    "manual-media": {**MEDIA, "status": Status.MANUAL, "reason": "too big"},
    "dead": {**PAGE, "status": Status.DEAD, "reason": "gone"},
    "page-lost": {**PAGE, "status": Status.DEAD, "reason": "gone", "rerun": True},
    "skipped": {**PAGE, "status": Status.SKIPPED, "reason": "ruled out"},
    "capped": {**PAGE, "status": Status.SKIPPED, "reason": "over", "cap": Cap.URL_REQUESTED},
    "done": {**PAGE, "status": Status.DONE},
    "done-media": {**MEDIA, "status": Status.DONE},
}
RESTS = {"queued-media", "blocked-media", "error-media"}
LANDED = {"done", "done-media"}
CLOSED = {"dead", "page-lost", "skipped", "capped"} | LANDED
# What makes a digest from before it out of date.
CHANGED = LANDED | {"page-lost"}
# What a session may look at and leave as it is.
TO_JUDGE = {"manual", "manual-media", "blocked-for-good"}

NOTHING_NEW = RunResult(
    report="",
    counts={},
    items=(),
    parked=(),
    incomplete=(),
    cognitive=(),
    undescribed=(),
    unchanged=(),
    notes=(),
    issues_filed=0,
)
# No source, one, or two together, in every state each can be in.
MIXES = [mix for size in range(3) for mix in itertools.combinations_with_replacement(STATES, size)]


def url_of(item: str, place: int) -> str:
    return f"https://example.test/{item}/{place}"


PHOTO = "media/ab12cd/photo.jpg"


def add_item(instance: Instance, item: str, *urls: str, media: Sequence[str] = ()) -> None:
    corpus.write_item(
        instance.corpus_dir / "2026" / f"{item}.md",
        corpus.CorpusItem(
            id=item,
            source="inbox",
            channel="inbox",
            shared_by="Sarah Collins",
            date=TODAY,
            urls=list(urls),
            kinds=["web"],
            media=list(media),
            body="Renewals slip.\n",
        ),
    )


@pytest.fixture
def items(instance: Instance) -> dict[str, tuple[str, ...]]:
    """One item for each mix, by id, with nothing written up."""
    made = {}
    for number, mix in enumerate(MIXES):
        item = f"2026-08-18-a-{'-and-a-'.join(mix) or 'note'}-{number:06x}"
        urls = [url_of(item, place) for place in range(len(mix))]
        add_item(instance, item, *urls)
        for url, name in zip(urls, mix, strict=True):
            add_unit(instance, item, url, **STATES[name])
        made[item] = mix
    return made


def add_unit(instance: Instance, item: str, url: str, **state: object) -> None:
    """Record how one source of ``item`` stands, with a page on disk where one landed."""
    path = None
    if state["status"] is Status.DONE:
        path = f"enrichment/{item}/web-{work_hash(url)[:6]}.md"
        (instance.root / path).parent.mkdir(parents=True, exist_ok=True)
        (instance.root / path).write_text("What a renewal costs.\n")
    ledger.append(
        instance.ledger_path,
        LedgerEntry(
            hash=work_hash(url),
            url=url,
            item=item,
            engine="0.2.0",
            date=TODAY,
            path=path,
            **{"at": NOW, **state},  # ty: ignore[invalid-argument-type]
        ),
    )


def left(
    instance: Instance, *, media: MediaFetch, provider: bool, remembered: Memory | None = None
) -> Left:
    capabilities = Capabilities(transcribers=(), extractors=(), ocr_providers=())
    ctx = make_ctx(
        instance,
        FakeDriver(),
        config=Config(media_fetch=media),
        capabilities=capabilities,
        provider_available=lambda _need, _format: Availability(ok=provider, reason="r"),
    )
    return what_is_left(ctx, NOTHING_NEW, remembered or Memory())


def looked_at(found: Left) -> tuple[memory.Job, ...]:
    """Every parked source of ``found``, as a run remembers one a session left."""
    parked = (job for job in found.jobs if job.kind is JobKind.PARKED)
    return tuple(one for job in parked for one in as_remembered(job))


def subjects(found: Left, *kinds: JobKind) -> set[str]:
    return {job.subject for job in found.jobs if job.kind in kinds}


@pytest.mark.parametrize("provider", [False, True])
@pytest.mark.parametrize("media", list(MediaFetch))
def test_every_item_not_written_up_is_a_job_or_waits_on_something_named(
    instance, items, media, provider
):
    found = left(instance, media=media, provider=provider)
    write_ups = subjects(found, JobKind.WRITE_UP)
    said = subjects(found, JobKind.PARKED, JobKind.READ) | {
        url for wait in found.waits for url in wait.urls
    }
    assert all(wait.on for wait in found.waits)
    settled = CLOSED | (RESTS if media is MediaFetch.NONE else set())
    for item, mix in items.items():
        assert (item in write_ups) == (settled.issuperset(mix)), mix
        for place, name in enumerate(mix):
            assert (url_of(item, place) in said) == (name not in settled), (mix, name)


def hold_nothing(instance: Instance, items: Mapping[str, Sequence[str]]) -> None:
    """Leave each item with its note and whatever landed."""


def hold_a_photo(instance: Instance, items: Mapping[str, Sequence[str]]) -> None:
    (instance.root / PHOTO).parent.mkdir(parents=True)
    (instance.root / PHOTO).write_bytes(b"\x01photo")
    for item, mix in items.items():
        add_item(instance, item, *(url_of(item, n) for n in range(len(mix))), media=[PHOTO])


def hold_a_description(instance: Instance, items: Mapping[str, Sequence[str]]) -> None:
    for item in items:
        (instance.enrichment_dir / item).mkdir(parents=True, exist_ok=True)
        (instance.enrichment_dir / item / "media-1.md").write_text("A price list.\n")


def lose_a_photo(instance: Instance, items: Mapping[str, Sequence[str]]) -> None:
    hold_a_photo(instance, items)
    (instance.root / PHOTO).unlink()


@pytest.mark.parametrize("hold", [hold_nothing, hold_a_photo, hold_a_description, lose_a_photo])
@pytest.mark.parametrize("provider", [False, True])
@pytest.mark.parametrize("media", list(MediaFetch))
def test_nor_is_one_forgotten_once_what_is_parked_was_looked_at_and_left(
    instance, items, media, provider, hold
):
    """An item is a job, or waits on something named, or is named with what was left.

    One is a job once there is anything of it to read, wherever that is.
    """
    hold(instance, items)
    held = hold in {hold_a_photo, hold_a_description}
    before = left(instance, media=media, provider=provider)
    remembered = Memory(left=looked_at(before))
    found = left(instance, media=media, provider=provider, remembered=remembered)
    write_ups = {job.subject: job for job in found.jobs if job.kind is JobKind.WRITE_UP}
    unread = {one.item: set(one.urls) for one in found.unread}
    said = subjects(found, JobKind.READ) | {url for wait in found.waits for url in wait.urls}
    settled = CLOSED | TO_JUDGE | (RESTS if media is MediaFetch.NONE else set())
    for item, mix in items.items():
        in_the_way = {url_of(item, place) for place, name in enumerate(mix) if name not in settled}
        were_left = {url_of(item, place) for place, name in enumerate(mix) if name in TO_JUDGE}
        assert in_the_way <= said, mix
        nothing_read = were_left and not held and not LANDED.intersection(mix)
        assert (item in write_ups) == (not in_the_way and not nothing_read), mix
        assert unread.get(item, set()) == (
            were_left if nothing_read and not in_the_way else set()
        ), mix
        if item in write_ups:
            [_, *details] = write_ups[item].rows[0].get("details", [])
            assert {
                f"could not be read, which the digest is to say: {url} ({STATES[name]['reason']})"
                for url, name in ((url_of(item, n), name) for n, name in enumerate(mix))
                if url in were_left
            } == set(details), mix


def digest(instance: Instance, item: str, at: datetime.datetime = NOW) -> None:
    ctx = make_ctx(instance, FakeDriver(), today=at.date, now=lambda: at)
    payload = {"id": item, "signal": "high", "topics": ["renewals"], "facts": ["Slips."]}
    instance.cache_dir.mkdir(exist_ok=True)
    (instance.cache_dir / "digest.json").write_text(json.dumps(payload))
    item_digest(instance.cache_dir / "digest.json", ctx=ctx)


def place(instance: Instance, *items: str, topic: str = "renewals") -> None:
    """Have the taxonomy record these items, and no other."""
    topics = {topic: {"items": list(items)}}
    instance.taxonomy_path.write_text(json.dumps({"topics": topics, "entities": {}}))


@pytest.mark.parametrize("hold", [hold_nothing, lose_a_photo])
@pytest.mark.parametrize("whole", [False, True])
@pytest.mark.parametrize("were_left", [False, True])
def test_one_digested_is_a_job_once_it_is_owed_again_whatever_there_is_of_it_to_read(
    instance, items, were_left, whole, hold
):
    """A change since its digest makes it owed, and so does the rest of a write-up undone."""
    hold(instance, items)
    for item in items:
        digest(instance, item, NOW - ONE_DAY)
        if whole:
            record_pass(make_ctx(instance, FakeDriver()), item, "wiki")
    placed = "2026-08-18-another-ffffff"
    add_item(instance, placed)
    digest(instance, placed)
    place(instance, placed, *(items if whole else ()))
    before = left(instance, media=MediaFetch.LEAD, provider=False)
    remembered = Memory(left=looked_at(before) if were_left else ())
    found = left(instance, media=MediaFetch.LEAD, provider=False, remembered=remembered)
    write_ups = subjects(found, JobKind.WRITE_UP)
    said = subjects(found, JobKind.PARKED, JobKind.READ) | {
        url for wait in found.waits for url in wait.urls
    }
    settled = CLOSED | (TO_JUDGE if were_left else set())
    for item, mix in items.items():
        in_the_way = {url_of(item, place) for place, name in enumerate(mix) if name not in settled}
        assert in_the_way <= said, mix
        owed = not whole or CHANGED.intersection(mix)
        assert (item in write_ups) == bool(owed and not in_the_way), mix
    assert found.unread == ()


class TestASourceLeft:
    """An item whose page landed, and led its session to another that never came."""

    ITEM = "2026-08-18-renewals-slip-ab12cd"
    HOME = "https://example.test/pricing"
    LINK = "https://example.test/walled"

    @pytest.fixture
    def item(self, instance: Instance) -> Instance:
        add_item(instance, self.ITEM, self.HOME, self.LINK)
        add_unit(instance, self.ITEM, self.HOME, **STATES["done"])
        add_unit(instance, self.ITEM, self.LINK, **STATES["manual"])
        return instance

    @staticmethod
    def found(instance: Instance, *left: memory.Job, begun: datetime.date | None = None) -> Left:
        ctx = make_ctx(instance, FakeDriver())
        return what_is_left(ctx, NOTHING_NEW, Memory(left=left, begun=begun))

    def test_holds_its_item_back_until_it_is_left(self, item):
        found = self.found(item)
        assert [job.kind for job in found.jobs] == [JobKind.PARKED]
        assert found.held == {self.ITEM}
        again = self.found(item, *looked_at(found))
        [write_up] = [job for job in again.jobs if job.kind is JobKind.WRITE_UP]
        assert (write_up.subject, again.held, again.unread) == (self.ITEM, frozenset(), ())
        assert Missing.HARVEST in write_up.missing

    def test_is_taken_as_left_where_it_stood_before_runs_were_remembered(self, item):
        found = self.found(item, begun=TODAY + ONE_DAY)
        [write_up] = [job for job in found.jobs if job.kind is JobKind.WRITE_UP]
        assert write_up.subject == self.ITEM
        assert f"could not be read, which the digest is to say: {self.LINK} (a paywall)" in (
            write_up.rows[0].get("details", [])
        )

    def test_is_not_said_to_be_unread_where_an_earlier_copy_of_it_stands(self, item):
        add_unit(item, self.ITEM, self.LINK, **STATES["done"])
        add_unit(item, self.ITEM, self.LINK, **STATES["manual"], rerun=True)
        found = self.found(item, *looked_at(self.found(item)))
        [write_up] = [job for job in found.jobs if job.kind is JobKind.WRITE_UP]
        assert "could not be read" not in str(write_up.rows)

    def test_holds_it_back_again_once_something_about_it_changed(self, item):
        was = looked_at(self.found(item))
        add_unit(item, self.ITEM, self.LINK, **{**STATES["manual"], "reason": "a thin page"})
        assert subjects(self.found(item, *was), JobKind.WRITE_UP) == set()

    def test_of_an_item_with_nothing_else_is_named_with_it(self, item):
        shutil.rmtree(item.enrichment_dir / self.ITEM)
        found = self.found(item, *looked_at(self.found(item)))
        assert subjects(found, JobKind.WRITE_UP) == set()
        assert found.unread == (Unread(item=self.ITEM, urls=(self.LINK,)),)
        assert found.held == {self.ITEM}

    def test_is_told_of_where_the_item_was_digested_and_has_lost_its_only_page_since(self, item):
        """Its digest states what is gone, and only another can say so."""
        digest(item, self.ITEM)
        place(item, self.ITEM)
        record_pass(make_ctx(item, FakeDriver()), self.ITEM, "wiki")
        shutil.rmtree(item.enrichment_dir / self.ITEM)
        add_unit(item, self.ITEM, self.HOME, **STATES["page-lost"], at=NOW + ONE_DAY)
        found = self.found(item, *looked_at(self.found(item)))
        [write_up] = [job for job in found.jobs if job.kind is JobKind.WRITE_UP]
        assert Missing.DIGEST in write_up.missing
        assert (found.held, found.unread) == (frozenset(), ())
        assert f"could not be read, which the digest is to say: {self.LINK} (a paywall)" in (
            write_up.rows[0].get("details", [])
        )

    def test_of_an_item_sharing_a_page_that_landed_under_another_it_is_written_up(self, item):
        other = "2026-08-18-shared-too-cd34ef"
        link = "https://example.test/also-walled"
        add_item(item, other, self.HOME, link)
        add_unit(item, other, link, **STATES["manual"])
        found = self.found(item, *looked_at(self.found(item)))
        assert subjects(found, JobKind.WRITE_UP) == {self.ITEM, other}
        assert found.unread == ()

    def test_of_an_item_with_only_a_desktops_files_or_half_a_page_is_unread(self, item):
        shutil.rmtree(item.enrichment_dir / self.ITEM)
        (item.enrichment_dir / self.ITEM).mkdir()
        for name in (".DS_Store", "web-1.md.tmp"):
            (item.enrichment_dir / self.ITEM / name).write_text("x")
        found = self.found(item, *looked_at(self.found(item)))
        assert found.unread == (Unread(item=self.ITEM, urls=(self.LINK,)),)

    def test_of_an_item_that_will_not_read_since_stops_nothing(self, item):
        remembered = looked_at(self.found(item))
        shutil.rmtree(item.enrichment_dir / self.ITEM)
        (item.corpus_dir / "2026" / f"{self.ITEM}.md").write_text("no frontmatter\n")
        assert subjects(self.found(item, *remembered), JobKind.WRITE_UP) == set()

    def test_leaves_the_item_digested_as_any_other_is(self, item):
        """Nothing of the verb's minds that a source of the item never came."""
        digest(item, self.ITEM)
        assert self.found(item, *looked_at(self.found(item))).writing == ()


@pytest.mark.parametrize("media", list(MediaFetch))
def test_none_is_listed_again_once_it_is_written_up(instance, items, media):
    instance.digests_dir.mkdir()
    ctx = make_ctx(instance, FakeDriver())
    for item in items:
        record_pass(ctx, item, "digest")
        (instance.digests_dir / f"{item}.md").write_text("- Slips.\n")
    assert subjects(left(instance, media=media, provider=False), JobKind.WRITE_UP) == set()


@pytest.mark.parametrize(
    ("state", "on"),
    [
        ("queued-rerun", "their turn in the queue"),
        ("blocked", "the engine's own retries"),
        ("transcribe", "a provider for `transcribe`"),
        ("error", "a newer engine release"),
    ],
)
def test_what_a_source_waits_on_is_named(instance, items, state, on):
    found = left(instance, media=MediaFetch.LEAD, provider=False)
    [item] = [item for item, mix in items.items() if mix == (state,)]
    [wait] = [wait for wait in found.waits if url_of(item, 0) in wait.urls]
    assert wait.on == on


@pytest.mark.usefixtures("items")
def test_one_a_provider_is_here_for_waits_on_the_engine_itself(instance):
    found = left(instance, media=MediaFetch.LEAD, provider=True)
    assert not any(wait.on.startswith("a provider for") for wait in found.waits)


@pytest.mark.parametrize("state", list(STATES))
def test_a_source_of_an_item_gone_since_asks_for_no_write_up(instance, state):
    """An exclusion takes its files, and its line names an item there is none of."""
    add_unit(instance, "2026-08-18-gone-ab12cd", "https://example.test/gone", **STATES[state])
    shutil.rmtree(instance.enrichment_dir / "2026-08-18-gone-ab12cd", ignore_errors=True)
    found = left(instance, media=MediaFetch.LEAD, provider=False)
    again = left(
        instance, media=MediaFetch.LEAD, provider=False, remembered=Memory(left=looked_at(found))
    )
    for each in (found, again):
        assert subjects(each, JobKind.WRITE_UP) == set()


def test_media_the_config_keeps_resting_holds_no_later_digest_back(instance):
    item, page = "2026-08-18-renewals-slip-ab12cd", "https://example.test/pricing"
    add_item(instance, item, page)
    digest(instance, item, NOW - ONE_DAY)
    record_pass(make_ctx(instance, FakeDriver()), item, "wiki")
    place(instance, item)
    add_unit(instance, item, page, **STATES["done"])
    add_unit(instance, item, "https://example.test/lead.jpg", **STATES["queued-media"])
    (instance.enrichment_dir / item).mkdir(exist_ok=True)
    found = left(instance, media=MediaFetch.NONE, provider=False)
    assert subjects(found, JobKind.WRITE_UP) == {item}


def test_one_with_no_retry_left_is_for_a_session_and_waits_on_nothing(instance, items):
    found = left(instance, media=MediaFetch.LEAD, provider=False)
    [item] = [item for item, mix in items.items() if mix == ("blocked-for-good",)]
    assert url_of(item, 0) in subjects(found, JobKind.PARKED)
    assert not any(url_of(item, 0) in wait.urls for wait in found.waits)


class TestAWriteUpNoPassListed:
    """One whose digest went in and nothing after it: its session died there."""

    ITEM = "2026-08-18-renewals-slip-ab12cd"
    PLACED = "2026-08-18-invoices-go-out-late-cd34ef"

    @pytest.fixture
    def digested(self, instance: Instance) -> Instance:
        for item in (self.ITEM, self.PLACED):
            add_item(instance, item)
            digest(instance, item)
        place(instance, self.PLACED)
        return instance

    @staticmethod
    def found(instance: Instance, *, writing: tuple[HandedItem, ...] = ()) -> Left:
        return what_is_left(make_ctx(instance, FakeDriver()), NOTHING_NEW, Memory(writing=writing))

    def test_owes_the_rest_of_it(self, digested):
        found = self.found(digested)
        [job] = found.jobs
        assert (job.kind, job.subject) == (JobKind.WRITE_UP, self.ITEM)
        assert job.missing == (Missing.PLACE, Missing.WIKI)
        assert job.rows[0].get("details") == [
            "its digest is in, and the rest of its write-up is not"
        ]

    def test_is_remembered_until_the_last_step(self, digested):
        writing = self.found(digested).writing
        place(digested, self.ITEM, self.PLACED)
        assert self.found(digested).jobs == ()  # with no memory, this much is as good as whole
        [job] = self.found(digested, writing=writing).jobs
        assert job.missing == (Missing.WIKI,)
        record_pass(make_ctx(digested, FakeDriver()), self.ITEM, "wiki")
        assert self.found(digested, writing=writing) == Left()

    def test_owes_no_other_digest_where_no_pass_records_the_one_it_has(self, digested):
        digested.passes_path.unlink()
        [job] = self.found(digested).jobs
        assert job.missing == (Missing.PLACE, Missing.WIKI)

    @pytest.mark.parametrize("topic", ["renewals", "uncategorized-shares"])
    def test_is_whole_once_any_topic_records_it(self, digested, topic):
        """Those written up before a wiki pass was recorded have a place and nothing else."""
        place(digested, self.ITEM, self.PLACED, topic=topic)
        assert self.found(digested) == Left()

    def test_is_whole_once_a_wiki_pass_does(self, digested):
        record_pass(make_ctx(digested, FakeDriver()), self.ITEM, "wiki")
        assert self.found(digested) == Left()

    def test_is_whole_where_a_topic_records_it_by_an_id_it_had(self, digested):
        place(digested, "2026-08-18-renewals-ab12cd", self.PLACED)
        assert self.found(digested) == Left()

    @pytest.mark.parametrize("taxonomy", [None, {}, {"topics": {"renewals": {"items": []}}}])
    def test_is_never_told_from_a_taxonomy_that_records_no_item(self, digested, taxonomy):
        """That of an instance from before it had one: nothing in it was ever placed."""
        digested.taxonomy_path.unlink()
        if taxonomy is not None:
            digested.taxonomy_path.write_text(json.dumps(taxonomy))
        assert self.found(digested) == Left()

    def test_is_never_told_from_one_that_will_not_read(self, digested):
        digested.taxonomy_path.write_text("{torn")
        with pytest.raises(ValueError, match=r"taxonomy\.json"):
            self.found(digested)


class TestAWriteUpListedBefore:
    """One no pass has listed may predate the records of its other steps, and owes its digest."""

    ITEM = "2026-08-18-renewals-slip-ab12cd"
    DUE = HandedItem(item=ITEM, digests=0, wikis=0)

    @pytest.fixture
    def digested(self, instance: Instance) -> Instance:
        add_item(instance, self.ITEM)
        digest(instance, self.ITEM)
        return instance

    @staticmethod
    def found(instance: Instance, *writing: HandedItem, named: tuple[str, ...] = ()) -> Left:
        items = tuple(WriteupItem(id=item, reason="1 new enrichment file") for item in named)
        enriched = dataclasses.replace(NOTHING_NEW, items=items)
        return what_is_left(make_ctx(instance, FakeDriver()), enriched, Memory(writing=writing))

    def test_owes_every_step_until_the_last(self, digested):
        found = self.found(digested, self.DUE)
        assert [job.missing for job in found.jobs] == [(Missing.PLACE, Missing.WIKI)]
        assert found.writing == (self.DUE,)
        assert self.found(digested) == Left()

    def test_is_credited_with_a_pass_recorded_after_a_torn_line(self, digested):
        with digested.passes_path.open("a") as passes:
            passes.write('\n{"item": "2026-08-\n')
        record_pass(make_ctx(digested, FakeDriver()), self.ITEM, "wiki")
        assert [job.missing for job in self.found(digested, self.DUE).jobs] == [(Missing.PLACE,)]

    def test_is_forgotten_once_it_is_whole(self, digested):
        record_pass(make_ctx(digested, FakeDriver()), self.ITEM, "wiki")
        place(digested, self.ITEM)
        assert self.found(digested, self.DUE) == Left()

    def test_owes_another_digest_once_a_pass_changed_what_it_holds(self, digested):
        """On the day of the last, which no date in the state on disk would tell."""
        found = self.found(digested, self.DUE, named=(self.ITEM,))
        assert found.writing == (HandedItem(item=self.ITEM, digests=1, wikis=0),)
        [job] = found.jobs
        assert Missing.DIGEST in job.missing

    def test_is_credited_with_a_wiki_pass_made_before_its_digest(self, digested):
        record_pass(make_ctx(digested, FakeDriver()), self.ITEM, "wiki")
        (digested.digests_dir / f"{self.ITEM}.md").unlink()
        digested.passes_path.write_text(
            "".join(
                line
                for line in digested.passes_path.read_text().splitlines(keepends=True)
                if '"digest"' not in line
            )
        )
        found = self.found(digested, self.DUE)
        assert found.writing == (self.DUE,)
        assert [job.missing for job in found.jobs] == [(Missing.DIGEST, Missing.PLACE)]

    def test_is_known_by_the_name_it_was_given_since(self, digested):
        renamed = "2026-08-18-renewals-late-ab12cd"
        was = digested.corpus_dir / "2026" / f"{self.ITEM}.md"
        add_item(digested, renamed)
        was.unlink()
        (digested.digests_dir / f"{self.ITEM}.md").rename(digested.digests_dir / f"{renamed}.md")
        gone = HandedItem(item="2026-08-01-gone-ffffff", digests=0, wikis=0)
        found = self.found(digested, gone, self.DUE)
        assert [one.item for one in found.writing] == [renamed]
        assert [job.subject for job in found.jobs] == [renamed]

    def test_is_gone_with_its_item(self, digested):
        (digested.corpus_dir / "2026" / f"{self.ITEM}.md").unlink()
        assert self.found(digested, self.DUE) == Left()


@pytest.mark.usefixtures("items")
@pytest.mark.parametrize(
    ("begun", "judged"), [(None, False), (TODAY, False), (TODAY + ONE_DAY, True)]
)
def test_only_what_was_parked_before_the_memory_began_was_judged_before(instance, begun, judged):
    ctx = make_ctx(instance, FakeDriver())
    found = what_is_left(ctx, NOTHING_NEW, Memory(begun=begun))
    parked = subjects(found, JobKind.PARKED)
    assert parked
    assert {one.subject for one in found.judged} == (parked if judged else set())


def test_an_item_that_will_not_read_is_to_be_mended_and_not_written_up(instance):
    item = "2026-08-18-torn-ab12cd"
    path = f"corpus/2026/{item}.md"
    (instance.corpus_dir / "2026").mkdir()
    (instance.root / path).write_text("no frontmatter\n")
    ctx = make_ctx(instance, FakeDriver(), today=lambda: datetime.date(2026, 8, 20))
    broken = dataclasses.replace(NOTHING_NEW, broken=({"path": path, "why": "no fence"},))
    found = what_is_left(ctx, broken, Memory())
    assert [(job.kind, job.subject) for job in found.jobs] == [(JobKind.REPAIR, path)]
