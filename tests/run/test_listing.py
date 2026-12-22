"""Tests for run/listing.py: whatever became of an item's sources, something is said of it."""

import dataclasses
import datetime
import itertools

import pytest

from dex_engine import corpus
from dex_engine.capabilities import Capabilities
from dex_engine.pipeline import ledger
from dex_engine.pipeline.results import RunResult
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
from dex_engine.run.jobs import JobKind
from dex_engine.run.listing import Left, what_is_left
from tests.conftest import FakeDriver
from tests.pipeline.test_run import NOW, TODAY, make_ctx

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


@pytest.fixture
def items(instance: Instance) -> dict[str, tuple[str, ...]]:
    """One item for each mix, by id, with nothing written up."""
    made = {}
    for number, mix in enumerate(MIXES):
        item = f"2026-08-18-a-{'-and-a-'.join(mix) or 'note'}-{number:06x}"
        urls = [url_of(item, place) for place in range(len(mix))]
        corpus.write_item(
            instance.corpus_dir / "2026" / f"{item}.md",
            corpus.CorpusItem(
                id=item,
                source="inbox",
                channel="inbox",
                shared_by="Sarah Collins",
                date=TODAY,
                urls=urls,
                kinds=["web"],
                body="Renewals slip.\n",
            ),
        )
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
    return what_is_left(ctx, NOTHING_NEW)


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


def test_an_item_that_will_not_read_is_to_be_mended_and_not_written_up(instance):
    item = "2026-08-18-torn-ab12cd"
    path = f"corpus/2026/{item}.md"
    (instance.corpus_dir / "2026").mkdir()
    (instance.root / path).write_text("no frontmatter\n")
    ctx = make_ctx(instance, FakeDriver(), today=lambda: datetime.date(2026, 8, 20))
    broken = dataclasses.replace(NOTHING_NEW, broken=({"path": path, "why": "no fence"},))
    found = what_is_left(ctx, broken)
    assert [(job.kind, job.subject) for job in found.jobs] == [(JobKind.REPAIR, path)]
