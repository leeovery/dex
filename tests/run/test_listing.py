"""Tests for run/listing.py: whatever became of an item's sources, something is said of it."""

import dataclasses
import datetime
import itertools
import json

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
from dex_engine.run.jobs import JobKind, Missing
from dex_engine.run.listing import Left, what_is_left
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
    "skipped": {**PAGE, "status": Status.SKIPPED, "reason": "ruled out"},
    "capped": {**PAGE, "status": Status.SKIPPED, "reason": "over", "cap": Cap.URL_REQUESTED},
    "done": {**PAGE, "status": Status.DONE},
    "done-media": {**MEDIA, "status": Status.DONE},
}
RESTS = {"queued-media", "blocked-media", "error-media"}
CLOSED = {"dead", "skipped", "capped", "done", "done-media"}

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


def add_item(instance: Instance, item: str, *urls: str) -> None:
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
            ledger.append(
                instance.ledger_path,
                LedgerEntry(
                    hash=work_hash(url),
                    url=url,
                    item=item,
                    engine="0.2.0",
                    date=TODAY,
                    at=NOW,
                    **STATES[name],  # ty: ignore[invalid-argument-type]
                ),
            )
        made[item] = mix
    return made


def left(instance: Instance, *, media: MediaFetch, provider: bool) -> Left:
    capabilities = Capabilities(transcribers=(), extractors=(), ocr_providers=())
    ctx = make_ctx(
        instance,
        FakeDriver(),
        config=Config(media_fetch=media),
        capabilities=capabilities,
        provider_available=lambda _need, _format: Availability(ok=provider, reason="r"),
    )
    return what_is_left(ctx, NOTHING_NEW, Memory())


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


def test_one_with_no_retry_left_is_for_a_session_and_waits_on_nothing(instance, items):
    found = left(instance, media=MediaFetch.LEAD, provider=False)
    [item] = [item for item, mix in items.items() if mix == ("blocked-for-good",)]
    assert url_of(item, 0) in subjects(found, JobKind.PARKED)
    assert not any(url_of(item, 0) in wait.urls for wait in found.waits)


class TestAWriteUpListedBefore:
    """One no pass has listed owes its digest alone: it may predate the other steps' records."""

    ITEM = "2026-08-18-renewals-slip-ab12cd"
    DUE = HandedItem(item=ITEM, digests=0, wikis=0)

    @pytest.fixture
    def digested(self, instance: Instance) -> Instance:
        add_item(instance, self.ITEM)
        self.digest(instance)
        return instance

    def digest(self, instance: Instance) -> None:
        ctx = make_ctx(instance, FakeDriver())
        payload = {"id": self.ITEM, "signal": "high", "topics": ["renewals"], "facts": ["Slips."]}
        instance.cache_dir.mkdir(exist_ok=True)
        (instance.cache_dir / "digest.json").write_text(json.dumps(payload))
        item_digest(instance.cache_dir / "digest.json", ctx=ctx)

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

    def test_is_forgotten_once_it_is_whole(self, digested):
        record_pass(make_ctx(digested, FakeDriver()), self.ITEM, "wiki")
        topics = {"renewals": {"items": [self.ITEM]}}
        digested.taxonomy_path.write_text(json.dumps({"topics": topics, "entities": {}}))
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
