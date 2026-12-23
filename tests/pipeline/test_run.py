"""Tests for pipeline/run.py: the orchestrator, with fake drivers."""

import dataclasses
import datetime
import io
import json
import os
import shutil
import ssl
import time
import urllib.parse
import zipfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from dex_engine import atomic, corpus
from dex_engine.capabilities import Capabilities
from dex_engine.capabilities.transcribe.speech import cannot_tell
from dex_engine.drivers import transport as transport_mod
from dex_engine.drivers.file import FileDriver
from dex_engine.drivers.github import GitHubDriver
from dex_engine.drivers.podcast import PodcastDriver
from dex_engine.drivers.transport import HttpResponse, urllib_transport
from dex_engine.drivers.web import WebDriver
from dex_engine.exclude import run_exclude
from dex_engine.lint import run_lint
from dex_engine.pipeline import ledger
from dex_engine.pipeline import run as run_mod
from dex_engine.pipeline.classify import ProviderInputError, classify_connection
from dex_engine.pipeline.digest import item_digest
from dex_engine.pipeline.enrichment import (
    TRANSCRIPT_HEADING,
    _yaml_value,
    description_section,
    podcast_body,
    post_body,
    read_enrichment,
    render_enrichment,
    youtube_body,
)
from dex_engine.pipeline.ownership import unit_owners, work_identity
from dex_engine.pipeline.results import RunResult
from dex_engine.pipeline.run import (
    _SHOWN_ID_MAX,
    _SNIFF_PREFIX_BYTES,
    BLOCKED_BACKOFF,
    MAX_BLOCKED_ATTEMPTS,
    MAX_DEPTH,
    MAX_URLS_PER_ITEM,
    MEDIA_MAX_FILES,
    MEDIA_MAX_FILES_POOLED,
    RunContext,
    _backoff_note,
    _blocked_next_try,
    _sniff_bytes,
    _triage,
    _utc_minute,
    is_drainable,
    is_media_file,
    no_providers,
)
from dex_engine.pipeline.types import (
    Asset,
    Cap,
    Config,
    Content,
    Format,
    Instance,
    Job,
    Kind,
    LedgerEntry,
    MediaFetch,
    Missing,
    Need,
    NeedsCapability,
    Outcome,
    Redetected,
    Refused,
    Status,
    Unusable,
    WorkUnit,
)
from dex_engine.pipeline.urls import work_hash
from tests.capabilities.conftest import FakeExtractor, FakeTranscriber, fixture_bytes
from tests.conftest import FakeDriver
from tests.drivers.conftest import FakeGh as FakeGhApi
from tests.drivers.conftest import (
    FakeTransport,
    drip,
    fixture_text,
    gh_contents,
    paced_server,
    response_head,
    truncating_server,
)
from tests.pipeline.test_issues import FakeGh
from tests.test_atomic import failing_fdopen

TODAY = datetime.date(2026, 8, 20)
NOW = datetime.datetime(2026, 8, 20, 9, 30, 15, 250000, tzinfo=datetime.UTC)
LATER = datetime.date(2026, 9, 1)
ITEM = "2026-08-19-example-55ad7b"
URL = "https://example.test/post"

# Real image leads: the media stage names a downloaded file after its bytes.
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00"


def write_item(
    instance: Instance,
    item_id: str = ITEM,
    urls: list[str] | None = None,
    media: list[str] | None = None,
    kinds: list[str] | None = None,
) -> Path:
    item = corpus.CorpusItem(
        id=item_id,
        source="discord",
        channel="general",
        shared_by="Alex",
        date=datetime.date(2026, 8, 19),
        urls=urls if urls is not None else [URL],
        kinds=kinds if kinds is not None else ["web"],
        media=media if media is not None else [],
        body="the owner's note\n",
    )
    path = instance.corpus_dir / "2026" / f"{item_id}.md"
    corpus.write_item(path, item)
    return path


def refuse_download(url, _cache_dir, _stem):
    raise AssertionError(f"unexpected audio download of {url!r}")


def refuse_gh(args):
    # Hermetic default: the filer's soft edge turns this into an
    # "issue filing failed" note — never a network call, never a crash.
    raise OSError(f"no gh in tests (called with {args[:2]})")


def make_ctx(  # noqa: PLR0913 — the builder mirrors RunContext's seams
    instance: Instance,
    driver: FakeDriver,
    *,
    config: Config | None = None,
    drivers=None,
    today=None,
    now=None,
    engine_version: str = "0.2.0",
    transport=None,
    provider_available=no_providers,
    capabilities=None,
    download_audio=refuse_download,
    hears_speech=cannot_tell,
    sleep=None,
    gh=None,
) -> RunContext:
    return RunContext(
        instance=instance,
        config=config if config is not None else Config(),
        drivers=drivers if drivers is not None else [driver],
        today=today if today is not None else (lambda: TODAY),
        now=now if now is not None else (lambda: NOW),
        engine_version=engine_version,
        transport=transport if transport is not None else FakeTransport({}),
        provider_available=provider_available,
        capabilities=capabilities,
        download_audio=download_audio,
        hears_speech=hears_speech,
        sleep=sleep if sleep is not None else (lambda _seconds: None),
        gh=gh if gh is not None else refuse_gh,
    )


def entry_for(ctx: RunContext, url: str = URL) -> LedgerEntry:
    return ledger.load(ctx.instance.ledger_path)[work_hash(url)]


def heal_recorded_before_custody(
    instance: Instance, done: LedgerEntry, name: str, content: str
) -> Path:
    """A heal an engine before custody recorded under the name the session typed.

    That engine's mark dropped the landing the heal replaced, and its line
    names the file as the session wrote it.
    """
    (instance.root / str(done.path)).unlink()
    healed = instance.enrichment_dir / ITEM / name
    healed.write_text(content, encoding="utf-8")
    ledger.append(instance.ledger_path, dataclasses.replace(done, path=f"enrichment/{ITEM}/{name}"))
    return healed


def on_day(instance: Instance, driver: FakeDriver, day: datetime.date) -> RunContext:
    """A context whose clocks both read ``day``."""
    at = datetime.datetime.combine(day, datetime.time(8), tzinfo=datetime.UTC)
    return make_ctx(instance, driver, today=lambda: day, now=lambda: at)


def retry_clock(failed: int) -> Callable[[], datetime.datetime]:
    """A clock a blocked unit's next try is due by, ``failed`` failures in.

    The first failure lands at NOW, and every retry runs once the whole wait
    before it has run out, grace and all — so the last try is days past NOW,
    and still behind the wall clock the ledger resolves its lines against.
    """
    due = NOW + sum(BLOCKED_BACKOFF[:failed], datetime.timedelta())
    return lambda: due


# A unit blocked at NOW falls due once its first wait, an hour less its
# half-hour grace, has run out.
FIRST_DUE = NOW + datetime.timedelta(minutes=30)


def digest_item(ctx: RunContext, item_id: str = ITEM) -> None:
    """Digest the item through the verb, its pass dated the context's day."""
    payload = ctx.instance.cache_dir / "digest.json"
    payload.write_text(
        json.dumps(
            {"id": item_id, "signal": "medium", "topics": ["uncategorized-shares"], "facts": ["f"]}
        ),
        encoding="utf-8",
    )
    item_digest(payload, ctx=ctx)


class TestSeedAndDone:
    def test_captured_urls_are_ledger_entries_from_birth(self, instance):
        write_item(instance)
        driver = FakeDriver()
        run_mod.run(make_ctx(instance, driver))
        lines = [
            json.loads(line)
            for line in instance.ledger_path.read_text().split("\n")
            if line.strip()
        ]
        assert [line["status"] for line in lines] == ["queued", "done"]  # birth, then outcome

    def test_done_writes_deterministic_output_and_entry(self, instance):
        write_item(instance)
        driver = FakeDriver()
        ctx = make_ctx(instance, driver)
        run_mod.run(ctx)
        entry = entry_for(ctx)
        assert entry.status is Status.DONE
        assert entry.path == f"enrichment/{ITEM}/web-{entry.hash[:6]}.md"
        assert entry.title == "t"
        assert entry.engine == "0.2.0"
        assert entry.date == TODAY
        assert (instance.root / entry.path).exists()

    def test_item_frontmatter_refreshed_via_corpus(self, instance):
        path = write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        item = corpus.read_item(path)
        assert item.status == "enriched"
        assert item.enrichment == [f"web-{work_hash(URL)[:6]}.md"]
        assert item.body == "the owner's note\n"  # byte-exact through the refresh

    def test_report_renders_via_the_surface(self, instance):
        write_item(instance)
        report = run_mod.run(make_ctx(instance, FakeDriver()))
        assert report.startswith("## Enrich run — 1 unit processed")
        assert ITEM in report
        assert "1 new" in report

    def test_limit_processes_that_many_and_leaves_the_remainder_queued(self, instance):
        urls = [f"https://example.test/p{n}" for n in range(3)]
        write_item(instance, urls=urls)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx, limit=2)
        statuses = sorted(e.status.value for e in ledger.load(instance.ledger_path).values())
        assert statuses == ["done", "done", "queued"]  # the cohort drains across runs
        run_mod.run(ctx)
        statuses = {e.status for e in ledger.load(instance.ledger_path).values()}
        assert statuses == {Status.DONE}

    def test_a_runs_ledger_writes_share_one_append_handle(self, instance, monkeypatch):
        # Six lines (three births, three outcomes), one open for append:
        # the per-line reopen is the regression this pins against. Every
        # line is flushed as written, so the single open changes no
        # reader's view — the report's read-back below still sees all six.
        urls = [f"https://example.test/p{n}" for n in range(3)]
        write_item(instance, urls=urls)
        opens: list[str] = []
        real_open = Path.open

        def counting_open(self, mode="r", *args, **kwargs):
            if self == instance.ledger_path and "a" in mode:
                opens.append(mode)
            return real_open(self, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", counting_open)
        run_mod.run(make_ctx(instance, FakeDriver()))
        lines = [line for line in instance.ledger_path.read_text().split("\n") if line.strip()]
        assert len(lines) == 6
        assert len(opens) == 1

    def test_a_mid_run_ledger_rewrite_never_orphans_later_outcomes(self, instance):
        # compact/exclude/sync in another terminal during a long run: the
        # rewrite is a temp file plus one replace, a NEW inode at the same
        # path. The run's held handle must follow the path — a handle that
        # keeps the replaced inode writes every later outcome into an
        # orphan, the report claims work the ledger never took, and the
        # read-back misdiagnoses the loss as a backwards clock.
        urls = [f"https://example.test/p{n}" for n in range(3)]
        write_item(instance, urls=urls)
        fetched: list[str] = []

        def fetch(unit):
            fetched.append(unit.url)
            if len(fetched) == 2:
                ledger.compact(instance.ledger_path)  # another terminal's compact
            return Content(meta={}, body="b" * 400)

        report = run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=fetch)))
        loaded = ledger.load(instance.ledger_path)
        assert all(loaded[work_hash(url)].status is Status.DONE for url in urls)
        assert "did not take effect" not in report

    def test_a_failed_output_write_is_never_counted_as_new_material(self, instance):
        # A file squatting where the enrichment directory belongs: the
        # mkdir raises, the unit ledgers `error` — and the report must not
        # say "1 new enrichment file" and list the item under Needs
        # writing up for a write that never landed.
        write_item(instance)
        (instance.enrichment_dir / ITEM).write_text("a file where the directory belongs")
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.run(ctx)
        entry = entry_for(ctx)
        assert entry.status is Status.ERROR
        assert "new enrichment file" not in report
        assert "Needs writing up" not in report

    def test_two_items_sharing_a_url_dedupe_by_hash(self, instance):
        write_item(instance, "2026-08-19-first-aaaaaa")
        write_item(instance, "2026-08-19-second-bbbbbb")
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        entries = ledger.load(instance.ledger_path)
        assert len(entries) == 1
        assert entries[work_hash(URL)].item == "2026-08-19-first-aaaaaa"

    def test_one_malformed_capture_url_parks_that_url_never_aborts(self, instance):
        bad_url = "https://[bad-ipv6"
        write_item(instance, urls=[bad_url, URL])
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.run(ctx)  # completes — no abort
        entries = ledger.load(instance.ledger_path)
        bad = entries[work_hash(bad_url)]
        assert bad.status is Status.MANUAL
        assert "unfetchable capture URL" in (bad.reason or "")
        assert entries[work_hash(URL)].status is Status.DONE  # the rest proceeded
        assert "unfetchable capture URL" in report  # parked rows are printed

    def test_a_driver_canonical_that_raises_parks_that_url_never_aborts(self, instance):
        # Seeding caught only ValueError, so a driver's canonical raising
        # anything else took the whole run down — while the ownership map
        # broad-caught the same call and resolved the unit on the raw URL's
        # hash. One URL, two identities and two outcomes; now both paths
        # read a refusal the same way and the park keys the raw URL, which
        # is exactly what `work_identity` falls back to.
        bad_url = "https://example.test/explodes"

        class Exploding(FakeDriver):
            def canonical(self, url: str) -> str:
                if url == bad_url:
                    raise TypeError("expected str, got tuple")
                return super().canonical(url)

        write_item(instance, urls=[bad_url, URL])
        ctx = make_ctx(instance, Exploding())
        report = run_mod.run(ctx)  # completes — no abort
        entries = ledger.load(instance.ledger_path)
        parked = entries[work_hash(bad_url)]
        assert parked.status is Status.MANUAL
        assert "unfetchable capture URL" in (parked.reason or "")
        assert "TypeError" in (parked.reason or "")
        assert entries[work_hash(URL)].status is Status.DONE  # the rest proceeded
        assert "unfetchable capture URL" in report
        assert work_identity(bad_url, [Exploding()]) == parked.hash

    def test_one_malformed_corpus_item_is_skipped_and_reported_never_fatal(self, instance):
        write_item(instance)
        bad = instance.corpus_dir / "2026" / "2026-08-19-broken-ffffff.md"
        bad.write_text("---\nid: broken\n")  # unterminated frontmatter
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.run(ctx)  # completes — no abort
        assert entry_for(ctx).status is Status.DONE  # the readable item enriched
        flat = " ".join(report.split())  # notes wrap at width
        assert "corpus item corpus/2026/2026-08-19-broken-ffffff.md is unreadable" in flat
        assert "unterminated frontmatter" in flat
        assert "repair the file by hand" in flat
        # Every seeding verb shares the containment through seed_from_corpus:
        transcribe_report = run_mod.run_transcribe(make_ctx(instance, FakeDriver()))
        assert "is unreadable" in " ".join(transcribe_report.split())

    def test_non_utf8_corpus_file_is_skipped_and_reported_never_fatal(self, instance):
        write_item(instance)
        bad = instance.corpus_dir / "2026" / "2026-08-19-binary-eeeeee.md"
        bad.write_bytes(b"---\nid: x\n---\n\xff\xfe not text")
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.run(ctx)  # completes — no abort
        assert entry_for(ctx).status is Status.DONE  # the readable item enriched
        flat = " ".join(report.split())
        assert "corpus item corpus/2026/2026-08-19-binary-eeeeee.md is unreadable" in flat

    def test_directory_matching_the_corpus_glob_is_skipped_never_fatal(self, instance):
        write_item(instance)
        (instance.corpus_dir / "2026" / "notes.md").mkdir()
        report = run_mod.run(make_ctx(instance, FakeDriver()))  # completes — no abort
        flat = " ".join(report.split())
        assert "corpus item corpus/2026/notes.md is unreadable" in flat

    def test_escaping_media_path_parks_manual_at_seed_never_read(self, instance):
        # `media:` frontmatter is owner-editable data: an absolute path or a
        # ../ climb must park as a bad seed, not have its bytes read into
        # the pipeline.
        outside = instance.root.parent / "secret.pdf"
        outside.write_bytes(b"%PDF-1.4 not for the corpus")
        write_item(instance, media=[str(outside), "../secret.pdf"])
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.run(ctx)
        entries = ledger.load(instance.ledger_path)
        for work_key in (f"file:{outside}", "file:../secret.pdf"):
            entry = entries[work_hash(work_key)]
            assert entry.status is Status.MANUAL
            assert entry.kind is Kind.FILE
            assert "outside the instance root" in (entry.reason or "")
        assert "outside the instance root" in report  # parked rows are printed

    def test_media_path_with_nul_byte_parks_manual_and_the_run_completes(self, instance):
        # A NUL byte cannot resolve to any path; the poisoned entry must
        # park as a bad seed while the rest of the corpus still runs.
        write_item(instance, media=["media/bad\x00name.pdf"])
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)  # completes — no abort
        entries = ledger.load(instance.ledger_path)
        poisoned = entries[work_hash("file:media/bad\x00name.pdf")]
        assert poisoned.status is Status.MANUAL
        assert poisoned.kind is Kind.FILE
        assert entries[work_hash(URL)].status is Status.DONE  # the rest proceeded

    def test_missing_media_file_parks_manual_at_seed(self, instance):
        # A stated path no file answers to (an import wrote the attachment
        # under a sanitized name and recorded the other one). Nothing
        # fetches it and nothing describes it, so the parked line is the
        # only place the gap is ever said out loud.
        write_item(instance, media=["media/aaaaaa/shot.png"])
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.run(ctx)
        entry = ledger.load(instance.ledger_path)[work_hash("file:media/aaaaaa/shot.png")]
        assert entry.status is Status.MANUAL
        assert entry.kind is Kind.FILE
        assert "not on disk" in (entry.reason or "")
        assert "Needs you" in report
        assert "stated media file is not on disk" in report
        assert "Describe these" not in report  # never countable describe work

    def test_a_missing_document_path_parks_rather_than_queueing_a_file_unit(self, instance):
        # A document extension is the one shape that reached the file
        # driver anyway, seeded off the name alone — a queued unit for a
        # file nobody can extract. It parks like every other absent path.
        write_item(instance, media=["media/aaaaaa/report.pdf"])
        run_mod.run(make_ctx(instance, FakeDriver()))
        entry = ledger.load(instance.ledger_path)[work_hash("file:media/aaaaaa/report.pdf")]
        assert entry.status is Status.MANUAL
        assert entry.format is None

    def test_the_parked_phantom_is_recorded_once(self, instance):
        # The line is the state: a second run finds the unit already held
        # and re-records nothing, or every run re-parks what it just parked.
        write_item(instance, media=["media/aaaaaa/shot.png"])
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        first = ledger.load(instance.ledger_path)[work_hash("file:media/aaaaaa/shot.png")]
        report = run_mod.run(ctx)
        assert ledger.load(instance.ledger_path)[work_hash("file:media/aaaaaa/shot.png")] == first
        assert "not on disk" not in report  # a held unit is not this run's news

    def test_unreadable_media_file_is_noted_and_seeding_continues(self, instance, monkeypatch):
        # Seeding's one file read: an unreadable media file (permissions, a
        # vanished LFS object) is judgment work, never fatal to the run.
        media = instance.root / "media" / "aaaaaa" / "paper.pdf"
        media.parent.mkdir(parents=True)
        media.write_bytes(b"%PDF-1.4 fine on disk")
        write_item(instance, media=["media/aaaaaa/paper.pdf"])

        def unreadable(_path):
            raise PermissionError("Operation not permitted")

        monkeypatch.setattr(run_mod, "_sniff_bytes", unreadable)
        ctx = make_ctx(instance, FakeDriver())
        result = run_mod.run_result(ctx)  # completes — no abort
        flat = " ".join(result.report.split())
        assert result.broken == (
            {"path": "media/aaaaaa/paper.pdf", "why": "Operation not permitted"},
        )
        assert result.broken_notes == result.notes
        assert "media file media/aaaaaa/paper.pdf could not be read" in flat
        assert "Operation not permitted" in flat
        entries = ledger.load(instance.ledger_path)
        assert work_hash("file:media/aaaaaa/paper.pdf") not in entries  # nothing guessed
        assert entries[work_hash(URL)].status is Status.DONE  # the rest proceeded

    def test_enrichment_frontmatter_quotes_unsafe_values(self, instance):
        write_item(instance)
        fetch = lambda _unit: Content(meta={"title": "Ledgers: a Field Report"}, body="b" * 400)  # noqa: E731
        ctx = make_ctx(instance, FakeDriver(fetch_fn=fetch))
        run_mod.run(ctx)
        content = (instance.root / entry_for(ctx).path).read_text()
        assert 'title: "Ledgers: a Field Report"' in content
        # The url line is a value like any other — a work key can carry a
        # colon-space (`file:media/plan: v2.pdf`) and unparse the block.
        assert content.startswith(f'---\nurl: "{URL}"\nfetched: 2026-08-20\n')


class TestFrontmatterRefresh:
    """The derived-frontmatter contract: status/enrichment converge with disk."""

    def test_media_only_item_converges_on_the_next_run(self, instance):
        # A kinds:[image] capture seeds no drainable unit; the session
        # hand-writes the media description — the run still reconciles it.
        item_id = "2026-08-19-photo-abc123"
        path = write_item(
            instance, item_id, urls=[], kinds=["image"], media=[f"media/{item_id}/photo.jpg"]
        )
        photo = instance.root / "media" / item_id / "photo.jpg"
        photo.parent.mkdir(parents=True)
        photo.write_bytes(PNG_BYTES)
        enrichment = instance.enrichment_dir / item_id / "media-0.md"
        enrichment.parent.mkdir(parents=True)
        enrichment.write_text("what the photo depicts, all legible text\n", encoding="utf-8")
        run_mod.run(make_ctx(instance, FakeDriver()))
        item = corpus.read_item(path)
        assert item.status == "enriched"
        assert item.enrichment == ["media-0.md"]
        assert item.body == "the owner's note\n"  # byte-exact through the refresh

    def test_mark_refreshes_the_owning_item_in_the_same_call(self, instance):
        path = write_item(instance)
        fetch = lambda _unit: Unusable(evidence="paywalled")  # noqa: E731
        ctx = make_ctx(instance, FakeDriver(fetch_fn=fetch))
        run_mod.run(ctx)
        assert corpus.read_item(path).status == "raw"
        healed = instance.enrichment_dir / ITEM / "web-healed.md"
        healed.parent.mkdir(parents=True)
        healed.write_text("hand-fetched content\n", encoding="utf-8")
        run_mod.mark(ctx, URL, Status.DONE, path=f"enrichment/{ITEM}/web-healed.md")
        item = corpus.read_item(path)
        assert item.status == "enriched"
        assert item.enrichment == [f"web-{work_hash(URL)[:6]}.md"]

    def test_record_pass_refreshes_the_items_frontmatter(self, instance):
        item_id = "2026-08-19-scan-def456"
        path = write_item(instance, item_id, urls=[], kinds=["image"])
        item_dir = instance.enrichment_dir / item_id
        item_dir.mkdir(parents=True)
        (item_dir / "media-0.md").write_text("described by hand\n", encoding="utf-8")
        run_mod.record_pass(make_ctx(instance, FakeDriver()), item_id, "digest")
        item = corpus.read_item(path)
        assert item.status == "enriched"
        assert item.enrichment == ["media-0.md"]

    def test_correct_frontmatter_is_not_rewritten(self, instance):
        untouched = write_item(instance, "2026-08-19-note-aaa111", urls=[], kinds=["text"])
        write_item(instance)
        before = untouched.stat().st_mtime_ns
        run_mod.run(make_ctx(instance, FakeDriver()))
        assert untouched.stat().st_mtime_ns == before

    def test_unlistable_enrichment_filename_never_kills_the_run(self, instance):
        # A session may hand-write an enrichment file whose NAME the corpus
        # schema cannot hold; the full-corpus sweep must note it — not die
        # corpus-wide on every verb until someone renames the file.
        write_item(instance)
        other = write_item(instance, "2026-08-19-other-bbb222", urls=["https://example.test/o"])
        bad_dir = instance.enrichment_dir / ITEM
        bad_dir.mkdir(parents=True)
        (bad_dir / "Notes, part 2.md").write_text("hand-written\n", encoding="utf-8")
        result = run_mod.run_result(make_ctx(instance, FakeDriver()))  # completes — no abort
        flat = " ".join(result.report.split())
        [broken] = result.broken
        assert broken["path"] == f"enrichment/{ITEM}"
        assert "Notes, part 2.md" in broken["why"]
        assert f"item {ITEM}: an enrichment file cannot be listed" in flat
        assert "Notes, part 2.md" in flat
        assert "rename it" in flat
        assert corpus.read_item(other).status == "enriched"  # the sweep went on

    def test_mark_still_heals_when_the_listing_cannot_refresh(self, instance):
        write_item(instance)
        fetch = lambda _unit: Unusable(evidence="paywalled")  # noqa: E731
        ctx = make_ctx(instance, FakeDriver(fetch_fn=fetch))
        run_mod.run(ctx)
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True)
        (item_dir / "web-healed.md").write_text("hand-fetched content\n", encoding="utf-8")
        (item_dir / "[draft].md").write_text("also hand-written\n", encoding="utf-8")
        confirmation = run_mod.mark(ctx, URL, Status.DONE, path=f"enrichment/{ITEM}/web-healed.md")
        own = f"enrichment/{ITEM}/web-{work_hash(URL)[:6]}.md"
        assert confirmation == (  # the heal landed, quietly
            f"marked {URL} ({work_hash(URL)}) done · enrichment/{ITEM}/web-healed.md moved "
            f"to {own}, the unit's own name"
        )
        assert (entry_for(ctx).status, entry_for(ctx).path) == (Status.DONE, own)

    VIDEO_URL = "https://example.test/video"

    def _mixed_item(self, instance, second: Outcome):
        """An item whose blog unit lands and whose video unit gets ``second``."""
        path = write_item(instance, urls=[URL, self.VIDEO_URL])

        def fetch(unit):
            if unit.url == self.VIDEO_URL:
                return second
            return Content(meta={"title": "t"}, body="substantial body " * 30)

        return path, make_ctx(instance, FakeDriver(fetch_fn=fetch))

    def _waiting_video(self) -> NeedsCapability:
        return NeedsCapability(
            need=Need.TRANSCRIBE,
            meta={"title": "v"},
            body="## Description\n\nwhat the video covers",
            reason="no captions available",
        )

    def test_an_outstanding_unit_keeps_the_whole_item_raw(self, instance):
        path, ctx = self._mixed_item(instance, self._waiting_video())
        run_mod.run(ctx)
        item = corpus.read_item(path)
        assert item.status == "raw"  # the transcript is still owed
        assert len(item.enrichment) == 2  # both units wrote what they had

    def test_the_item_flips_to_enriched_when_the_last_unit_lands(self, instance):
        path, ctx = self._mixed_item(instance, self._waiting_video())
        run_mod.run(ctx)
        assert corpus.read_item(path).status == "raw"
        video_out = f"enrichment/{ITEM}/web-{work_hash(self.VIDEO_URL)[:6]}.md"
        run_mod.mark(ctx, self.VIDEO_URL, Status.DONE, path=video_out)
        assert corpus.read_item(path).status == "enriched"

    def test_a_dead_unit_never_holds_the_item_hostage(self, instance):
        dead = Missing(evidence="404")
        path, ctx = self._mixed_item(instance, dead)
        run_mod.run(ctx)
        assert corpus.read_item(path).status == "enriched"  # confirmed gone owes nothing

    def test_skipped_and_manual_units_differ(self, instance):
        skipped = Unusable(evidence="deliberately not fetched", rescuable=False)
        path, ctx = self._mixed_item(instance, skipped)
        run_mod.run(ctx)
        assert corpus.read_item(path).status == "enriched"
        run_mod.mark(ctx, self.VIDEO_URL, Status.MANUAL, reason="reopened by hand")
        assert corpus.read_item(path).status == "raw"

    def test_mark_and_pass_work_on_an_item_with_outstanding_units(self, instance):
        path, ctx = self._mixed_item(instance, self._waiting_video())
        run_mod.run(ctx)
        assert run_mod.record_pass(ctx, ITEM, "harvest").endswith(ITEM)
        confirmation = run_mod.mark(ctx, URL, Status.SKIPPED, reason="superseded by hand")
        assert confirmation.endswith("skipped")
        assert corpus.read_item(path).status == "raw"  # the video is still waiting

    def _landed_video(self) -> Content:
        return Content(meta={"title": "v"}, body="the video body " * 30)

    def test_a_capped_run_leaves_the_item_raw_with_work_still_queued(self, instance):
        # --limit drains part of the cohort (as does a cap-deferred rerun):
        # the undrained unit is QUEUED, not parked, and queued work is
        # still owed — the item must not read as complete just because
        # nothing failed.
        path, ctx = self._mixed_item(instance, self._landed_video())
        run_mod.run(ctx, limit=1)
        assert corpus.read_item(path).status == "raw"
        run_mod.run(ctx)  # the rest of the cohort
        assert corpus.read_item(path).status == "enriched"

    def test_an_unreadable_ledger_leaves_the_derived_status_alone(self, instance):
        # The item has to be ENRICHED before the ledger goes bad, or the
        # assertion holds on a fixture that was already raw and says
        # nothing about what "leaves it alone" means.
        path, ctx = self._mixed_item(instance, self._landed_video())
        run_mod.run(ctx)
        assert corpus.read_item(path).status == "enriched"
        instance.ledger_path.write_text("{not json at all\n", encoding="utf-8")
        assert run_mod.record_pass(ctx, ITEM, "digest").endswith(ITEM)  # the write stands
        assert corpus.read_item(path).status == "enriched"

    def test_mark_for_an_excluded_items_unit_still_heals(self, instance):
        path = write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        path.unlink()  # the item was excluded; its ledger unit remains
        confirmation = run_mod.mark(ctx, URL, Status.SKIPPED, reason="item excluded")
        assert confirmation.endswith("skipped")
        assert entry_for(ctx).status is Status.SKIPPED


class TestIncompleteItemsOnTheReport:
    """The run says WHY an item is still raw — never left to inference."""

    VIDEO_URL = "https://example.test/video"

    def _ctx(self, instance, second: Outcome):
        write_item(instance, urls=[URL, self.VIDEO_URL])

        def fetch(unit):
            if unit.url == self.VIDEO_URL:
                return second
            return Content(meta={"title": "t"}, body="substantial body " * 30)

        return make_ctx(instance, FakeDriver(fetch_fn=fetch))

    def _run_capturing(self, ctx, monkeypatch) -> tuple[str, dict]:
        """Run, returning the report AND the payload the surface was handed.

        The negative cases assert on the payload: "no row for this item" is
        the run's behaviour, and a whole-report substring only tests it for
        as long as the heading happens to spell the same word.
        """
        captured: dict[str, dict] = {}
        rendered = run_mod.surfaces.render

        def spy(surface, payload):
            captured[surface] = dict(payload)
            return rendered(surface, payload)

        monkeypatch.setattr(run_mod.surfaces, "render", spy)
        return run_mod.run(ctx), captured["enrich-report"]

    def _fetch_capturing(self, ctx, urls, monkeypatch) -> tuple[str, dict]:
        """The same spy over ``enrich fetch`` — the other run that reports."""
        captured: dict[str, dict] = {}
        rendered = run_mod.surfaces.render

        def spy(surface, payload):
            captured[surface] = dict(payload)
            return rendered(surface, payload)

        monkeypatch.setattr(run_mod.surfaces, "render", spy)
        return run_mod.fetch_urls(ctx, ITEM, urls), captured["enrich-report"]

    def test_the_report_names_the_shape_of_what_is_missing(self, instance):
        waiting = NeedsCapability(
            need=Need.TRANSCRIBE, meta={"title": "v"}, reason="no captions available"
        )
        report = run_mod.run(self._ctx(instance, waiting))
        flat = " ".join(report.split())
        assert "### Not finished — 1 item stays raw until every unit lands" in flat
        assert f"**{ITEM}** ↳ 1 of 2 units landed — 1 waiting on transcription" in flat

    def test_a_complete_item_gets_no_line(self, instance, monkeypatch):
        dead = Missing(evidence="404")
        report, payload = self._run_capturing(self._ctx(instance, dead), monkeypatch)
        assert "incomplete" not in payload  # the key is omitted, not merely empty
        assert "still raw until every unit lands" not in report

    def test_the_payload_carries_the_counts(self, instance, monkeypatch):
        waiting = NeedsCapability(need=Need.TRANSCRIBE, reason="no captions available")
        _report, payload = self._run_capturing(self._ctx(instance, waiting), monkeypatch)
        assert payload["incomplete"] == [
            {
                "item": ITEM,
                "landed": 1,
                "total": 2,
                "outstanding": [{"status": "waiting", "needs": "transcribe", "count": 1}],
            }
        ]

    def test_an_untouched_item_is_not_listed(self, instance, monkeypatch):
        # The standing view is `enrich status`; the run reports on what it
        # touched, so a long-parked item does not repeat every run.
        waiting = NeedsCapability(need=Need.TRANSCRIBE, reason="no captions available")
        ctx = self._ctx(instance, waiting)
        run_mod.run(ctx)
        report, payload = self._run_capturing(ctx, monkeypatch)  # nothing drainable now
        assert "incomplete" not in payload
        assert "still raw until every unit lands" not in report

    def test_cap_fire_markers_are_not_counted_as_units(self, instance, monkeypatch):
        # A fetch batch that overran the URL cap recorded refused work.
        # Counted as landed, the shape read "15 of 16 units landed" for an
        # item that only ever admitted twelve.
        captured = [f"https://hub.test/page-{n}" for n in range(MAX_URLS_PER_ITEM)]
        write_item(instance, urls=captured)

        def fetch(unit):
            if unit.url == captured[0]:
                return NeedsCapability(need=Need.TRANSCRIBE, reason="no captions available")
            return Content(meta={}, body="b" * 400)

        ctx = make_ctx(instance, FakeDriver(fetch_fn=fetch))
        run_mod.run(ctx)
        refused = [f"https://hub.test/extra-{n}" for n in range(4)]
        report, payload = self._fetch_capturing(ctx, refused, monkeypatch)
        capped = [e for e in ledger.load(instance.ledger_path).values() if e.cap is not None]
        assert len(capped) == len(refused)
        assert payload["incomplete"] == [
            {
                "item": ITEM,
                "landed": MAX_URLS_PER_ITEM - 1,
                "total": MAX_URLS_PER_ITEM,  # the admitted cohort, refusals excluded
                "outstanding": [{"status": "waiting", "needs": "transcribe", "count": 1}],
            }
        ]
        flat = " ".join(report.split())
        assert f"**{ITEM}** ↳ 11 of 12 units landed — 1 waiting on transcription" in flat

    def test_the_other_sections_still_render(self, instance):
        waiting = NeedsCapability(need=Need.TRANSCRIBE, reason="no captions available")
        report = run_mod.run(self._ctx(instance, waiting))
        assert "### Needs writing up — 1 item has new material" in report
        assert "### Waiting on the engine — 1 entry it retries by itself" in report


class TestReEntryCaps:
    """The caps bound promotion, and promotion is `enrich fetch` alone."""

    def test_the_depth_cap_refuses_the_fifth_hop_of_a_real_chain(self, instance):
        # Walked the way a session walks one: fetch the page, promote the
        # link it names, fetch THAT under --parent. Depths 1..4 admit; the
        # fifth is out of the queue's reach and says so.
        write_item(instance, urls=["https://chain.test/0"])
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        parent = work_hash("https://chain.test/0")
        for depth in range(1, MAX_DEPTH + 1):
            url = f"https://chain.test/{depth}"
            run_mod.fetch_urls(ctx, ITEM, [url], parent=parent)
            landed = ledger.load(instance.ledger_path)[work_hash(url)]
            assert landed.status is Status.DONE
            assert landed.depth == depth
            parent = landed.hash
        beyond = f"https://chain.test/{MAX_DEPTH + 1}"
        report = run_mod.fetch_urls(ctx, ITEM, [beyond], parent=parent)
        refused = ledger.load(instance.ledger_path)[work_hash(beyond)]
        assert refused.status is Status.SKIPPED
        assert refused.cap is Cap.DEPTH
        assert refused.depth == MAX_DEPTH + 1
        assert refused.forced is False
        # The owner asked, so the refusal is answered — honestly, with no
        # route it does not have.
        flat = " ".join(report.split())
        assert f"not fetched — {beyond}: depth cap ({MAX_DEPTH}) reached" in flat
        assert "no --force route" in flat

    def test_force_does_not_reach_past_the_depth_bound(self, instance):
        # --force is the URL budget's override. Depth is a hard bound
        # and offering --force against it would promise what it cannot do.
        write_item(instance, urls=["https://chain.test/0"])
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        parent = work_hash("https://chain.test/0")
        for depth in range(1, MAX_DEPTH + 1):
            url = f"https://chain.test/{depth}"
            run_mod.fetch_urls(ctx, ITEM, [url], parent=parent)
            parent = ledger.load(instance.ledger_path)[work_hash(url)].hash
        beyond = f"https://chain.test/{MAX_DEPTH + 1}"
        run_mod.fetch_urls(ctx, ITEM, [beyond], parent=parent, force=True)
        refused = ledger.load(instance.ledger_path)[work_hash(beyond)]
        assert refused.status is Status.SKIPPED  # still refused
        assert refused.cap is Cap.DEPTH
        assert refused.forced is False  # nothing was waived

    def test_the_url_cap_is_per_item(self, instance):
        # The budget bounds how much of the web ONE item drags in: an item
        # standing at its cap says nothing about the item beside it.
        other = "2026-08-19-second-bbbbbb"
        write_item(instance, urls=[f"https://hub.test/page-{n}" for n in range(MAX_URLS_PER_ITEM)])
        write_item(instance, other, urls=["https://elsewhere.test/root"])
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        run_mod.fetch_urls(ctx, ITEM, ["https://hub.test/extra"])
        run_mod.fetch_urls(ctx, other, ["https://elsewhere.test/docs"])
        entries = ledger.load(instance.ledger_path)
        refused = entries[work_hash("https://hub.test/extra")]
        assert refused.status is Status.SKIPPED
        assert refused.cap is Cap.URL_REQUESTED
        assert entries[work_hash("https://elsewhere.test/docs")].status is Status.DONE

    def test_a_capture_is_not_a_re_entry_the_caps_read(self, instance):
        # The caps bound re-entry. Every captured URL is depth 0, the
        # queue's own front door, and what the owner shared is not a
        # promotion for a bound to turn away.
        captured = [f"https://hub.test/page-{n}" for n in range(MAX_URLS_PER_ITEM + 3)]
        write_item(instance, urls=captured)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        entries = ledger.load(instance.ledger_path)
        assert len(entries) == len(captured)
        assert all(e.status is Status.DONE for e in entries.values())
        assert not [e for e in entries.values() if e.cap is not None]


class TestParking:
    def test_waiting_parks_with_reason_until_a_provider_appears(self, instance, flippable_provider):
        # The FlippableProvider auto-drain: a waiting cohort ignores
        # runs until available() flips, then drains through its driver.
        write_item(instance)
        calls = {"n": 0}

        def fetch(_unit):
            calls["n"] += 1
            if calls["n"] == 1:
                return NeedsCapability(need=Need.EXTRACT, reason="no extractor for this format")
            return Content(meta={}, body="b" * 400)

        driver = FakeDriver(fetch_fn=fetch)
        ctx = make_ctx(instance, driver, provider_available=flippable_provider)
        report = run_mod.run(ctx)
        entry = entry_for(ctx)
        assert entry.status is Status.WAITING
        assert entry.needs is Need.EXTRACT
        assert entry.reason == "no extractor for this format"
        assert "no extractor for this format" in report  # parked rows are printed

        run_mod.run(ctx)  # provider still unavailable — waiting ignores runs
        assert calls["n"] == 1

        flippable_provider.ok = True
        run_mod.run(ctx)
        assert entry_for(ctx).status is Status.DONE

    def test_blocked_retries_then_escalates_to_manual_at_the_last_attempt(self, instance):
        write_item(instance)
        fetch = lambda _unit: Refused(evidence="HTTP 403")  # noqa: E731
        ctx = make_ctx(instance, FakeDriver(fetch_fn=fetch))
        for expected_attempts in range(1, MAX_BLOCKED_ATTEMPTS):
            run_mod.run(dataclasses.replace(ctx, now=retry_clock(expected_attempts - 1)))
            entry = entry_for(ctx)
            assert entry.status is Status.BLOCKED
            assert entry.attempts == expected_attempts
        last = dataclasses.replace(ctx, now=retry_clock(MAX_BLOCKED_ATTEMPTS - 1))
        run_mod.run(last)  # the last failure
        entry = entry_for(ctx)
        assert entry.status is Status.MANUAL
        assert entry.reason == f"still blocked after {MAX_BLOCKED_ATTEMPTS} attempts — HTTP 403"
        run_mod.run(last)  # manual is parked for judgment, never mechanical
        assert entry_for(ctx).status is Status.MANUAL

    def test_provider_input_error_maps_to_manual(self, instance):
        write_item(instance)

        def fetch(_unit):
            raise ProviderInputError("corrupt input from https://secret.test/x")

        ctx = make_ctx(instance, FakeDriver(fetch_fn=fetch))
        run_mod.run(ctx)
        entry = entry_for(ctx)
        assert entry.status is Status.MANUAL
        assert "secret.test" not in (entry.reason or "")

    def test_error_path_scrubs_and_retries_only_on_newer_engine(self, instance):
        write_item(instance)

        def fetch(_unit):
            raise RuntimeError("exploded at /Users/owner/base fetching https://secret.test/a")

        driver = FakeDriver(fetch_fn=fetch)
        ctx = make_ctx(instance, driver)
        report = run_mod.run(ctx)
        entry = entry_for(ctx)
        assert entry.status is Status.ERROR
        assert "RuntimeError" in (entry.error or "")
        assert "/Users/owner" not in (entry.error or "")
        assert "secret.test" not in (entry.error or "")
        assert "secret.test" not in report

        run_mod.run(ctx)  # same engine — retrying a deterministic bug is waste
        assert len(driver.fetched) == 1
        newer = make_ctx(instance, driver, engine_version="0.2.1")
        run_mod.run(newer)
        assert len(driver.fetched) == 2

    def test_engine_bug_after_the_fetch_ledgers_error_never_aborts(self, instance):
        # The per-unit try covers ALL per-unit processing: here the
        # OUTPUT WRITE fails (the item's enrichment path is a file), and the
        # run must ledger `error` and carry on.
        write_item(instance)
        (instance.enrichment_dir / ITEM).write_text("a file where a directory belongs")
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.run(ctx)  # completes — no crash
        entry = entry_for(ctx)
        assert entry.status is Status.ERROR
        assert entry.error  # scrubbed message recorded
        assert "## Enrich run" in report

    def test_partial_registries_park_manual_never_crash(self, instance):
        # Every work-unit kind has a driver in the shipped registry; a
        # registry that lacks one (tests, exotic wiring) parks honestly.
        podcast = LedgerEntry(
            hash=work_hash("https://pod.example.test/ep1"),
            url="https://pod.example.test/ep1",
            item=ITEM,
            kind=Kind.PODCAST,
            status=Status.QUEUED,
            engine="0.2.0",
            date=TODAY,
        )
        ledger.append(instance.ledger_path, podcast)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        entry = ledger.load(instance.ledger_path)[podcast.hash]
        assert entry.status is Status.MANUAL
        assert entry.reason == "no driver for kind 'podcast' in this registry"

    def test_file_detection_reroutes_and_never_reaches_the_web_driver(self, instance):
        pdf_url = "https://example.test/whitepaper"
        write_item(instance, urls=[pdf_url])
        transport = FakeTransport(
            {pdf_url: HttpResponse(status=200, content_type="application/pdf", body=b"")}
        )
        driver = FakeDriver()
        ctx = make_ctx(instance, driver, transport=transport)
        run_mod.run(ctx)
        entry = ledger.load(instance.ledger_path)[work_hash(pdf_url)]
        assert entry.kind is Kind.FILE
        assert str(entry.format) == "pdf"
        assert entry.status is Status.MANUAL  # this registry has no file driver
        assert driver.fetched == []  # never handed to the web driver


class TestOutcomeMapping:
    """The one total match: what a driver FOUND maps onto status here only.

    One test per arm, each pinning the status, the carried reason, and the
    side effect that makes the arm's meaning distinct — so re-routing any
    arm onto any other arm's action kills at least one of these.
    """

    def apply(self, instance: Instance, outcome: Outcome, **ctx_kwargs) -> RunContext:
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver(fetch_fn=lambda _unit: outcome), **ctx_kwargs)
        run_mod.run(ctx)
        return ctx

    def test_content_lands_done_with_output_and_title(self, instance):
        ctx = self.apply(instance, Content(meta={"title": "T"}, body="b" * 400))
        entry = entry_for(ctx)
        assert entry.status is Status.DONE
        assert entry.path == f"enrichment/{ITEM}/web-{entry.hash[:6]}.md"
        assert entry.title == "T"
        assert (instance.root / str(entry.path)).is_file()
        assert entry.reason is None

    def test_missing_is_the_only_road_to_dead(self, instance):
        ctx = self.apply(instance, Missing(evidence="HTTP 404"))
        entry = entry_for(ctx)
        assert entry.status is Status.DEAD
        assert entry.reason == "HTTP 404"

    def test_a_transient_refusal_takes_the_blocked_lifecycle(self, instance):
        ctx = self.apply(instance, Refused(evidence="HTTP 429"))
        entry = entry_for(ctx)
        assert entry.status is Status.BLOCKED
        assert entry.attempts == 1
        assert entry.reason == "HTTP 429"

    def test_a_permanent_refusal_parks_manual_with_no_attempts(self, instance):
        evidence = "payment/login required (HTTP 402)"
        ctx = self.apply(instance, Refused(evidence=evidence, permanent=True))
        entry = entry_for(ctx)
        assert entry.status is Status.MANUAL
        assert entry.attempts is None  # retrying can never change the answer
        assert entry.reason == evidence

    def test_rescuable_unusable_parks_manual(self, instance):
        ctx = self.apply(instance, Unusable(evidence="thin-extraction"))
        entry = entry_for(ctx)
        assert entry.status is Status.MANUAL
        assert entry.reason == "thin-extraction"

    def test_unrescuable_unusable_closes_skipped(self, instance):
        evidence = "github root url — nothing to fetch"
        ctx = self.apply(instance, Unusable(evidence=evidence, rescuable=False))
        entry = entry_for(ctx)
        assert entry.status is Status.SKIPPED
        assert entry.reason == evidence
        # A skip owes nothing: the item completes instead of parking raw,
        # which is the whole distance between skipped and manual here.
        item = corpus.read_item(ctx.instance.corpus_dir / "2026" / f"{ITEM}.md")
        assert item.status == "enriched"

    def test_needs_capability_parks_waiting_and_writes_the_partial_content(self, instance):
        outcome = NeedsCapability(
            need=Need.TRANSCRIBE,
            meta={"title": "ep"},
            body="## Notes\n\nresolved show notes",
            reason="episode resolved — audio awaits transcription",
        )
        ctx = self.apply(instance, outcome)
        entry = entry_for(ctx)
        assert entry.status is Status.WAITING
        assert entry.needs is Need.TRANSCRIBE
        assert entry.reason == "episode resolved — audio awaits transcription"
        park = instance.enrichment_dir / ITEM / f"web-{entry.hash[:6]}.md"
        assert park.is_file()  # written now, completed by the drain
        assert entry.path is None  # not an output — the unit still owes its work

    def test_a_bodyless_needs_capability_writes_no_park_file(self, instance):
        ctx = self.apply(instance, NeedsCapability(need=Need.EXTRACT, reason="no extractor"))
        entry = entry_for(ctx)
        assert entry.status is Status.WAITING
        assert entry.needs is Need.EXTRACT
        assert not (instance.enrichment_dir / ITEM).exists()

    def test_redetected_relabels_the_unit_and_drains_the_corrected_kind(self, instance):
        write_item(instance)
        web = FakeDriver(
            kind=Kind.WEB, fetch_fn=lambda _u: Redetected(kind=Kind.FILE, format=Format.PDF)
        )
        file_driver = FakeDriver(
            kind=Kind.FILE, fetch_fn=lambda _u: Content(meta={}, body="b" * 400)
        )
        ctx = make_ctx(instance, web, drivers=[web, file_driver])
        run_mod.run(ctx)
        entry = entry_for(ctx)
        assert entry.kind is Kind.FILE
        assert entry.format is Format.PDF
        assert entry.status is Status.DONE
        assert entry.via == "sniff"
        assert len(web.fetched) == 1  # the correction re-routed, never re-fetched as web


class TestHttpOnlySources:
    """The TLS-failure http fallback: only for sources actually shared as http."""

    HTTP_URL = "http://legacy.example.test/post"
    CANONICAL = "https://legacy.example.test/post"

    @staticmethod
    def tls_refusal() -> Outcome:
        # Through the real classifier, so the typed tls marker is the one
        # the production path carries — never a hand-built lookalike.
        return classify_connection(ssl.SSLError(1, "TLSV1_ALERT_PROTOCOL_VERSION")).to_outcome()

    def scheme_split_driver(self) -> FakeDriver:
        """TLS-refuses every https fetch; serves content over http."""

        def fetch(unit: WorkUnit) -> Outcome:
            if unit.url.startswith("https://"):
                return self.tls_refusal()
            return Content(meta={"title": "t"}, body="substantial body " * 30)

        return FakeDriver(fetch_fn=fetch)

    def test_http_shared_source_refetches_over_http_and_lands(self, instance):
        write_item(instance, urls=[self.HTTP_URL])
        driver = self.scheme_split_driver()
        ctx = make_ctx(instance, driver)
        result = run_mod.run_result(ctx)
        report = result.report
        assert result.did == result.notes
        assert [unit.url for unit in driver.fetched] == [self.CANONICAL, self.HTTP_URL]
        entry = entry_for(ctx, self.CANONICAL)
        assert entry.status is Status.DONE
        # Identity and ledger semantics unchanged: the line still carries
        # the canonical https URL; only the wire request downgraded.
        assert entry.url == self.CANONICAL
        assert entry.path is not None
        assert (instance.root / entry.path).exists()
        # The retry is visible on the report — it otherwise shows an https
        # URL the owner never shared.
        assert "refetched over http" in report

    def test_https_shared_source_never_downgrades_on_tls_failure(self, instance):
        write_item(instance, urls=[self.CANONICAL])
        driver = self.scheme_split_driver()
        ctx = make_ctx(instance, driver)
        report = run_mod.run(ctx)
        assert [unit.url for unit in driver.fetched] == [self.CANONICAL]  # no http attempt
        entry = entry_for(ctx, self.CANONICAL)
        assert entry.status is Status.BLOCKED
        assert entry.reason is not None
        assert entry.reason.startswith("TLS failure")
        assert "refetched over http" not in report

    def test_a_non_tls_refusal_never_downgrades_even_when_http_shared(self, instance):
        write_item(instance, urls=[self.HTTP_URL])
        driver = FakeDriver(fetch_fn=lambda _u: Refused(evidence="HTTP 403"))
        ctx = make_ctx(instance, driver)
        run_mod.run(ctx)
        assert [unit.url for unit in driver.fetched] == [self.CANONICAL]
        assert entry_for(ctx, self.CANONICAL).status is Status.BLOCKED

    def test_a_promoted_http_url_falls_back_and_lands(self, instance):
        # A promotion never lives in frontmatter, so the frontmatter
        # license can never cover it: the http-share fact is recorded on
        # the ledger line at the admission door, and it is what lets the
        # TLS fallback fire — unrecorded, the unit parked blocked→manual
        # forever.
        write_item(instance)  # the capture itself is ordinary https

        def fetch(unit: WorkUnit) -> Outcome:
            if unit.url == self.CANONICAL:
                return self.tls_refusal()
            return Content(meta={"title": "t"}, body="substantial body " * 30)

        driver = FakeDriver(fetch_fn=fetch)
        ctx = make_ctx(instance, driver)
        run_mod.run(ctx)
        report = run_mod.fetch_urls(ctx, ITEM, [self.HTTP_URL])
        entry = entry_for(ctx, self.CANONICAL)
        assert entry.status is Status.DONE
        assert entry.http_shared is True
        assert self.HTTP_URL in [unit.url for unit in driver.fetched]
        assert "refetched over http" in report

    def test_a_promoted_https_url_never_downgrades_on_tls_failure(self, instance):
        write_item(instance)

        def fetch(unit: WorkUnit) -> Outcome:
            if unit.url == self.CANONICAL:
                return self.tls_refusal()
            return Content(meta={"title": "t"}, body="substantial body " * 30)

        driver = FakeDriver(fetch_fn=fetch)
        ctx = make_ctx(instance, driver)
        run_mod.run(ctx)
        run_mod.fetch_urls(ctx, ITEM, [self.CANONICAL])
        entry = entry_for(ctx, self.CANONICAL)
        assert entry.status is Status.BLOCKED
        assert entry.http_shared is False
        assert self.HTTP_URL not in [unit.url for unit in driver.fetched]

    def test_the_promotion_flag_licenses_the_redrain(self, instance):
        # The flag survives on every superseding line, so a blocked retry
        # in a LATER run — where nothing rebuilds the promotion — is still
        # licensed to downgrade.
        write_item(instance)
        healed = {"up": False}

        def fetch(unit: WorkUnit) -> Outcome:
            if unit.url == self.CANONICAL:
                return self.tls_refusal()
            if unit.url == self.HTTP_URL and not healed["up"]:
                return self.tls_refusal()
            return Content(meta={"title": "t"}, body="substantial body " * 30)

        driver = FakeDriver(fetch_fn=fetch)
        ctx = make_ctx(instance, driver)
        run_mod.run(ctx)
        run_mod.fetch_urls(ctx, ITEM, [self.HTTP_URL])  # both schemes down: parks blocked
        blocked = entry_for(ctx, self.CANONICAL)
        assert blocked.status is Status.BLOCKED
        assert blocked.http_shared is True
        healed["up"] = True
        run_mod.run(make_ctx(instance, driver, now=retry_clock(1)))  # a fresh run's redrain
        entry = entry_for(ctx, self.CANONICAL)
        assert entry.status is Status.DONE
        assert entry.http_shared is True

    def test_the_fallback_fetch_takes_the_normal_outcome_road(self, instance):
        # An http retry that ALSO fails classifies exactly as a normal
        # fetch would — same outcomes, same statuses.
        write_item(instance, urls=[self.HTTP_URL])

        def fetch(unit: WorkUnit) -> Outcome:
            if unit.url.startswith("https://"):
                return self.tls_refusal()
            return Missing(evidence="HTTP 404")

        ctx = make_ctx(instance, FakeDriver(fetch_fn=fetch))
        run_mod.run(ctx)
        entry = entry_for(ctx, self.CANONICAL)
        assert entry.status is Status.DEAD
        assert entry.reason == "HTTP 404"


class TestRerun:
    @staticmethod
    def seed_rerun(ctx: RunContext) -> None:
        entry = entry_for(ctx)
        requeued = dataclasses.replace(
            entry, status=Status.QUEUED, path=None, title=None, rerun=True, via="migration-2"
        )
        ledger.append(ctx.instance.ledger_path, requeued)

    def test_unchanged_rerun_does_not_rewrite_and_is_not_new_material(self, instance):
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        out = instance.root / entry_for(ctx).path
        before = (out.read_text(), out.stat().st_mtime_ns)

        self.seed_rerun(ctx)
        report = run_mod.run(ctx)
        assert (out.read_text(), out.stat().st_mtime_ns) == before  # byte-compare held
        assert "Needs writing up" not in report  # nothing new to write up
        assert "Already stored" in report  # but the unit is still accounted for
        assert entry_for(ctx).status is Status.DONE

    def test_an_explicit_fetch_of_stored_urls_never_reads_as_nothing_happened(self, instance):
        # The field defect: `enrich fetch` on two URLs the item's harvest had
        # already fetched printed "2 units processed / done 2" directly above
        # "Nothing to report from this run: no new material" — the run
        # contradicting itself over content sitting on disk. The session that
        # hit it only noticed by listing the enrichment directory by hand.
        write_item(instance)
        extra = ["https://example.test/one", "https://example.test/two"]
        driver = FakeDriver(
            fetch_fn=lambda unit: Content(meta={}, body=f"stable prose for {unit.url} " * 20)
        )
        run_mod.run(make_ctx(instance, driver))
        run_mod.fetch_urls(make_ctx(instance, driver), ITEM, extra)  # first promotion

        report = run_mod.fetch_urls(make_ctx(instance, driver), ITEM, extra, force=True)
        assert "Nothing to report from this run" not in report
        assert "Already stored — 2 units re-fetched to what was on disk" in report
        assert ITEM in report
        assert "Needs writing up" not in report  # accounted for, not queued for writing

    def test_a_rerun_that_really_changed_is_still_a_rewrite(self, instance):
        # The other side of the counter: `unchanged` must not swallow a
        # rewrite that genuinely replaced the stored body.
        write_item(instance)
        run_mod.run(make_ctx(instance, FakeDriver()))
        richer = FakeDriver(fetch_fn=lambda _unit: Content(meta={}, body="a different body " * 40))
        ctx = make_ctx(instance, richer)
        self.seed_rerun(ctx)
        report = run_mod.run(ctx)
        assert "1 rewritten" in report
        assert "Already stored" not in report

    def test_a_rerun_over_a_deleted_file_lands_a_new_one(self, instance):
        # Deleting the stored file first is how a session asks for a fresh
        # re-fetch; nothing stands to be rewritten.
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        (instance.root / str(entry_for(ctx).path)).unlink()
        self.seed_rerun(ctx)
        report = run_mod.run(ctx)
        assert f"**{ITEM}**\n  ↳ 1 new enrichment file\n" in report

    def test_a_rewrite_of_a_shared_unit_is_owed_by_every_item_sharing_it(self, instance):
        # One URL in two captures is one unit, its file under the first; the
        # rewrite is new material to both, so both are on the work list.
        other = "2026-08-19-another-share-9f8e7d"
        write_item(instance)
        write_item(instance, other)
        run_mod.run(make_ctx(instance, FakeDriver()))
        richer = FakeDriver(fetch_fn=lambda _unit: Content(meta={}, body="a different body " * 40))
        ctx = make_ctx(instance, richer)
        self.seed_rerun(ctx)
        report = " ".join(run_mod.run(ctx).split())
        assert "Needs writing up — 2 items have new material" in report
        assert f"**{ITEM}** ↳ 1 rewritten" in report
        assert f"**{other}** ↳ 1 rewritten" in report

    def test_a_co_owner_still_owing_a_unit_is_named_as_not_finished_too(self, instance):
        # The session writes up what Needs writing up names, and Not finished
        # holds a raw item back: a co-owner must reach both, like a holder.
        # The file stands under the first claimant, which sorts first; the
        # co-owner's other unit parked for judgment in an earlier run, which
        # no later run drains, so nothing but the credit touches it.
        holder = "2026-08-19-another-share-9f8e7d"
        parked = "https://example.test/a-js-shell"
        write_item(instance, holder)
        write_item(instance, urls=[URL, parked])

        def fetch(unit):
            if unit.url == parked:
                return Unusable(evidence="a JS shell with no readable body")
            return Content(meta={}, body="stable prose " * 20)

        run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=fetch)))
        richer = FakeDriver(fetch_fn=lambda _unit: Content(meta={}, body="a different body " * 40))
        ctx = make_ctx(instance, richer)
        self.seed_rerun(ctx)
        report = " ".join(run_mod.run(ctx).split())
        assert entry_for(ctx).item == holder
        assert f"**{ITEM}** ↳ 1 rewritten" in report
        assert "### Not finished — 1 item stays raw until every unit lands" in report
        assert f"**{ITEM}** ↳ 1 of 2 units landed" in report

    def test_a_shared_picture_is_new_material_to_every_item_sharing_it(self, instance):
        # A page URL whose body is a picture lands through the media stage.
        other = "2026-08-19-another-share-9f8e7d"
        write_item(instance)
        write_item(instance, other)
        driver = FakeDriver(fetch_fn=lambda _unit: Redetected(kind=Kind.WEB, job=Job.MEDIA))
        picture = HttpResponse(status=200, content_type="image/png", body=b"png")
        ctx = make_ctx(instance, driver, transport=FakeTransport({URL: picture}))
        report = " ".join(run_mod.run(ctx).split())
        assert f"**{ITEM}** ↳ 1 media file" in report
        assert f"**{other}** ↳ 1 media file" in report

    def test_an_unchanged_shared_unit_is_accounted_for_once(self, instance):
        # One unit re-fetched to what was stored is one unit on the books.
        other = "2026-08-19-another-share-9f8e7d"
        write_item(instance)
        write_item(instance, other)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        self.seed_rerun(ctx)
        report = " ".join(run_mod.run(ctx).split())
        assert "Needs writing up" not in report
        assert "Already stored — 1 unit re-fetched to what was on disk" in report

    def test_a_rerun_that_halves_the_stored_body_keeps_the_stored_file(self, instance):
        # The field defect: a rerun's live fetch was refused, wayback served
        # the member-only preview, and the run traded a complete article for
        # the stub — reported as new material.
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        done = entry_for(ctx)
        out = instance.root / done.path
        before = (out.read_text(), out.stat().st_mtime_ns)

        stub = FakeDriver(fetch_fn=lambda _unit: Content(meta={"title": "s"}, body="preview " * 20))
        ctx = make_ctx(instance, stub)
        self.seed_rerun(ctx)
        report = run_mod.run(ctx)
        assert (out.read_text(), out.stat().st_mtime_ns) == before  # stored body stands
        entry = entry_for(ctx)
        assert entry.status is Status.DONE
        assert entry.path == done.path
        assert entry.title == done.title  # the stub's title never lands either
        assert "kept the stored body" in report
        assert "delete " in report  # the way through, if the shrink is the truth
        assert "rewritten" not in report
        assert "Already stored" in report  # accounted for, not new material

    def test_a_kept_stub_stages_none_of_its_own_media(self, instance):
        # The pictures a stub carries are the preview's, not the article's.
        write_item(instance)
        run_mod.run(make_ctx(instance, FakeDriver()))
        still = "https://cdn.example.test/preview.jpg"
        stub = Content(meta={}, body="preview " * 20, media=[still])
        ctx = make_ctx(instance, FakeDriver(fetch_fn=lambda _unit: stub))
        self.seed_rerun(ctx)
        report = run_mod.run(ctx)
        assert "kept the stored body" in report
        assert work_hash(still) not in ledger.load(instance.ledger_path)

    def test_a_modest_shrink_is_still_a_rewrite(self, instance):
        # The guard is for a body that lost half of itself, not for an edit:
        # a trimmed page must keep landing or every correction parks.
        write_item(instance)
        run_mod.run(make_ctx(instance, FakeDriver()))
        original = len("substantial body " * 30)
        trimmed = FakeDriver(
            fetch_fn=lambda _unit: Content(meta={}, body="x" * (original * 3 // 5))
        )
        ctx = make_ctx(instance, trimmed)
        self.seed_rerun(ctx)
        report = run_mod.run(ctx)
        assert "1 rewritten" in report
        assert "kept the stored body" not in report

    @pytest.mark.parametrize(("size", "kept"), [(200, False), (199, True)])
    def test_the_stub_line_is_drawn_at_half_the_stored_body(self, instance, size, kept):
        # Exactly half is still the page; one character less is a stub.
        write_item(instance)
        stored = FakeDriver(fetch_fn=lambda _unit: Content(meta={}, body="x" * 400))
        run_mod.run(make_ctx(instance, stored))
        refetched = FakeDriver(fetch_fn=lambda _unit: Content(meta={}, body="y" * size))
        ctx = make_ctx(instance, refetched)
        self.seed_rerun(ctx)
        report = run_mod.run(ctx)
        assert ("kept the stored body" in report) is kept

    def test_a_squatting_neighbour_does_not_trigger_the_keep(self, instance):
        # The stored file must prove it is this unit's own by the URL it
        # records — a file at this name holding another URL's content is
        # not content the guard protects, and the write proceeds over it.
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        entry_hash = work_hash(ctx.drivers[0].canonical(URL))
        out = instance.enrichment_dir / ITEM / f"web-{entry_hash[:6]}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            render_enrichment("https://elsewhere.test/other", TODAY, {}, "another page " * 200),
            encoding="utf-8",
        )
        small = FakeDriver(fetch_fn=lambda _unit: Content(meta={}, body="short but mine " * 5))
        report = run_mod.run(make_ctx(instance, small))
        fields, body = read_enrichment(out)
        assert fields["url"] == URL  # the squatter was overwritten, not kept
        assert "short but mine" in body
        assert "kept the stored body" not in report

    def test_unchanged_rerun_on_a_later_day_still_compares_equal(self, instance):
        # The fetched: stamp changes every run by definition — the mask must
        # hold across a date change or every rerun would report as changed.
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        out = instance.root / entry_for(ctx).path
        before = (out.read_bytes(), out.stat().st_mtime_ns)

        self.seed_rerun(ctx)
        later = make_ctx(instance, FakeDriver(), today=lambda: datetime.date(2026, 9, 1))
        report = run_mod.run(later)
        assert (out.read_bytes(), out.stat().st_mtime_ns) == before  # bytes untouched
        assert "Needs writing up" not in report
        assert "Already stored" in report

    def test_a_failed_rewrite_leaves_the_enrichment_whole(self, instance, monkeypatch):
        # A plain write truncates before it writes: an interrupted run left an
        # enrichment file whose frontmatter fence never closes, taking its
        # thread markers and its re-fetch pointer with it.
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        out = instance.root / str(entry_for(ctx).path)
        intact = out.read_text()

        self.seed_rerun(ctx)
        rewritten = FakeDriver(
            fetch_fn=lambda _unit: Content(meta={"title": "t"}, body="a different body " * 30)
        )
        failing_fdopen(monkeypatch)
        run_mod.run(make_ctx(instance, rewritten))
        assert out.read_text() == intact
        assert [p.name for p in out.parent.iterdir()] == [out.name]  # no temp orphan

    @given(
        pages=st.dictionaries(
            keys=st.integers(min_value=0, max_value=30),
            values=st.text(alphabet="abcdefgh .\n", min_size=1, max_size=120),
            min_size=1,
            max_size=4,
        )
    )
    @settings(max_examples=20, deadline=None)
    def test_identical_rerun_is_byte_idempotent(self, tmp_path_factory, pages):
        # The property behind the fixed examples above: over generated
        # ledgers and fetch results, an identical rerun leaves every output
        # byte-identical (no rewrite at all) and mints no new units — only
        # audit-trail lines for hashes that already exist.
        root = tmp_path_factory.mktemp("rerun-property")
        instance = Instance(root=root)
        for directory in (
            instance.corpus_dir,
            instance.state_dir,
            instance.enrichment_dir,
            instance.cache_dir,
        ):
            directory.mkdir()
        urls = {f"https://example.test/p{n}": body for n, body in pages.items()}
        write_item(instance, urls=list(urls))

        def fetch(unit):
            return Content(meta={"title": "t"}, body=urls[unit.url])

        ctx = make_ctx(instance, FakeDriver(fetch_fn=fetch))
        run_mod.run(ctx)
        item_dir = instance.enrichment_dir / ITEM
        snapshot = {
            path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in item_dir.iterdir()
        }
        before = ledger.load(instance.ledger_path)
        for entry in before.values():
            ledger.append(
                instance.ledger_path,
                dataclasses.replace(
                    entry,
                    status=Status.QUEUED,
                    path=None,
                    title=None,
                    rerun=True,
                    via="migration-2",
                ),
            )

        run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=fetch)))
        after = ledger.load(instance.ledger_path)
        assert {
            path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in item_dir.iterdir()
        } == snapshot
        assert set(after) == set(before)  # no new units minted, audit lines only
        assert all(entry.status is Status.DONE for entry in after.values())

    def test_changed_rerun_overwrites_in_place_never_duplicates(self, instance):
        write_item(instance)
        body = {"text": "first body " * 40}
        fetch = lambda _unit: Content(meta={}, body=body["text"])  # noqa: E731
        ctx = make_ctx(instance, FakeDriver(fetch_fn=fetch))
        run_mod.run(ctx)

        body["text"] = "rewritten body " * 40
        self.seed_rerun(ctx)
        report = run_mod.run(ctx)
        item_dir = instance.enrichment_dir / ITEM
        files = sorted(p.name for p in item_dir.glob("*.md"))
        assert files == [f"web-{work_hash(URL)[:6]}.md"]  # overwrite, never a second file
        assert "rewritten body" in (item_dir / files[0]).read_text()
        assert "1 rewritten" in report

    def land(self, instance: Instance) -> LedgerEntry:
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        return entry_for(ctx)

    def failing(self, instance: Instance, outcome: Outcome) -> RunContext:
        return make_ctx(instance, FakeDriver(fetch_fn=lambda _unit: outcome))

    @pytest.mark.parametrize(
        ("outcome", "would_be"),
        [
            (Missing(evidence="HTTP 404"), Status.DEAD),
            (Refused(evidence="payment/login required (HTTP 402)", permanent=True), Status.MANUAL),
            (Unusable(evidence="thin-extraction"), Status.MANUAL),
            (Unusable(evidence="github root url", rescuable=False), Status.SKIPPED),
        ],
        ids=["missing", "permanent-refusal", "rescuable-unusable", "unusable"],
    )
    def test_a_rerun_whose_re_fetch_lands_nothing_keeps_its_landing(
        self, instance, outcome, would_be
    ):
        # Healing migrations re-seed landings months old, and a source that
        # rotted since traded the stored copy for a dead row: the line no
        # longer named the file, and the item reported its source lost.
        done = self.land(instance)
        out = instance.root / str(done.path)
        before = (out.read_bytes(), out.stat().st_mtime_ns)

        ctx = self.failing(instance, outcome)
        self.seed_rerun(ctx)
        report = run_mod.run(ctx)
        entry = entry_for(ctx)
        assert entry.status is Status.DONE
        assert (entry.path, entry.title, entry.reason) == (done.path, done.title, None)
        assert (out.read_bytes(), out.stat().st_mtime_ns) == before
        assert (
            f"kept the stored copy of {URL}: the re-fetch came back {would_be.value} "
            f"({outcome.evidence}) — delete {done.path} first to let the failure land "
            "if the source is really gone"
        ) in report
        assert "Already stored — 1 unit" in report  # accounted for, never new material
        assert "Needs writing up" not in report
        item = corpus.read_item(instance.corpus_dir / "2026" / f"{ITEM}.md")
        assert item.status == "enriched"

    def test_a_rerun_takes_its_retries_then_keeps_its_landing(self, instance):
        # A rate-limited heal gets the blocked lifecycle's attempts; only
        # giving up at the last one falls back on the stored copy.
        done = self.land(instance)
        ctx = self.failing(instance, Refused(evidence="HTTP 429"))
        self.seed_rerun(ctx)
        for expected_attempts in range(1, MAX_BLOCKED_ATTEMPTS):
            run_mod.run(dataclasses.replace(ctx, now=retry_clock(expected_attempts - 1)))
            entry = entry_for(ctx)
            assert entry.status is Status.BLOCKED
            assert entry.attempts == expected_attempts
        report = run_mod.run(dataclasses.replace(ctx, now=retry_clock(MAX_BLOCKED_ATTEMPTS - 1)))
        entry = entry_for(ctx)
        assert entry.status is Status.DONE
        assert (entry.path, entry.title, entry.attempts) == (done.path, done.title, None)
        assert (
            "the re-fetch came back manual "
            f"(still blocked after {MAX_BLOCKED_ATTEMPTS} attempts — HTTP 429)"
        ) in report

    def test_the_owners_re_fetch_of_a_dead_source_keeps_the_landing(self, instance):
        # `enrich fetch` on the item's own landed URL requeues it as a rerun.
        done = self.land(instance)
        ctx = self.failing(instance, Missing(evidence="HTTP 410"))
        report = run_mod.fetch_urls(ctx, ITEM, [URL])
        entry = entry_for(ctx)
        assert (entry.status, entry.rerun, entry.path) == (Status.DONE, True, done.path)
        assert f"kept the stored copy of {URL}" in report

    @pytest.mark.parametrize(
        "parked",
        [
            {"status": Status.BLOCKED, "attempts": 2, "reason": "HTTP 429"},
            {"status": Status.WAITING, "needs": Need.TRANSCRIBE, "reason": "no captions"},
            {"status": Status.ERROR, "error": "RuntimeError: boom"},
        ],
        ids=["blocked", "waiting", "error"],
    )
    def test_the_owners_retry_of_a_parked_unit_starts_it_afresh(self, instance, parked):
        # The requeue sheds the park's bookkeeping, or the queued line would
        # carry fields only a park may hold.
        write_item(instance)
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=ITEM,
                kind=Kind.WEB,
                engine="0.2.0",
                date=TODAY,
                **parked,
            ),
        )
        ctx = make_ctx(instance, FakeDriver())
        run_mod.fetch_urls(ctx, ITEM, [URL])
        entry = entry_for(ctx)
        assert (entry.status, entry.rerun) == (Status.DONE, False)

    def test_the_owners_re_fetch_of_a_rerun_still_owed_stays_a_rerun(self, instance):
        # A migration's reseed carries no path on its live line; its landing
        # still stands, and the re-fetch keeps it.
        done = self.land(instance)
        self.seed_rerun(make_ctx(instance, FakeDriver()))
        ctx = self.failing(instance, Missing(evidence="HTTP 410"))
        run_mod.fetch_urls(ctx, ITEM, [URL])
        entry = entry_for(ctx)
        assert (entry.status, entry.rerun, entry.path) == (Status.DONE, True, done.path)

    def test_deleting_the_stored_file_first_lets_the_failure_land(self, instance):
        # The way through the note names, for a source that really is gone.
        done = self.land(instance)
        (instance.root / str(done.path)).unlink()
        ctx = self.failing(instance, Missing(evidence="HTTP 404"))
        self.seed_rerun(ctx)
        report = run_mod.run(ctx)
        entry = entry_for(ctx)
        assert (entry.status, entry.reason) == (Status.DEAD, "HTTP 404")
        assert "kept the stored copy" not in report

    def test_a_squatting_neighbour_is_no_landing_to_keep(self, instance):
        # With no landing recorded, a file at the engine's name must prove it
        # is this unit's own by the URL it records.
        write_item(instance)
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=ITEM,
                kind=Kind.WEB,
                status=Status.QUEUED,
                engine="0.2.0",
                date=TODAY,
                rerun=True,
            ),
        )
        squatter = instance.enrichment_dir / ITEM / f"web-{work_hash(URL)[:6]}.md"
        squatter.parent.mkdir(parents=True)
        squatter.write_text(
            render_enrichment("https://elsewhere.test/other", TODAY, {}, "another page " * 50),
            encoding="utf-8",
        )
        ctx = self.failing(instance, Missing(evidence="HTTP 404"))
        run_mod.run(ctx)
        assert entry_for(ctx).status is Status.DEAD

    def test_a_fresh_captures_failure_is_its_failure(self, instance):
        # Only a rerun keeps: a unit never landed has no landing, whatever
        # file sits at its name recording its URL.
        write_item(instance)
        out = instance.enrichment_dir / ITEM / f"web-{work_hash(URL)[:6]}.md"
        out.parent.mkdir(parents=True)
        out.write_text(render_enrichment(URL, TODAY, {}, "a body " * 50), encoding="utf-8")
        ctx = self.failing(instance, Missing(evidence="HTTP 404"))
        report = run_mod.run(ctx)
        entry = entry_for(ctx)
        assert (entry.status, entry.reason) == (Status.DEAD, "HTTP 404")
        assert "kept the stored copy" not in report

    def heal_by_hand(self, instance: Instance, body: str) -> str:
        """Close the landed unit on a hand-written file, as a session's heal does."""
        healed = instance.enrichment_dir / ITEM / "read-by-hand.md"
        healed.write_text(body, encoding="utf-8")
        ctx = make_ctx(instance, FakeDriver())
        run_mod.mark(ctx, URL, Status.DONE, path=f"enrichment/{ITEM}/{healed.name}")
        return str(entry_for(ctx).path)

    def test_a_landing_under_a_heals_own_name_is_kept_at_the_units(self, instance):
        # An engine before custody recorded a heal under whatever name the
        # session chose, which no name the engine would pick can find — the
        # recorded path does, and the ledger's word needs no URL inside the
        # file to back it. The keep moves it to the unit's own name, where
        # every reader looks. The title is the heal line's too: a
        # hand-written file may state none.
        done = self.land(instance)
        own = instance.root / str(done.path)
        healed = heal_recorded_before_custody(
            instance, done, "read-by-hand.md", "the page, read by hand\n"
        )
        ctx = self.failing(instance, Missing(evidence="HTTP 404"))
        self.seed_rerun(ctx)
        report = run_mod.run(ctx)
        entry = entry_for(ctx)
        assert (entry.status, entry.path, entry.title) == (Status.DONE, done.path, done.title)
        assert own.read_text(encoding="utf-8") == "the page, read by hand\n"
        assert not healed.exists()
        assert f"delete {done.path} first" in report

    def test_a_stub_never_replaces_a_heals_landing(self, instance):
        done = self.land(instance)
        healed = self.heal_by_hand(instance, "the whole article, read by hand " * 40)
        assert healed == done.path  # the heal took the unit's own name
        ctx = make_ctx(
            instance, FakeDriver(fetch_fn=lambda _unit: Content(meta={}, body="preview " * 5))
        )
        self.seed_rerun(ctx)
        report = run_mod.run(ctx)
        assert entry_for(ctx).path == healed
        assert "kept the stored body" in report
        assert [p.name for p in (instance.enrichment_dir / ITEM).glob("*.md")] == [
            PurePosixPath(healed).name
        ]
        assert "read by hand" in (instance.root / healed).read_text(encoding="utf-8")

    def test_a_renamed_items_landing_is_found_under_the_live_id(self, instance):
        # The landing recorded its path under the id the item had then; the
        # rename moved the file with its directory.
        write_item(instance, NEW_ITEM)
        healed = instance.enrichment_dir / NEW_ITEM / "read-by-hand.md"
        healed.parent.mkdir(parents=True)
        healed.write_text("the page, read by hand\n", encoding="utf-8")
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=OLD_ITEM,
                kind=Kind.WEB,
                status=Status.DONE,
                engine="0.2.0",
                date=datetime.date(2026, 8, 1),
                path=f"enrichment/{OLD_ITEM}/{healed.name}",
            ),
        )
        ctx = self.failing(instance, Missing(evidence="HTTP 404"))
        self.seed_rerun(ctx)
        run_mod.run(ctx)
        entry = entry_for(ctx)
        assert (entry.status, entry.item) == (Status.DONE, NEW_ITEM)
        own = f"enrichment/{NEW_ITEM}/web-{work_hash(URL)[:6]}.md"
        assert entry.path == own  # kept at the unit's own name under the live id
        assert (instance.root / own).read_text(encoding="utf-8") == "the page, read by hand\n"
        assert not healed.exists()

    def test_a_renamed_holder_keeps_its_shared_unit_over_a_co_owner(self, instance):
        # The co-owner sorts first, so falling back on the first claimant
        # moved the unit to it and wrote a second copy there.
        write_item(instance, OLD_ITEM)
        run_mod.run(make_ctx(instance, FakeDriver()))
        co_owner = "2026-08-19-aa-co-owner-9f8e7d"
        write_item(instance, co_owner)
        (instance.corpus_dir / "2026" / f"{OLD_ITEM}.md").unlink()
        write_item(instance, NEW_ITEM)
        (instance.enrichment_dir / OLD_ITEM).rename(instance.enrichment_dir / NEW_ITEM)
        changed = Content(meta={}, body="changed " * 40)
        ctx = make_ctx(instance, FakeDriver(fetch_fn=lambda _unit: changed))
        self.seed_rerun(ctx)
        run_mod.run(ctx)
        entry = entry_for(ctx)
        name = f"web-{work_hash(URL)[:6]}.md"
        assert (entry.item, entry.path) == (NEW_ITEM, f"enrichment/{NEW_ITEM}/{name}")
        assert "changed" in (instance.enrichment_dir / NEW_ITEM / name).read_text()
        assert not (instance.enrichment_dir / co_owner).exists()

    def test_a_removed_holders_shared_unit_passes_to_the_co_owner(self, instance):
        # No live claimant carries the holder's shortid, so the unit is the
        # co-owner's now.
        write_item(instance, OLD_ITEM)
        run_mod.run(make_ctx(instance, FakeDriver()))
        co_owner = "2026-08-19-aa-co-owner-9f8e7d"
        write_item(instance, co_owner)
        (instance.corpus_dir / "2026" / f"{OLD_ITEM}.md").unlink()
        changed = Content(meta={}, body="changed " * 40)
        ctx = make_ctx(instance, FakeDriver(fetch_fn=lambda _unit: changed))
        self.seed_rerun(ctx)
        run_mod.run(ctx)
        entry = entry_for(ctx)
        name = f"web-{work_hash(URL)[:6]}.md"
        assert (entry.item, entry.path) == (co_owner, f"enrichment/{co_owner}/{name}")

    def test_a_recorded_path_naming_nothing_falls_back_on_the_engines_name(self, instance):
        # Proved by the URL inside; with that gone too, the failure lands
        # (the deletion test above).
        done = self.land(instance)
        ledger.append(
            instance.ledger_path, dataclasses.replace(done, path=f"enrichment/{ITEM}/gone.md")
        )
        ctx = self.failing(instance, Missing(evidence="HTTP 404"))
        self.seed_rerun(ctx)
        run_mod.run(ctx)
        entry = entry_for(ctx)
        assert (entry.status, entry.path, entry.title) == (Status.DONE, done.path, done.title)

    def test_a_compact_between_the_seed_and_the_drain_keeps_a_heals_landing(self, instance):
        # The health check compacts after sync — between a migration seeding
        # its reruns and the drain that runs them — and the heal's line was
        # the only record of which file is the unit's.
        done = self.land(instance)
        healed = self.heal_by_hand(instance, "the page, read by hand\n")
        ctx = self.failing(instance, Missing(evidence="HTTP 404"))
        self.seed_rerun(ctx)
        run_mod.compact(ctx)
        run_mod.run(ctx)
        entry = entry_for(ctx)
        assert (entry.status, entry.path, entry.title) == (Status.DONE, healed, done.title)

    def test_a_stub_kept_over_a_heals_own_name_is_kept_at_the_units(self, instance):
        # The stub guard's keep takes the same road as a failure's, and its
        # note names the file where it now stands.
        done = self.land(instance)
        healed = heal_recorded_before_custody(
            instance, done, "read-by-hand.md", "the whole article, read by hand " * 40
        )
        ctx = make_ctx(
            instance, FakeDriver(fetch_fn=lambda _unit: Content(meta={}, body="preview " * 5))
        )
        self.seed_rerun(ctx)
        report = run_mod.run(ctx)
        assert entry_for(ctx).path == done.path
        assert not healed.exists()
        assert f"delete {done.path} first if the smaller page is the truth" in report

    def test_a_copy_of_its_own_at_the_units_name_gives_way_to_the_kept_landing(self, instance):
        # The ledger names the heal; a file of the unit's own at its name —
        # the URL it records says so — is superseded by the copy kept.
        done = self.land(instance)
        healed = heal_recorded_before_custody(
            instance, done, "read-by-hand.md", "the page, read by hand\n"
        )
        own = instance.root / str(done.path)
        own.write_text(render_enrichment(URL, TODAY, {}, "an older view"), encoding="utf-8")
        ctx = self.failing(instance, Missing(evidence="HTTP 404"))
        self.seed_rerun(ctx)
        run_mod.run(ctx)
        assert entry_for(ctx).path == done.path
        assert own.read_text(encoding="utf-8") == "the page, read by hand\n"
        assert not healed.exists()

    @pytest.mark.parametrize(
        "occupant",
        [
            render_enrichment("https://elsewhere.test/other", TODAY, {}, "their page").encode(),
            b"no frontmatter, so no proof whose it is\n",
            b"\xff\xfe unreadable",
        ],
        ids=["another-url", "no-url", "unreadable"],
    )
    def test_a_name_held_by_a_file_not_proven_its_own_keeps_the_copy_where_it_stands(
        self, instance, occupant
    ):
        done = self.land(instance)
        healed = heal_recorded_before_custody(
            instance, done, "read-by-hand.md", "the page, read by hand\n"
        )
        own = instance.root / str(done.path)
        own.write_bytes(occupant)
        ctx = self.failing(instance, Missing(evidence="HTTP 404"))
        self.seed_rerun(ctx)
        run_mod.run(ctx)
        assert entry_for(ctx).path == f"enrichment/{ITEM}/{healed.name}"
        assert healed.read_text(encoding="utf-8") == "the page, read by hand\n"
        assert own.read_bytes() == occupant

    def test_a_description_the_unit_was_closed_on_is_kept_among_the_descriptions(self, instance):
        # A unit closed on the description of its capture: the description
        # family is named by slots the describe row counts by name.
        done = self.land(instance)
        description = heal_recorded_before_custody(
            instance, done, "media-0.md", "Describes `photo.jpg`\n\nwhat it shows\n"
        )
        ctx = self.failing(instance, Missing(evidence="HTTP 404"))
        self.seed_rerun(ctx)
        run_mod.run(ctx)
        assert entry_for(ctx).path == f"enrichment/{ITEM}/media-0.md"
        assert description.exists()
        assert not (instance.root / str(done.path)).exists()


class TestARerunOnItsLandingOwesNothing:
    """An item keeps its status while a rerun drains over a landing that still stands.

    A healing migration seeds its whole cohort at sync and the drain takes
    fifty a run: counted owed, every item in it flipped ``raw``, listed as
    not finished and held out of digest and wiki work over copies nobody
    had touched — and every blocked retry did the same.
    """

    BLOCKED = Refused(evidence="HTTP 429")

    def rerun(self, instance: Instance, *, landing_stands: bool = True) -> RunContext:
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        assert self.status(instance) == "enriched"
        if not landing_stands:
            (instance.root / str(entry_for(ctx).path)).unlink()
        TestRerun.seed_rerun(ctx)
        return ctx

    def status(self, instance: Instance) -> str:
        return corpus.read_item(instance.corpus_dir / "2026" / f"{ITEM}.md").status

    def blocked(self, instance: Instance) -> str:
        return run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=lambda _unit: self.BLOCKED)))

    def test_a_rerun_the_cap_leaves_queued_keeps_its_item_enriched(self, instance, monkeypatch):
        self.rerun(instance)
        monkeypatch.setattr(run_mod, "RERUN_DRAIN_CAP", 0)
        report = run_mod.run(make_ctx(instance, FakeDriver()))
        assert "rerun cohort: 0 of 1 drained; 1 queue for the next run" in report
        assert self.status(instance) == "enriched"

    def test_a_blocked_rerun_keeps_its_item_enriched_and_off_not_finished(self, instance):
        self.rerun(instance)
        report = self.blocked(instance)
        assert entry_for(make_ctx(instance, FakeDriver())).status is Status.BLOCKED
        assert self.status(instance) == "enriched"
        assert "Not finished" not in report
        assert "Waiting on the engine — 1 entry" in report  # the retry is still the engine's

    def test_a_rerun_with_no_landing_standing_keeps_its_item_raw(self, instance):
        self.rerun(instance, landing_stands=False)
        report = self.blocked(instance)
        assert self.status(instance) == "raw"
        assert "Not finished — 1 item" in report

    def test_a_fresh_unit_still_holds_its_item_raw(self, instance):
        write_item(instance)
        report = self.blocked(instance)
        assert self.status(instance) == "raw"
        assert "Not finished — 1 item" in report

    def test_an_undigested_item_standing_on_its_landing_is_digestible(self, instance):
        # The digest backstop and lint's coverage exemption read what is
        # owed off the same rule as the item's status.
        self.rerun(instance)
        self.blocked(instance)
        assert run_mod.digest_orphans(instance) == [ITEM]

    def test_a_verb_refreshing_the_item_reads_what_is_owed_itself(self, instance):
        # mark, pass and describe refresh the item holding none of the
        # drain's maps.
        ctx = self.rerun(instance)
        run_mod.record_pass(ctx, ITEM, "harvest")
        assert self.status(instance) == "enriched"

    def test_a_ledger_torn_after_the_caller_read_it_leaves_the_status_alone(self, instance):
        # A refresh follows a write that already landed: a line it cannot
        # read must not flip the item on a guess, nor raise past the write.
        self.rerun(instance)
        entries = ledger.load(instance.ledger_path)
        with instance.ledger_path.open("a", encoding="utf-8") as f:
            f.write("{torn\n")
        run_mod.refresh_item_frontmatter(instance, ITEM, entries=entries)
        assert self.status(instance) == "enriched"

    def test_a_ledger_torn_after_the_caller_read_it_claims_no_item(self, instance):
        self.rerun(instance, landing_stands=False)
        entries = ledger.load(instance.ledger_path)
        owners = unit_owners(instance.root, entries, [FakeDriver()])
        assert run_mod.items_owing_work(instance, entries, owners) == {ITEM}
        with instance.ledger_path.open("a", encoding="utf-8") as f:
            f.write("{torn\n")
        assert run_mod.items_owing_work(instance, entries, owners) == set()

    def test_an_item_whose_rerun_has_no_landing_is_not_digestible(self, instance):
        # A session's media description keeps the directory in the
        # backstop's view; the owed rerun is what holds the item back.
        self.rerun(instance, landing_stands=False)
        (instance.enrichment_dir / ITEM / "media-0.md").write_text("a description\n")
        self.blocked(instance)
        assert run_mod.digest_orphans(instance) == []


# What the transcribe drain stamps on every transcript it composes.
TRANSCRIBER_STAMP: dict[str, str | int | None] = {
    "title": "t",
    "via": "whisper-local",
    "model": "base",
}

# Every kind the drain transcribes: how its transcript body is composed, and
# how its driver's park writes the notes the transcript follows.
TRANSCRIBED = pytest.mark.parametrize(
    ("kind", "compose", "park_body"),
    [
        (Kind.YOUTUBE, youtube_body, description_section),
        (Kind.PODCAST, podcast_body, str),
        (Kind.INSTAGRAM, post_body, str),
        (Kind.X, post_body, str),
    ],
    ids=["youtube", "podcast", "instagram", "x"],
)


class TestRerunKeepsItsTranscript:
    """A rerun that parks for transcription again never parks over its transcript."""

    def land(self, instance: Instance, kind: Kind, meta: dict, body: str) -> LedgerEntry:
        """Land the unit through the engine's writer, then seed it as a rerun."""
        write_item(instance, kinds=[kind.value])
        driver = FakeDriver(kind, fetch_fn=lambda _unit: Content(meta=meta, body=body))
        ctx = make_ctx(instance, driver)
        run_mod.run(ctx)
        done = entry_for(ctx)
        TestRerun.seed_rerun(ctx)
        return done

    def park(self, body: str | None, *, title: str = "t", media=()) -> NeedsCapability:
        return NeedsCapability(
            need=Need.TRANSCRIBE,
            meta={"title": title},
            body=body,
            media=list(media),
            reason="no captions available",
        )

    def reparked(self, instance: Instance, kind: Kind, park: NeedsCapability) -> str:
        return run_mod.run(make_ctx(instance, FakeDriver(kind, fetch_fn=lambda _unit: park)))

    def live(self, instance: Instance) -> LedgerEntry:
        return entry_for(make_ctx(instance, FakeDriver()))

    @TRANSCRIBED
    def test_a_rerun_lands_its_refetched_notes_over_the_stored_transcript(
        self, instance, kind, compose, park_body
    ):
        # The park was written over the file before transcription was redone,
        # and a transcription that then failed lost the transcript; keeping
        # the stale file instead would bar every change to the notes around
        # it. The re-fetch lands what a fresh share would hold.
        done = self.land(instance, kind, TRANSCRIBER_STAMP, compose("old notes", "the words"))
        report = self.reparked(instance, kind, self.park(park_body("new notes"), title="t2"))
        entry = self.live(instance)
        assert (entry.status, entry.path, entry.title) == (Status.DONE, done.path, "t2")
        fields, body = read_enrichment(instance.root / str(done.path))
        assert body == compose("new notes", "the words")
        assert (fields["title"], fields["via"], fields["model"]) == ("t2", "whisper-local", "base")
        assert "1 rewritten" in report
        assert (
            f"kept the stored transcript of {URL} under its re-fetched notes (no captions "
            f"available) — delete {done.path} first to transcribe it afresh"
        ) in report

    @TRANSCRIBED
    def test_an_unchanged_rerun_is_already_stored(self, instance, kind, compose, park_body):
        done = self.land(instance, kind, TRANSCRIBER_STAMP, compose("old notes", "the words"))
        out = instance.root / str(done.path)
        before = (out.read_bytes(), out.stat().st_mtime_ns)
        report = self.reparked(instance, kind, self.park(park_body("old notes")))
        assert self.live(instance).status is Status.DONE
        assert (out.read_bytes(), out.stat().st_mtime_ns) == before
        assert "Already stored — 1 unit" in report
        assert "rewritten" not in report

    def test_a_park_holding_an_empty_via_still_reads_unchanged(self, instance):
        # The drain appends its stamps after the park's own fields — an empty
        # `via` in the park's meta is dropped from its file — so the kept
        # rerun has to render them in that same place, not where the park
        # happened to hold the key.
        landed = {"title": "t", "channel": "c", "via": "whisper-local", "model": "base"}
        done = self.land(instance, Kind.YOUTUBE, landed, youtube_body("notes", "the words"))
        out = instance.root / str(done.path)
        before = (out.read_bytes(), out.stat().st_mtime_ns)
        park = dataclasses.replace(
            self.park(description_section("notes")),
            meta={"title": "t", "via": None, "channel": "c"},
        )
        report = self.reparked(instance, Kind.YOUTUBE, park)
        assert (out.read_bytes(), out.stat().st_mtime_ns) == before
        assert "Already stored — 1 unit" in report

    def test_a_caption_ending_in_a_newline_still_reads_unchanged(self, instance):
        # The drain reads a park's notes back off disk, stripped; the driver
        # hands them over as the post has them.
        body = post_body("the caption", "the words")
        done = self.land(instance, Kind.INSTAGRAM, TRANSCRIBER_STAMP, body)
        out = instance.root / str(done.path)
        before = (out.read_bytes(), out.stat().st_mtime_ns)
        report = self.reparked(instance, Kind.INSTAGRAM, self.park("the caption\n"))
        assert (out.read_bytes(), out.stat().st_mtime_ns) == before
        assert "Already stored — 1 unit" in report

    @TRANSCRIBED
    def test_a_rerun_with_no_notes_lands_the_bare_transcript(
        self,
        instance,
        kind,
        compose,
        park_body,  # noqa: ARG002 — the park under test carries no body at all
    ):
        # A video with no description, an episode with no show notes: the
        # park carries no body, and the transcript stands alone as it did.
        done = self.land(instance, kind, TRANSCRIBER_STAMP, compose("", "the words"))
        report = self.reparked(instance, kind, self.park(None))
        assert read_enrichment(instance.root / str(done.path))[1] == "## Transcript\n\nthe words"
        assert "Already stored — 1 unit" in report

    @TRANSCRIBED
    def test_a_rerun_with_no_transcript_stored_still_parks(
        self, instance, kind, compose, park_body
    ):
        # The frontmatter stamp is what says a transcript was composed: the
        # same body without it is notes, however it reads.
        done = self.land(instance, kind, {"title": "t"}, compose("old notes", "the words"))
        self.reparked(instance, kind, self.park(park_body("new notes")))
        entry = self.live(instance)
        assert (entry.status, entry.needs) == (Status.WAITING, Need.TRANSCRIBE)
        assert read_enrichment(instance.root / str(done.path))[1] == park_body("new notes")

    @TRANSCRIBED
    def test_deleting_the_stored_file_first_re_parks(self, instance, kind, compose, park_body):
        done = self.land(instance, kind, TRANSCRIBER_STAMP, compose("old notes", "the words"))
        (instance.root / str(done.path)).unlink()
        report = self.reparked(instance, kind, self.park(park_body("new notes")))
        entry = self.live(instance)
        assert (entry.status, entry.needs) == (Status.WAITING, Need.TRANSCRIBE)
        assert "kept the stored transcript" not in report

    def test_a_transcript_healed_under_its_own_name_lands_under_the_engines(self, instance):
        # What a fresh share would hold: the engine-named file, and the
        # heal's copy of the same unit gone with the landing that replaces it.
        transcribed = youtube_body("d", "the words")
        done = self.land(instance, Kind.YOUTUBE, TRANSCRIBER_STAMP, transcribed)
        heal_recorded_before_custody(
            instance,
            done,
            "transcribed-by-hand.md",
            render_enrichment(URL, TODAY, TRANSCRIBER_STAMP, transcribed),
        )
        ctx = make_ctx(instance, FakeDriver())
        TestRerun.seed_rerun(ctx)
        self.reparked(instance, Kind.YOUTUBE, self.park(description_section("d")))
        named = f"youtube-{work_hash(URL)[:6]}.md"
        assert self.live(instance).path == f"enrichment/{ITEM}/{named}"
        assert sorted(p.name for p in (instance.enrichment_dir / ITEM).glob("*.md")) == [named]

    def test_a_fetched_posts_own_transcript_heading_is_no_transcript(self, instance):
        # `via` is fetch provenance on an X post's file: a post whose text
        # carries a transcript heading parks for its video like any other.
        post = f"the post\n\n{TRANSCRIPT_HEADING}\n\nwords the author typed"
        self.land(instance, Kind.X, {"title": "t", "via": "fxtwitter"}, post)
        self.reparked(instance, Kind.X, self.park("the post"))
        entry = self.live(instance)
        assert (entry.status, entry.needs) == (Status.WAITING, Need.TRANSCRIBE)

    def test_a_transcript_no_landing_line_names_is_found_by_the_engines_name(self, instance):
        # What a compact before the landing-keeping one left: the queued
        # line alone. The engine's own name, proved by its URL, still finds
        # the transcript.
        done = self.land(instance, Kind.YOUTUBE, TRANSCRIBER_STAMP, youtube_body("d", "the words"))
        live = ledger.load(instance.ledger_path).values()
        instance.ledger_path.write_text("".join(ledger.to_line(e) + "\n" for e in live))
        assert ledger.latest_outputs(instance.ledger_path) == {}
        self.reparked(instance, Kind.YOUTUBE, self.park(description_section("d")))
        entry = self.live(instance)
        assert (entry.status, entry.path, entry.title) == (Status.DONE, done.path, done.title)

    def test_a_kept_transcript_still_stages_the_media_the_park_carries(self, instance):
        # A carousel's stills ride the park beside the video it transcribes;
        # a keep that dropped them would lose them, since nothing downstream
        # sees their URLs again.
        body = post_body("c", "the words")
        done = self.land(instance, Kind.INSTAGRAM, TRANSCRIBER_STAMP, body)
        still = "https://cdn.example.test/still.jpg"
        self.reparked(instance, Kind.INSTAGRAM, self.park("c", media=[still]))
        entries = ledger.load(instance.ledger_path)
        assert entries[done.hash].status is Status.DONE
        child = next(e for e in entries.values() if e.url == still)
        assert (child.job, child.parent) == (Job.MEDIA, done.hash)

    def test_only_a_rerun_keeps(self, instance):
        # A unit drained for the first time holds no landing to keep, even
        # where a transcript-shaped file stands at its name.
        write_item(instance, kinds=[Kind.YOUTUBE.value])
        out = instance.enrichment_dir / ITEM / f"youtube-{work_hash(URL)[:6]}.md"
        out.parent.mkdir(parents=True)
        out.write_text(
            render_enrichment(URL, TODAY, {"via": "whisper-local"}, youtube_body("d", "w")),
            encoding="utf-8",
        )
        self.reparked(instance, Kind.YOUTUBE, self.park(description_section("d")))
        assert self.live(instance).status is Status.WAITING

    def test_a_park_for_another_capability_parks_as_ever(self, instance):
        self.land(instance, Kind.YOUTUBE, TRANSCRIBER_STAMP, youtube_body("d", "the words"))
        park = NeedsCapability(need=Need.EXTRACT, reason="no extractor")
        self.reparked(instance, Kind.YOUTUBE, park)
        entry = self.live(instance)
        assert (entry.status, entry.needs) == (Status.WAITING, Need.EXTRACT)


class TestALandingThatChangedNothingIsNoNewerThanItsDigest:
    """A done line re-recording an output as it stood keeps the day that output landed.

    The field defect: a healing migration queued a thousand page reruns, and
    each page that re-fetched to the bytes on disk wrote a done line dated
    the day of the rerun. The digest backstop reads that date as when the
    enrichment last changed, so the item was listed under Digest these and a
    session re-digested a page nothing had touched.
    """

    def digested(self, instance: Instance) -> LedgerEntry:
        """The item's page landed and digested, both on the first day."""
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        digest_item(ctx)
        return entry_for(ctx)

    def rerun(self, instance: Instance, fetched: Outcome | None = None) -> str:
        """Re-fetch the landed page on a later day."""
        driver = FakeDriver() if fetched is None else FakeDriver(fetch_fn=lambda _unit: fetched)
        ctx = on_day(instance, driver, LATER)
        TestRerun.seed_rerun(ctx)
        return run_mod.run(ctx)

    def live(self, instance: Instance, url: str = URL) -> LedgerEntry:
        return entry_for(make_ctx(instance, FakeDriver()), url)

    def test_a_page_re_fetched_to_what_was_stored_is_not_listed(self, instance):
        done = self.digested(instance)
        report = self.rerun(instance)
        assert "Already stored" in report
        entry = self.live(instance)
        assert (entry.status, entry.path, entry.date) == (Status.DONE, done.path, TODAY)
        assert entry.at is not None
        assert entry.at.date() == LATER  # the write instant is still this run's
        assert run_mod.digest_orphans(instance) == []
        status = run_mod.status_report(make_ctx(instance, FakeDriver()))
        assert "Digest these" not in status

    def test_a_second_unchanged_rerun_still_dates_the_first_landing(self, instance):
        self.digested(instance)
        self.rerun(instance)
        ctx = on_day(instance, FakeDriver(), datetime.date(2026, 9, 15))
        TestRerun.seed_rerun(ctx)
        run_mod.run(ctx)
        assert self.live(instance).date == TODAY
        assert run_mod.digest_orphans(instance) == []

    def test_a_rerun_that_changed_the_page_is_listed(self, instance):
        self.digested(instance)
        report = self.rerun(instance, Content(meta={}, body="a different body " * 40))
        assert "1 rewritten" in report
        assert self.live(instance).date == LATER
        assert run_mod.digest_orphans(instance) == [ITEM]
        status = run_mod.status_report(make_ctx(instance, FakeDriver()))
        assert "Digest these — 1 item whose enrichment is newer than its digest" in status

    def test_a_first_landing_after_the_digest_is_listed(self, instance):
        self.digested(instance)
        more = "https://example.test/more"
        run_mod.fetch_urls(on_day(instance, FakeDriver(), LATER), ITEM, [more])
        assert self.live(instance, more).date == LATER
        assert run_mod.digest_orphans(instance) == [ITEM]

    def test_a_first_landing_on_content_already_at_its_name_dates_its_own_day(self, instance):
        # No landing is on record to carry a day from: a file standing at
        # the engine's name says nothing of when it landed.
        write_item(instance)
        digest_item(make_ctx(instance, FakeDriver()))
        out = instance.enrichment_dir / ITEM / f"web-{work_hash(URL)[:6]}.md"
        out.parent.mkdir(parents=True)
        out.write_text(
            render_enrichment(URL, TODAY, {"title": "t"}, "substantial body " * 30),
            encoding="utf-8",
        )
        report = run_mod.run(on_day(instance, FakeDriver(), LATER))
        assert "Already stored" in report
        assert self.live(instance).date == LATER
        assert run_mod.digest_orphans(instance) == [ITEM]

    def test_a_stub_kept_under_the_stored_page_is_not_listed(self, instance):
        self.digested(instance)
        report = self.rerun(instance, Content(meta={}, body="preview " * 20))
        assert "kept the stored body" in report
        assert self.live(instance).date == TODAY
        assert run_mod.digest_orphans(instance) == []

    def test_a_failed_re_fetch_that_keeps_its_landing_is_not_listed(self, instance):
        self.digested(instance)
        report = self.rerun(instance, Missing(evidence="HTTP 404"))
        assert "kept the stored copy" in report
        assert self.live(instance).date == TODAY
        assert run_mod.digest_orphans(instance) == []

    @pytest.mark.parametrize(
        "fetched",
        [Missing(evidence="HTTP 404"), Content(meta={}, body="preview " * 2)],
        ids=["failed", "stub"],
    )
    def test_a_copy_kept_and_moved_to_the_units_own_name_keeps_its_landing_day(
        self, instance, fetched
    ):
        # The keep moves a heal's odd-named copy to the unit's own name. Only
        # the name changed: the content the digest was drawn from stands.
        done = self.digested(instance)
        body = "the page, read by hand " * 20
        heal_recorded_before_custody(instance, done, "read-by-hand.md", body)
        self.rerun(instance, fetched)
        entry = self.live(instance)
        assert (entry.status, entry.path, entry.date) == (Status.DONE, done.path, TODAY)
        assert (instance.root / str(done.path)).read_text(encoding="utf-8") == body
        assert run_mod.digest_orphans(instance) == []

    def test_a_kept_copy_its_landing_does_not_name_dates_its_own_day(self, instance):
        # The landing names another file, and says nothing of the one kept.
        done = self.digested(instance)
        ledger.append(
            instance.ledger_path, dataclasses.replace(done, path=f"enrichment/{ITEM}/gone.md")
        )
        self.rerun(instance, Missing(evidence="HTTP 404"))
        entry = self.live(instance)
        assert (entry.path, entry.date) == (done.path, LATER)
        assert run_mod.digest_orphans(instance) == [ITEM]

    def test_a_renamed_items_landing_still_dates_its_unchanged_re_fetch(self, instance):
        # The landing recorded its path under the id the item had then.
        write_item(instance, NEW_ITEM)
        out = instance.enrichment_dir / NEW_ITEM / f"web-{work_hash(URL)[:6]}.md"
        out.parent.mkdir(parents=True)
        out.write_text(
            render_enrichment(URL, TODAY, {"title": "t"}, "substantial body " * 30),
            encoding="utf-8",
        )
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=OLD_ITEM,
                kind=Kind.WEB,
                status=Status.DONE,
                engine="0.2.0",
                date=TODAY,
                path=f"enrichment/{OLD_ITEM}/{out.name}",
            ),
        )
        digest_item(make_ctx(instance, FakeDriver()), NEW_ITEM)
        report = self.rerun(instance)
        assert "Already stored" in report
        entry = self.live(instance)
        assert (entry.item, entry.path, entry.date) == (
            NEW_ITEM,
            f"enrichment/{NEW_ITEM}/{out.name}",
            TODAY,
        )
        assert run_mod.digest_orphans(instance) == []

    @pytest.mark.parametrize(("notes", "listed"), [("old notes", False), ("new notes", True)])
    def test_a_kept_transcript_is_listed_only_when_its_notes_moved(self, instance, notes, listed):
        keeps = TestRerunKeepsItsTranscript()
        stored = youtube_body("old notes", "the words")
        keeps.land(instance, Kind.YOUTUBE, TRANSCRIBER_STAMP, stored)
        digest_item(make_ctx(instance, FakeDriver()))
        park = keeps.park(description_section(notes))
        driver = FakeDriver(Kind.YOUTUBE, fetch_fn=lambda _unit: park)
        report = run_mod.run(on_day(instance, driver, LATER))
        assert "kept the stored transcript" in report
        assert self.live(instance).date == (LATER if listed else TODAY)
        assert run_mod.digest_orphans(instance) == ([ITEM] if listed else [])


class TestSupersededOutputDrop:
    """A landing drops the unit's earlier output whatever name it carries."""

    def test_a_hand_named_output_for_the_same_url_leaves_on_the_landing(self, instance):
        # The field defect: a unit healed by hand pre-migration carried a
        # name outside the engine's <kind>-<hash6> set; the migration-seeded
        # rerun landed the engine-named file beside it and the item listed
        # two views of one unit forever.
        write_item(instance)
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True, exist_ok=True)
        healed = item_dir / "healed-by-hand.md"
        healed.write_text(f'---\nurl: "{URL}"\nfetched: "2026-07-01"\n---\n\nthe old view\n')
        run_mod.run(make_ctx(instance, FakeDriver()))
        assert not healed.exists()
        assert sorted(p.name for p in item_dir.glob("*.md")) == [f"web-{work_hash(URL)[:6]}.md"]

    def test_a_copy_recording_the_url_as_spelled_before_a_re_key_leaves_on_the_landing(
        self, instance
    ):
        # A re-key moved the unit's hash and left its file under the old
        # one, recording the URL as it was spelled then: one identity, so
        # one unit, and the landing that replaces it retires it.
        write_item(instance)
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True, exist_ok=True)
        respelled = "http://www.example.test/post/#top"
        assert work_identity(respelled, [FakeDriver()]) == work_hash(URL)
        stale = item_dir / f"web-{work_hash(respelled)[:6]}.md"
        stale.write_text(render_enrichment(respelled, TODAY, {}, "the old view"), encoding="utf-8")
        run_mod.run(make_ctx(instance, FakeDriver()))
        assert not stale.exists()
        assert sorted(p.name for p in item_dir.glob("*.md")) == [f"web-{work_hash(URL)[:6]}.md"]

    def test_a_neighbours_output_stays_whatever_it_is_named(self, instance):
        # The URL is the proof of ownership: another unit's file in the same
        # directory records another URL and is never this landing's to drop.
        write_item(instance)
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True, exist_ok=True)
        neighbour = item_dir / "web-aaaaaa.md"
        neighbour.write_text('---\nurl: "https://elsewhere.test/page"\n---\n\ntheir view\n')
        run_mod.run(make_ctx(instance, FakeDriver()))
        assert neighbour.exists()

    def test_an_unreadable_candidate_is_left_alone_and_stops_nothing(self, instance):
        # A file that cannot be read is not proof of anything — it stays,
        # the landing that met it still completes, and the walk keeps
        # going: a stale twin sorting AFTER the unreadable file still
        # leaves (the walk is sorted so the order is a fact, not a fluke).
        write_item(instance)
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True, exist_ok=True)
        garbled = item_dir / "a-garbled.md"
        garbled.write_bytes(b"\xff\xfe broken bytes")
        stale = item_dir / "z-healed-by-hand.md"
        stale.write_text(f'---\nurl: "{URL}"\n---\n\nthe old view\n')
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        assert garbled.exists()
        assert not stale.exists()
        assert entry_for(ctx).status is Status.DONE


class TestMarkTakesCustody:
    """A done heal moves the page output it names to the unit's own name and records it."""

    OWN = f"enrichment/{ITEM}/web-{work_hash(URL)[:6]}.md"
    HEAL = f"enrichment/{ITEM}/article-by-hand.md"

    def parked(self, instance: Instance) -> RunContext:
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver(fetch_fn=lambda _unit: Unusable(evidence="paywalled")))
        run_mod.run(ctx)
        return ctx

    def written(self, instance: Instance, path: str, content: bytes = b"read by hand\n") -> Path:
        file = instance.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        return file

    def test_a_heal_under_the_sessions_name_lands_at_the_units_own(self, instance):
        ctx = self.parked(instance)
        healed = self.written(instance, self.HEAL)
        confirmation = run_mod.mark(ctx, URL, Status.DONE, path=self.HEAL)
        assert entry_for(ctx).path == self.OWN
        assert (instance.root / self.OWN).read_bytes() == b"read by hand\n"
        assert not healed.exists()
        assert confirmation.endswith(f" · {self.HEAL} moved to {self.OWN}, the unit's own name")
        item = corpus.read_item(instance.corpus_dir / "2026" / f"{ITEM}.md")
        assert (item.status, item.enrichment) == ("enriched", [PurePosixPath(self.OWN).name])

    def test_a_done_heal_naming_no_file_anywhere_records_none(self, instance):
        ctx = self.parked(instance)
        confirmation = run_mod.mark(ctx, URL, Status.DONE)
        assert (entry_for(ctx).status, entry_for(ctx).path) == (Status.DONE, None)
        assert confirmation == f"marked {URL} ({work_hash(URL)}) done"

    def test_a_heal_that_cannot_be_read_still_moves(self, instance):
        # Unreadable is no proof it is another unit's.
        ctx = self.parked(instance)
        healed = self.written(instance, self.HEAL, b"\xff\xfe not utf-8")
        run_mod.mark(ctx, URL, Status.DONE, path=self.HEAL)
        assert entry_for(ctx).path == self.OWN
        assert (instance.root / self.OWN).read_bytes() == b"\xff\xfe not utf-8"
        assert not healed.exists()

    def test_a_heal_written_under_another_directory_moves_under_the_owner(self, instance):
        ctx = self.parked(instance)
        elsewhere = "enrichment/2026-08-01-elsewhere-000000/read.md"
        healed = self.written(instance, elsewhere)
        run_mod.mark(ctx, URL, Status.DONE, path=elsewhere)
        assert entry_for(ctx).path == self.OWN
        assert (instance.root / self.OWN).read_bytes() == b"read by hand\n"
        assert not healed.exists()

    def test_a_heal_replaces_the_units_own_landing_at_its_name(self, instance):
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        self.written(instance, self.HEAL)
        run_mod.mark(ctx, URL, Status.DONE, path=self.HEAL)
        assert entry_for(ctx).path == self.OWN
        assert (instance.root / self.OWN).read_bytes() == b"read by hand\n"
        assert sorted(p.name for p in (instance.enrichment_dir / ITEM).glob("*.md")) == [
            PurePosixPath(self.OWN).name
        ]

    def test_a_heal_replaces_the_earlier_heal_the_ledger_names_at_its_name(self, instance):
        # The earlier heal records no URL; the ledger's word makes it the unit's.
        ctx = self.parked(instance)
        self.written(instance, self.HEAL, b"first reading\n")
        run_mod.mark(ctx, URL, Status.DONE, path=self.HEAL)
        second = f"enrichment/{ITEM}/second-reading.md"
        self.written(instance, second, b"second reading\n")
        run_mod.mark(ctx, URL, Status.DONE, path=second)
        assert entry_for(ctx).path == self.OWN
        assert (instance.root / self.OWN).read_bytes() == b"second reading\n"
        assert not (instance.root / second).exists()

    def test_a_copy_recording_another_spelling_of_the_url_is_the_units_own(self, instance):
        # A file landed before a re-key records the URL as it was spelled then.
        ctx = self.parked(instance)
        respelled = "http://www.example.test/post/#top"
        assert work_identity(respelled, ctx.drivers) == work_hash(URL)
        self.written(instance, self.OWN, render_enrichment(respelled, TODAY, {}, "old").encode())
        self.written(instance, self.HEAL)
        run_mod.mark(ctx, URL, Status.DONE, path=self.HEAL)
        assert entry_for(ctx).path == self.OWN
        assert (instance.root / self.OWN).read_bytes() == b"read by hand\n"

    @pytest.mark.parametrize(
        "occupant",
        [
            render_enrichment("https://elsewhere.test/other", TODAY, {}, "their page").encode(),
            b"no frontmatter, so no proof whose it is\n",
            b"\xff\xfe unreadable",
        ],
        ids=["another-url", "no-url", "unreadable"],
    )
    def test_a_name_held_by_a_file_not_proven_the_units_leaves_the_heal_where_written(
        self, instance, occupant
    ):
        ctx = self.parked(instance)
        self.written(instance, self.OWN, occupant)
        healed = self.written(instance, self.HEAL)
        confirmation = run_mod.mark(ctx, URL, Status.DONE, path=self.HEAL)
        assert entry_for(ctx).path == self.HEAL
        assert healed.read_bytes() == b"read by hand\n"
        assert (instance.root / self.OWN).read_bytes() == occupant
        assert confirmation == f"marked {URL} ({work_hash(URL)}) done"

    @pytest.mark.parametrize(
        "path",
        [
            f"enrichment/{ITEM}/media-0.md",  # a description: the describe family
            f"enrichment/{ITEM}/read-by-hand.txt",  # not markdown
            "cache/read-by-hand.md",  # outside the enrichment tree
        ],
        ids=["description", "not-markdown", "outside-enrichment"],
    )
    def test_a_file_that_is_no_page_output_stays_where_it_is(self, instance, path):
        ctx = self.parked(instance)
        healed = self.written(instance, path)
        run_mod.mark(ctx, URL, Status.DONE, path=path)
        assert entry_for(ctx).path == path
        assert healed.exists()
        assert not (instance.root / self.OWN).exists()

    def test_a_file_recording_another_units_url_is_not_this_units_to_move(self, instance):
        ctx = self.parked(instance)
        other = render_enrichment("https://elsewhere.test/other", TODAY, {}, "theirs").encode()
        healed = self.written(instance, self.HEAL, other)
        run_mod.mark(ctx, URL, Status.DONE, path=self.HEAL)
        assert entry_for(ctx).path == self.HEAL
        assert healed.read_bytes() == other
        assert not (instance.root / self.OWN).exists()

    def test_a_path_escaping_the_root_moves_nothing(self, instance):
        ctx = self.parked(instance)
        outside = instance.root.parent / "outside.md"
        outside.write_text("not the instance's\n", encoding="utf-8")
        run_mod.mark(ctx, URL, Status.DONE, path="../outside.md")
        assert outside.read_text(encoding="utf-8") == "not the instance's\n"
        assert not (instance.root / self.OWN).exists()

    def test_a_done_heal_without_a_path_takes_custody_of_the_carried_landing(self, instance):
        # An engine before custody recorded the heal under the session's name.
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        healed = heal_recorded_before_custody(
            instance, entry_for(ctx), "read-by-hand.md", "read by hand\n"
        )
        run_mod.mark(ctx, URL, Status.DONE)
        assert entry_for(ctx).path == self.OWN
        assert (instance.root / self.OWN).read_text(encoding="utf-8") == "read by hand\n"
        assert not healed.exists()

    def test_a_media_units_file_is_recorded_as_given(self, instance):
        # A download's name is its slot, never a page unit's.
        signed = "https://cdn.example.test/hero.png?si=abc123"
        write_item(instance)
        fetch = lambda _unit: Content(meta={}, body="b" * 400, media=[signed])  # noqa: E731
        outage = HttpResponse(status=503, content_type="image/png", body=b"")
        ctx = make_ctx(
            instance, FakeDriver(fetch_fn=fetch), transport=FakeTransport({signed: outage})
        )
        run_mod.run(ctx)
        described = f"enrichment/{ITEM}/hero-read-by-hand.md"
        healed = self.written(instance, described)
        run_mod.mark(ctx, signed, Status.DONE, path=described)
        assert entry_for(ctx, signed).path == described
        assert healed.exists()

    def test_a_heal_that_did_not_land_moves_nothing(self, instance):
        # A clock set behind the unit's line: the heal loses, and nothing
        # acts on a correction that did not happen.
        self.parked(instance)
        healed = self.written(instance, self.HEAL)
        behind = make_ctx(instance, FakeDriver(), now=lambda: NOW - datetime.timedelta(days=1))
        with pytest.raises(ValueError, match="did not take effect"):
            run_mod.mark(behind, URL, Status.DONE, path=self.HEAL)
        assert healed.exists()
        assert not (instance.root / self.OWN).exists()


class TestIsMediaFile:
    """The one predicate: the cap counts it, the digest lists it, lint compares it."""

    @pytest.mark.parametrize(
        ("name", "media"),
        [
            ("media-0.png", True),
            ("media-12.jpg", True),
            ("a1b2c3-asset-0.png", True),
            # The session's written description of a capture, not a file a
            # page can embed.
            ("media-0.md", False),
            # An atomic write killed before its replace: half a file.
            ("media-0.png.a1b2c3d4.tmp", False),
            ("a1b2c3-asset-0.png.a1b2c3d4.tmp", False),
            ("web-abc123.md", False),
            ("transcript.txt", False),
        ],
    )
    def test_the_media_family(self, tmp_path, name, media):
        path = tmp_path / name
        path.write_bytes(b"bytes")
        assert is_media_file(path) is media

    def test_a_directory_wearing_a_media_name_is_not_a_media_file(self, tmp_path):
        (tmp_path / "media-0.png").mkdir()
        assert is_media_file(tmp_path / "media-0.png") is False


class TestMediaStage:
    IMG1 = "https://cdn.example.test/a.png"
    IMG2 = "https://cdn.example.test/b.jpg"

    def media_fetch(self, urls):
        def fetch(_unit):
            return Content(meta={}, body="b" * 400, media=list(urls))

        return fetch

    @staticmethod
    def distinct_images(urls):
        """Each URL serving bytes of its own: equal bytes land once, as one file."""
        return {
            url: HttpResponse(status=200, content_type="image/png", body=url.encode())
            for url in urls
        }

    def test_media_downloads_are_ledgered_with_parents_kind(self, instance):
        write_item(instance)
        transport = FakeTransport(
            {
                self.IMG1: HttpResponse(status=200, content_type="image/png", body=b"png"),
                self.IMG2: HttpResponse(status=200, content_type="image/jpeg", body=b"jpg"),
            }
        )
        driver = FakeDriver(kind=Kind.X, fetch_fn=self.media_fetch([self.IMG1, self.IMG2]))
        ctx = make_ctx(instance, driver, transport=transport)
        run_mod.run(ctx)
        entries = ledger.load(instance.ledger_path)
        media = entries[work_hash(self.IMG1)]
        assert media.job is Job.MEDIA
        assert media.kind is Kind.X  # the parent's kind
        assert media.parent == work_hash(URL)
        assert media.status is Status.DONE
        assert media.path == f"enrichment/{ITEM}/media-0.png"
        assert (instance.root / media.path).read_bytes() == b"png"
        assert entries[work_hash(self.IMG2)].path == f"enrichment/{ITEM}/media-1.jpg"

    def test_a_downloaded_media_file_lands_atomically(self, instance, monkeypatch):
        # A media file is content, not a scratch artifact: a run killed
        # mid-download must not leave a half-image standing where the
        # ledger says a whole one is. Asserting the seam, because a plain
        # write_bytes leaves no evidence behind once it succeeds.
        written: list[Path] = []
        real = atomic.write_bytes

        def spy(path, data):
            written.append(path)
            real(path, data)

        monkeypatch.setattr(run_mod.atomic, "write_bytes", spy)
        write_item(instance)
        transport = FakeTransport(
            {self.IMG1: HttpResponse(status=200, content_type="image/png", body=b"png")}
        )
        driver = FakeDriver(kind=Kind.X, fetch_fn=self.media_fetch([self.IMG1]))
        run_mod.run(make_ctx(instance, driver, transport=transport))
        standing = instance.root / f"enrichment/{ITEM}/media-0.png"
        assert standing.read_bytes() == b"png"
        assert standing in written

    def test_a_failed_media_write_leaves_the_standing_file_whole(self, instance, monkeypatch):
        write_item(instance)
        transport = FakeTransport(
            {self.IMG1: HttpResponse(status=200, content_type="image/png", body=b"png")}
        )
        driver = FakeDriver(kind=Kind.X, fetch_fn=self.media_fetch([self.IMG1]))
        run_mod.run(make_ctx(instance, driver, transport=transport))
        standing = instance.root / f"enrichment/{ITEM}/media-0.png"
        before = sorted(p.name for p in standing.parent.iterdir())

        failing_fdopen(monkeypatch)
        with pytest.raises(OSError, match="No space left"):
            run_mod.atomic.write_bytes(standing, b"truncated")
        assert standing.read_bytes() == b"png"
        # No half-written temp left beside it.
        assert sorted(p.name for p in standing.parent.iterdir()) == before

    def test_media_config_none_ledgers_the_emit_and_rests_the_unit(self, instance):
        # `none` gates the FETCH, never the emit. Dropping a driver's
        # media URLs at the emit site left no ledger line, no note, and no
        # recovery when the config flipped back — the media was simply
        # gone. The emitted unit now rests exactly like the redrain's:
        # ledgered, unfetched, no attempts burned, the withheld-cohort
        # note fired once.
        write_item(instance)
        driver = FakeDriver(fetch_fn=self.media_fetch([self.IMG1]))
        transport = FakeTransport(
            {self.IMG1: HttpResponse(status=200, content_type="image/png", body=b"png")}
        )
        report = run_mod.run(
            make_ctx(
                instance, driver, config=Config(media_fetch=MediaFetch.NONE), transport=transport
            )
        )
        resting = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert resting.job is Job.MEDIA
        assert resting.status is Status.QUEUED
        assert resting.attempts is None
        assert resting.parent == work_hash(URL)
        assert ("GET", self.IMG1) not in transport.calls
        assert not (instance.root / f"enrichment/{ITEM}/media-0.png").exists()
        assert "media_fetch is `none`" in report  # the withheld cohort, noted once

    def test_a_rested_media_emit_drains_when_the_config_flips_back(self, instance):
        write_item(instance)
        driver = FakeDriver(fetch_fn=self.media_fetch([self.IMG1]))
        transport = FakeTransport(
            {self.IMG1: HttpResponse(status=200, content_type="image/png", body=b"png")}
        )
        run_mod.run(
            make_ctx(
                instance, driver, config=Config(media_fetch=MediaFetch.NONE), transport=transport
            )
        )
        run_mod.run(make_ctx(instance, driver, transport=transport))  # `lead` again
        drained = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert drained.status is Status.DONE
        assert (instance.root / f"enrichment/{ITEM}/media-0.png").read_bytes() == b"png"

    def park_fetch(self, urls):
        def fetch(_unit):
            return NeedsCapability(
                need=Need.TRANSCRIBE,
                meta={"enclosure": "https://cdn.example.test/reel.mp4"},
                media=list(urls),
                reason="post resolved — video awaits transcription",
            )

        return fetch

    def test_a_capability_park_ledgers_and_downloads_the_media_it_carries(self, instance):
        # The mixed carousel: the video leaves for the transcribe drain and
        # the stills ride the park, or nothing downstream ever sees them —
        # a park records no outputs of its own to hold them.
        write_item(instance)
        transport = FakeTransport(
            {
                self.IMG1: HttpResponse(status=200, content_type="image/png", body=b"png"),
                self.IMG2: HttpResponse(status=200, content_type="image/jpeg", body=b"jpg"),
            }
        )
        driver = FakeDriver(kind=Kind.INSTAGRAM, fetch_fn=self.park_fetch([self.IMG1, self.IMG2]))
        run_mod.run(make_ctx(instance, driver, transport=transport))
        entries = ledger.load(instance.ledger_path)
        assert entries[work_hash(URL)].status is Status.WAITING
        still = entries[work_hash(self.IMG1)]
        assert still.job is Job.MEDIA
        assert still.kind is Kind.INSTAGRAM  # the parent's kind
        assert still.parent == work_hash(URL)
        assert still.depth == 1
        assert still.status is Status.DONE
        assert still.path == f"enrichment/{ITEM}/media-0.png"
        assert (instance.root / still.path).read_bytes() == b"png"
        assert entries[work_hash(self.IMG2)].path == f"enrichment/{ITEM}/media-1.jpg"

    def test_a_capability_park_carrying_no_media_ledgers_no_children(self, instance):
        write_item(instance)
        driver = FakeDriver(kind=Kind.INSTAGRAM, fetch_fn=self.park_fetch([]))
        run_mod.run(make_ctx(instance, driver))
        assert list(ledger.load(instance.ledger_path)) == [work_hash(URL)]

    def test_a_parks_media_rests_ledgered_under_media_config_none(self, instance):
        write_item(instance)
        driver = FakeDriver(kind=Kind.INSTAGRAM, fetch_fn=self.park_fetch([self.IMG1]))
        transport = FakeTransport(
            {self.IMG1: HttpResponse(status=200, content_type="image/png", body=b"png")}
        )
        run_mod.run(
            make_ctx(
                instance, driver, config=Config(media_fetch=MediaFetch.NONE), transport=transport
            )
        )
        resting = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert resting.job is Job.MEDIA
        assert resting.status is Status.QUEUED
        assert resting.attempts is None
        assert resting.parent == work_hash(URL)
        assert ("GET", self.IMG1) not in transport.calls
        assert not (instance.root / f"enrichment/{ITEM}/media-0.png").exists()

    def test_media_config_none_gates_the_redrain_too(self, instance):
        # Run 1 under `lead`: the download 503s and the media unit parks
        # blocked, an ordinary ledgered unit now.
        write_item(instance)
        outage = HttpResponse(status=503, content_type="text/html", body=b"")
        driver = FakeDriver(fetch_fn=self.media_fetch([self.IMG1]))
        run_mod.run(make_ctx(instance, driver, transport=FakeTransport({self.IMG1: outage})))
        parked = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert parked.status is Status.BLOCKED

        # The owner sets `none`; the redrain must not download it — none
        # means none on every path, and the unit rests exactly where it
        # parked: same status, no attempts burned, nothing on disk.
        healed = FakeTransport(
            {self.IMG1: HttpResponse(status=200, content_type="image/png", body=b"png")}
        )
        none = Config(media_fetch=MediaFetch.NONE)
        report = run_mod.run(
            make_ctx(instance, driver, config=none, transport=healed, now=retry_clock(1))
        )
        resting = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert resting.status is Status.BLOCKED
        assert resting.attempts == 1
        assert ("GET", self.IMG1) not in healed.calls
        assert not (instance.root / f"enrichment/{ITEM}/media-0.png").exists()
        assert "media_fetch" in report

        # Turned back on, the unit resumes cleanly through the redrain.
        run_mod.run(make_ctx(instance, driver, transport=healed, now=retry_clock(1)))
        assert ledger.load(instance.ledger_path)[work_hash(self.IMG1)].status is Status.DONE
        assert (instance.root / f"enrichment/{ITEM}/media-0.png").read_bytes() == b"png"

    def _park_blocked_media(self, instance) -> FakeDriver:
        """One media unit parked ``blocked`` by a 503 under an active config."""
        write_item(instance)
        outage = HttpResponse(status=503, content_type="text/html", body=b"")
        driver = FakeDriver(fetch_fn=self.media_fetch([self.IMG1]))
        run_mod.run(make_ctx(instance, driver, transport=FakeTransport({self.IMG1: outage})))
        assert ledger.load(instance.ledger_path)[work_hash(self.IMG1)].status is Status.BLOCKED
        return driver

    def test_a_resting_media_unit_waits_on_the_owner_not_the_engine(self, instance):
        # Under `none` the drain defers every media job, so the standing
        # view's "Waiting on the engine — it retries by itself" was false:
        # the unit waits on the owner turning media_fetch back on, and the
        # row must say so.
        driver = self._park_blocked_media(instance)
        report = run_mod.status_report(
            make_ctx(instance, driver, config=Config(media_fetch=MediaFetch.NONE))
        )
        assert "Waiting on the engine" not in report
        yours = report.split("### Needs you", 1)[1]
        assert self.IMG1 in yours
        assert "media_fetch is `none` — stays parked until it is turned back on" in yours
        assert f"attempt 1 of {MAX_BLOCKED_ATTEMPTS}" not in report  # nothing retries
        assert "next try" not in report

    def test_a_parked_media_unit_under_an_active_config_still_waits_on_the_engine(self, instance):
        driver = self._park_blocked_media(instance)
        report = run_mod.status_report(make_ctx(instance, driver))
        assert "### Waiting on the engine — 1 entry it retries by itself" in report
        assert f"attempt 1 of {MAX_BLOCKED_ATTEMPTS}" in report

    def test_a_manual_media_unit_keeps_its_own_reason_under_none(self, instance):
        # `manual` media rows already wait on the owner, and flipping the
        # config resumes nothing for them — their stated reason stands.
        write_item(instance)
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(self.IMG1),
                url=self.IMG1,
                item=ITEM,
                kind=Kind.WEB,
                status=Status.MANUAL,
                engine="0.2.0",
                date=datetime.date(2026, 8, 19),
                job=Job.MEDIA,
                parent=work_hash(URL),
                depth=1,
                reason="download failed 5 times — inspect by hand",
            ),
        )
        report = run_mod.status_report(
            make_ctx(instance, FakeDriver(), config=Config(media_fetch=MediaFetch.NONE))
        )
        yours = report.split("### Needs you", 1)[1]
        assert "download failed 5 times — inspect by hand" in yours
        assert "media_fetch is `none`" not in yours

    def test_oversize_media_is_skipped_with_reason(self, instance):
        write_item(instance)
        huge = HttpResponse(
            status=200, content_type="image/png", body=b"x" * (run_mod.MEDIA_MAX_BYTES + 1)
        )
        ctx = make_ctx(
            instance,
            FakeDriver(fetch_fn=self.media_fetch([self.IMG1])),
            transport=FakeTransport({self.IMG1: huge}),
        )
        run_mod.run(ctx)
        entry = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert entry.status is Status.SKIPPED
        assert entry.reason == "media exceeds 10MB ceiling"

    def test_the_media_get_carries_the_byte_ceiling(self, instance):
        # The ceiling rides the fetch so the transport stops reading one
        # byte past it — a GET without it buffers a lying server's whole
        # body before the size check ever runs.
        write_item(instance)
        img = HttpResponse(status=200, content_type="image/png", body=b"p")
        transport = FakeTransport({self.IMG1: img})
        ctx = make_ctx(
            instance, FakeDriver(fetch_fn=self.media_fetch([self.IMG1])), transport=transport
        )
        run_mod.run(ctx)
        bounded = [
            limit
            for (method, url), limit in zip(transport.calls, transport.limits, strict=True)
            if url == self.IMG1 and method == "GET"
        ]
        assert bounded == [run_mod.MEDIA_MAX_BYTES]

    def test_transient_media_failure_is_blocked_and_redrains_without_a_driver(self, instance):
        write_item(instance)
        outage = HttpResponse(status=503, content_type="text/html", body=b"")
        driver = FakeDriver(fetch_fn=self.media_fetch([self.IMG1]))
        ctx = make_ctx(instance, driver, transport=FakeTransport({self.IMG1: outage}))
        run_mod.run(ctx)
        entry = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert entry.status is Status.BLOCKED
        assert entry.attempts == 1

        healed = FakeTransport(
            {self.IMG1: HttpResponse(status=200, content_type="image/png", body=b"png")}
        )
        ctx2 = make_ctx(instance, driver, transport=healed, now=retry_clock(1))
        run_mod.run(ctx2)
        entry = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert entry.status is Status.DONE
        # The media redrain never went through a driver fetch:
        assert all(unit.url != self.IMG1 for unit in driver.fetched)

    def test_an_empty_media_body_is_blocked_and_never_written(self, instance):
        # The Instagram embed proxies answer an out-of-range media index
        # with a 200 and no body at all; written through, that is an empty
        # `media-0.png` the ledger calls done.
        write_item(instance)
        hollow = HttpResponse(status=200, content_type="image/png", body=b"")
        ctx = make_ctx(
            instance,
            FakeDriver(fetch_fn=self.media_fetch([self.IMG1])),
            transport=FakeTransport({self.IMG1: hollow}),
        )
        run_mod.run(ctx)
        entry = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert entry.status is Status.BLOCKED
        assert entry.reason == "media URL returned an empty response body"
        assert entry.attempts == 1
        assert entry.path is None
        assert not any((instance.enrichment_dir / ITEM).glob("media-*"))

    def test_an_empty_media_body_redrains_when_the_server_serves_bytes(self, instance):
        write_item(instance)
        hollow = HttpResponse(status=200, content_type="image/png", body=b"")
        driver = FakeDriver(fetch_fn=self.media_fetch([self.IMG1]))
        run_mod.run(make_ctx(instance, driver, transport=FakeTransport({self.IMG1: hollow})))
        assert ledger.load(instance.ledger_path)[work_hash(self.IMG1)].status is Status.BLOCKED

        healed = FakeTransport(
            {self.IMG1: HttpResponse(status=200, content_type="image/png", body=b"png")}
        )
        run_mod.run(make_ctx(instance, driver, transport=healed, now=retry_clock(1)))
        entry = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert entry.status is Status.DONE
        assert (instance.root / f"enrichment/{ITEM}/media-0.png").read_bytes() == b"png"

    def test_a_stalled_media_download_parks_blocked_and_the_run_reports(
        self, instance, monkeypatch
    ):
        # Over the real transport: a CDN that answers at once and then
        # drips the image a byte at a time held a run on one open socket
        # until it was killed, with no ledger line and no report.
        monkeypatch.setattr(transport_mod, "STALL_WINDOW", 0.3)
        monkeypatch.setattr(transport_mod, "STALL_MIN_BYTES", 1024)
        steps = [(0, response_head(length=100_000) + PNG_BYTES), *drip(b"x" * 1000, every=0.01)]
        write_item(instance)
        with paced_server(steps) as served:
            image = served.base + "/drip.png"
            driver = FakeDriver(fetch_fn=self.media_fetch([image]))
            report = run_mod.run(make_ctx(instance, driver, transport=urllib_transport))
        entry = ledger.load(instance.ledger_path)[work_hash(image)]
        assert entry.status is Status.BLOCKED
        assert entry.reason == "transfer stalled: body slower than 1024 bytes per 0.3s"
        assert entry.attempts == 1
        assert not any((instance.enrichment_dir / ITEM).glob("media-*"))
        assert "**blocked** 1" in report
        assert "transfer stalled: body slower than 1024 bytes per 0.3s" in report

    def test_a_truncated_media_download_parks_blocked_never_lands(self, instance):
        # A server hanging up short of its Content-Length read as a quiet
        # end of body under the media ceiling: the image's first bytes
        # landed as a whole file under a done line.
        write_item(instance)
        with truncating_server(body=PNG_BYTES) as image:
            driver = FakeDriver(fetch_fn=self.media_fetch([image]))
            run_mod.run(make_ctx(instance, driver, transport=urllib_transport))
        entry = ledger.load(instance.ledger_path)[work_hash(image)]
        assert entry.status is Status.BLOCKED
        assert entry.reason is not None
        assert entry.reason.startswith("connection failed (truncated response body")
        assert not any((instance.enrichment_dir / ITEM).glob("media-*"))

    @pytest.mark.parametrize(
        ("body", "shape"),
        [
            (b"<!doctype html><html><body>Page not found</body></html>", "HTML"),
            (b'<?xml version="1.0"?><error><code>404</code></error>', "XML"),
            (b'{"error": "not found"}', "JSON"),
        ],
    )
    def test_a_document_body_is_blocked_and_never_written(self, instance, body, shape):
        # A framework's catch-all route answers an og:image URL with the
        # site's own HTML under a 200; written through, that is 89KB of
        # markup stored as `media-0.jpg` and a unit the ledger calls done.
        write_item(instance)
        page = HttpResponse(status=200, content_type="image/png", body=body)
        ctx = make_ctx(
            instance,
            FakeDriver(fetch_fn=self.media_fetch([self.IMG1])),
            transport=FakeTransport({self.IMG1: page}),
        )
        run_mod.run(ctx)
        entry = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert entry.status is Status.BLOCKED
        assert entry.reason == f"media URL answered with {shape}, not media bytes"
        assert entry.attempts == 1
        assert entry.path is None
        assert not any((instance.enrichment_dir / ITEM).glob("media-*"))

    def test_a_permanent_document_body_escalates_to_manual(self, instance):
        # A bot wall clears by a later try; a catch-all route never does.
        # Blocked is what tells those two apart, and `enrich mark` heals
        # what lands in manual.
        write_item(instance)
        page = HttpResponse(status=200, content_type="text/html", body=b"<html>shell</html>")
        ctx = make_ctx(
            instance,
            FakeDriver(fetch_fn=self.media_fetch([self.IMG1])),
            transport=FakeTransport({self.IMG1: page}),
        )
        for failed in range(MAX_BLOCKED_ATTEMPTS):
            run_mod.run(dataclasses.replace(ctx, now=retry_clock(failed)))
        entry = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert entry.status is Status.MANUAL
        assert entry.reason == (
            f"still blocked after {MAX_BLOCKED_ATTEMPTS} attempts — "
            "media URL answered with HTML, not media bytes"
        )
        assert not any((instance.enrichment_dir / ITEM).glob("media-*"))

    def test_the_bytes_name_the_file_never_the_url(self, instance):
        # CDNs content-negotiate: a `.jpg` URL answers with PNG bytes, and
        # an extension that lies about its body breaks every reader after.
        write_item(instance)
        ctx = make_ctx(
            instance,
            FakeDriver(fetch_fn=self.media_fetch([self.IMG2])),
            transport=FakeTransport(
                {self.IMG2: HttpResponse(status=200, content_type="image/jpeg", body=PNG_BYTES)}
            ),
        )
        run_mod.run(ctx)
        entry = ledger.load(instance.ledger_path)[work_hash(self.IMG2)]
        assert entry.path == f"enrichment/{ITEM}/media-0.png"
        assert (instance.root / entry.path).read_bytes() == PNG_BYTES

    def test_unrecognized_bytes_keep_the_urls_extension(self, instance):
        write_item(instance)
        opaque = b"\x00\x01\x02\x03 a format nobody named"
        ctx = make_ctx(
            instance,
            FakeDriver(fetch_fn=self.media_fetch([self.IMG2])),
            transport=FakeTransport(
                {self.IMG2: HttpResponse(status=200, content_type="image/jpeg", body=opaque)}
            ),
        )
        run_mod.run(ctx)
        assert ledger.load(instance.ledger_path)[work_hash(self.IMG2)].path == (
            f"enrichment/{ITEM}/media-0.jpg"
        )

    def _jpeg_in_the_slot(self, instance) -> FakeDriver:
        """One media unit downloaded from a `.jpg` URL, JPEG bytes and all."""
        write_item(instance)
        driver = FakeDriver(fetch_fn=self.media_fetch([self.IMG2]))
        transport = FakeTransport(
            {self.IMG2: HttpResponse(status=200, content_type="image/jpeg", body=JPEG_BYTES)}
        )
        run_mod.run(make_ctx(instance, driver, transport=transport))
        assert sorted(p.name for p in (instance.enrichment_dir / ITEM).glob("media-*")) == [
            "media-0.jpg"
        ]
        return driver

    def _redownload(self, instance, driver, body: bytes) -> None:
        """Fetch the landed media unit again (``enrich fetch`` on its URL), serving ``body``."""
        transport = FakeTransport(
            {self.IMG2: HttpResponse(status=200, content_type="image/jpeg", body=body)}
        )
        run_mod.fetch_urls(make_ctx(instance, driver, transport=transport), ITEM, [self.IMG2])

    def test_a_redownload_in_a_new_format_replaces_the_slot(self, instance):
        # The slot names the file and the bytes name its extension, so a
        # CDN that switches format between runs must not leave `media-0.png`
        # standing beside `media-0.jpg` — two files in one slot, both
        # spending the item's media cap.
        self._redownload(instance, self._jpeg_in_the_slot(instance), PNG_BYTES)
        entry = ledger.load(instance.ledger_path)[work_hash(self.IMG2)]
        assert entry.status is Status.DONE
        assert entry.path == f"enrichment/{ITEM}/media-0.png"
        assert sorted(p.name for p in (instance.enrichment_dir / ITEM).glob("media-*")) == [
            "media-0.png"
        ]

    def test_a_replaced_slot_leaves_the_session_description_alone(self, instance):
        # `media-0.md` is the session's description of the capture, not a
        # file in the slot — the sweep that clears the old format must
        # never take it.
        driver = self._jpeg_in_the_slot(instance)
        described = instance.enrichment_dir / ITEM / "media-0.md"
        described.write_text("the photographed page, described\n", encoding="utf-8")

        self._redownload(instance, driver, PNG_BYTES)
        assert described.read_text() == "the photographed page, described\n"
        assert sorted(p.name for p in described.parent.glob("media-0.*")) == [
            "media-0.md",
            "media-0.png",
        ]

    def test_a_replaced_slot_sweeps_an_interrupted_downloads_temp(self, instance):
        # No reader counts a `.tmp` as media any more, so the slot sweep is
        # the only thing left that clears one — it names them explicitly
        # rather than leaning on the media predicate.
        driver = self._jpeg_in_the_slot(instance)
        orphan = instance.enrichment_dir / ITEM / f"media-0.jpg.a1b2c3d4{atomic.TEMP_SUFFIX}"
        orphan.write_bytes(b"half a download")

        self._redownload(instance, driver, PNG_BYTES)
        assert not orphan.exists()
        assert sorted(p.name for p in orphan.parent.glob("media-0.*")) == ["media-0.png"]

    def test_an_orphaned_temp_never_spends_the_media_cap(self, instance):
        # Before the exclusion the orphan was the item's fourth media-family
        # file and the download it displaced was refused permanently.
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True)
        for n in range(MEDIA_MAX_FILES - 1):
            (item_dir / f"aaaaaa-asset-{n}.png").write_bytes(b"asset")
        (item_dir / f"media-3.png.a1b2c3d4{atomic.TEMP_SUFFIX}").write_bytes(b"half a download")
        write_item(instance)
        ctx = make_ctx(
            instance,
            FakeDriver(fetch_fn=self.media_fetch([self.IMG1])),
            transport=FakeTransport(
                {self.IMG1: HttpResponse(status=200, content_type="image/png", body=PNG_BYTES)}
            ),
        )
        run_mod.run(ctx)
        assert ledger.load(instance.ledger_path)[work_hash(self.IMG1)].status is Status.DONE
        assert (item_dir / "media-0.png").is_file()

    def test_media_cap_of_four_files_per_item(self, instance):
        write_item(instance)
        urls = [f"https://cdn.example.test/img-{n}.png" for n in range(MEDIA_MAX_FILES + 2)]
        responses = self.distinct_images(urls)
        ctx = make_ctx(
            instance,
            FakeDriver(fetch_fn=self.media_fetch(urls)),
            transport=FakeTransport(responses),
        )
        run_mod.run(ctx)
        entries = ledger.load(instance.ledger_path)
        files = sorted(p.name for p in (instance.enrichment_dir / ITEM).glob("media-*.png"))
        assert len(files) == MEDIA_MAX_FILES
        skipped = [entries[work_hash(url)] for url in urls[MEDIA_MAX_FILES:]]
        assert all(e.status is Status.SKIPPED for e in skipped)
        assert all(e.reason == f"media cap ({MEDIA_MAX_FILES} files) reached" for e in skipped)

    def test_a_redownload_at_the_cap_overwrites_in_place(self, instance):
        # The item is full, but the unit's own file stands in its slot:
        # replacing it spends nothing, so the cap has nothing to refuse —
        # and a refusal here is terminal, over a file the item still holds.
        write_item(instance)
        urls = [f"https://cdn.example.test/img-{n}.png" for n in range(MEDIA_MAX_FILES)]
        responses = self.distinct_images(urls)
        driver = FakeDriver(fetch_fn=self.media_fetch(urls))
        run_mod.run(make_ctx(instance, driver, transport=FakeTransport(responses)))
        responses[urls[0]] = HttpResponse(status=200, content_type="image/png", body=PNG_BYTES)
        ctx = make_ctx(instance, driver, transport=FakeTransport(responses))
        run_mod.fetch_urls(ctx, ITEM, [urls[0]])
        entry = entry_for(ctx, urls[0])
        assert entry.status is Status.DONE
        assert entry.path == f"enrichment/{ITEM}/media-0.png"
        assert (instance.root / entry.path).read_bytes() == PNG_BYTES

    @pytest.mark.parametrize("kind", [Kind.INSTAGRAM, Kind.X])
    def test_pooled_media_kinds_carry_the_whole_post(self, instance, kind):
        # An Instagram carousel or an X thread is ONE post split across
        # files — the tight embedded-extras cap must not truncate it. The
        # kinds are literals, not POOLED_MEDIA_KINDS: a kind dropped from
        # the set must fail here, not silently drop its own test case.
        write_item(instance)
        urls = [f"https://cdn.example.test/slide-{n}.png" for n in range(MEDIA_MAX_FILES + 4)]
        responses = self.distinct_images(urls)
        ctx = make_ctx(
            instance,
            FakeDriver(kind=kind, fetch_fn=self.media_fetch(urls)),
            transport=FakeTransport(responses),
        )
        run_mod.run(ctx)
        entries = ledger.load(instance.ledger_path)
        assert all(entries[work_hash(url)].status is Status.DONE for url in urls)
        files = sorted(p.name for p in (instance.enrichment_dir / ITEM).glob("media-*.png"))
        assert len(files) == len(urls)

    def test_the_pooled_cap_is_a_safety_backstop(self, instance):
        write_item(instance)
        urls = [
            f"https://cdn.example.test/slide-{n}.png" for n in range(MEDIA_MAX_FILES_POOLED + 2)
        ]
        responses = self.distinct_images(urls)
        ctx = make_ctx(
            instance,
            FakeDriver(kind=Kind.INSTAGRAM, fetch_fn=self.media_fetch(urls)),
            transport=FakeTransport(responses),
        )
        run_mod.run(ctx)
        entries = ledger.load(instance.ledger_path)
        files = sorted(p.name for p in (instance.enrichment_dir / ITEM).glob("media-*.png"))
        assert len(files) == MEDIA_MAX_FILES_POOLED
        skipped = [entries[work_hash(url)] for url in urls[MEDIA_MAX_FILES_POOLED:]]
        assert all(e.status is Status.SKIPPED for e in skipped)
        assert all(
            e.reason == f"media cap ({MEDIA_MAX_FILES_POOLED} files) reached" for e in skipped
        )

    def test_dead_media_siblings_never_spend_the_file_cap(self, instance):
        # The wild shape: an X thread pooling 6 photos whose first two 404.
        # The cap bounds FILES, so all four survivors must land — a cap that
        # counted ledger positions instead recorded a terminal `skipped
        # media cap` on two units with only two files on disk, and terminal
        # means lost forever, with a false reason on the record.
        urls = [f"https://cdn.example.test/p{n}.png" for n in range(MEDIA_MAX_FILES + 2)]
        gone = HttpResponse(status=404, content_type="text/html", body=b"")
        responses = self.distinct_images(urls[2:])
        responses[urls[0]] = gone
        responses[urls[1]] = gone
        write_item(instance)
        ctx = make_ctx(
            instance,
            FakeDriver(fetch_fn=self.media_fetch(urls)),
            transport=FakeTransport(responses),
        )
        run_mod.run(ctx)
        entries = ledger.load(instance.ledger_path)
        statuses = [entries[work_hash(url)].status for url in urls]
        assert statuses == [Status.DEAD, Status.DEAD] + [Status.DONE] * MEDIA_MAX_FILES
        files = sorted(p.name for p in (instance.enrichment_dir / ITEM).glob("media-*"))
        assert len(files) == MEDIA_MAX_FILES
        for url in urls[2:]:
            path = entries[work_hash(url)].path
            assert path is not None
            assert (instance.root / path).is_file()

    def test_a_session_written_media_description_never_unlocks_the_cap(self, instance):
        # `media-N.md` is the session's description of a media capture, not a
        # media file — `_media_file_count` excludes it and the slot check
        # must too, or the item ends with five media-family files and a
        # downloaded `media-0.png` beside a `media-0.md` about something else.
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True)
        for n in range(MEDIA_MAX_FILES):
            (item_dir / f"aaaaaa-asset-{n}.png").write_bytes(b"asset")
        (item_dir / "media-0.md").write_text("the captured photo, described\n", encoding="utf-8")
        write_item(instance)
        ctx = make_ctx(
            instance,
            FakeDriver(fetch_fn=self.media_fetch([self.IMG1])),
            transport=FakeTransport(
                {self.IMG1: HttpResponse(status=200, content_type="image/png", body=b"png")}
            ),
        )
        run_mod.run(ctx)
        entry = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert entry.status is Status.SKIPPED
        assert entry.reason == f"media cap ({MEDIA_MAX_FILES} files) reached"
        assert not (item_dir / "media-0.png").exists()

    def test_media_entries_are_born_queued_before_the_download(self, instance):
        # Entries exist from birth — a crash mid-download must leave a queued
        # via:media line the next run's redrain path picks up.
        write_item(instance)
        transport = FakeTransport(
            {self.IMG1: HttpResponse(status=200, content_type="image/png", body=b"p")}
        )
        ctx = make_ctx(
            instance, FakeDriver(fetch_fn=self.media_fetch([self.IMG1])), transport=transport
        )
        run_mod.run(ctx)
        audit = [
            json.loads(line)
            for line in instance.ledger_path.read_text().split("\n")
            if line.strip() and json.loads(line)["hash"] == work_hash(self.IMG1)
        ]
        assert [line["status"] for line in audit] == ["queued", "done"]
        assert all(line["job"] == "media" for line in audit)

    def test_media_3xx_is_blocked_never_a_run_crash(self, instance):
        # The totality pin at the media stage: a redirect-loop 302 surfaced
        # here used to raise out of classify_http and abort the whole run.
        write_item(instance)
        loop = HttpResponse(status=302, content_type="text/html", body=b"")
        ctx = make_ctx(
            instance,
            FakeDriver(fetch_fn=self.media_fetch([self.IMG1])),
            transport=FakeTransport({self.IMG1: loop}),
        )
        report = run_mod.run(ctx)  # completes — no crash
        entry = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert entry.status is Status.BLOCKED
        assert entry.reason == "unexpected HTTP 302"
        assert "## Enrich run" in report

    def test_declared_oversize_media_is_refused_without_a_get(self, instance):
        write_item(instance)
        huge_by_declaration = HttpResponse(
            status=200,
            content_type="image/png",
            body=b"",
            content_length=run_mod.MEDIA_MAX_BYTES + 1,
        )
        transport = FakeTransport({self.IMG1: huge_by_declaration})
        ctx = make_ctx(
            instance, FakeDriver(fetch_fn=self.media_fetch([self.IMG1])), transport=transport
        )
        run_mod.run(ctx)
        entry = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert entry.status is Status.SKIPPED
        assert "Content-Length" in (entry.reason or "")
        media_calls = [call for call in transport.calls if call[1] == self.IMG1]
        assert media_calls == [("HEAD", self.IMG1)]  # the body was never fetched

    def og_image_page(self, content: str) -> bytes:
        return (
            f'<html><head><meta property="og:image" content="{content}">'
            "</head><body>page</body></html>"
        ).encode()

    def web_ctx(self, instance, transport):
        web = WebDriver(transport=transport, extract=lambda _html: "extracted body " * 40)
        return make_ctx(instance, FakeDriver(), drivers=[web], transport=transport)

    def test_relative_og_image_resolves_and_downloads(self, instance):
        # The media stage fetches verbatim, so a page-relative og:image used
        # to reach the transport as an unfetchable URL and take the run down.
        hero = "https://example.test/img/hero.png"
        transport = FakeTransport(
            {
                URL: HttpResponse(
                    status=200, content_type="text/html", body=self.og_image_page("/img/hero.png")
                ),
                hero: HttpResponse(status=200, content_type="image/png", body=b"png"),
            }
        )
        write_item(instance)
        ctx = self.web_ctx(instance, transport)
        run_mod.run(ctx)
        entries = ledger.load(instance.ledger_path)
        assert entries[work_hash(URL)].status is Status.DONE
        assert entries[work_hash(hero)].path == f"enrichment/{ITEM}/media-0.png"

    def test_protocol_relative_og_image_takes_the_page_scheme(self, instance):
        hero = "https://cdn.example.test/hero.png"
        transport = FakeTransport(
            {
                URL: HttpResponse(
                    status=200,
                    content_type="text/html",
                    body=self.og_image_page("//cdn.example.test/hero.png"),
                ),
                hero: HttpResponse(status=200, content_type="image/png", body=b"png"),
            }
        )
        write_item(instance)
        run_mod.run(self.web_ctx(instance, transport))
        assert ledger.load(instance.ledger_path)[work_hash(hero)].status is Status.DONE

    def test_unfetchable_media_url_is_charged_to_the_media_unit(self, instance):
        # A host with a space: the transport refuses it as a ValueError, so
        # the old inline download superseded the PARENT's done line with an
        # error and killed every later run. It never reaches a fetch now.
        bad = "https://exa mple.test/a.png"
        write_item(instance)
        transport = FakeTransport({})
        driver = FakeDriver(fetch_fn=self.media_fetch([bad]))
        ctx = make_ctx(instance, driver, transport=transport)
        report = run_mod.run(ctx)
        entries = ledger.load(instance.ledger_path)
        assert entries[work_hash(URL)].status is Status.DONE  # the parent stands
        media = entries[work_hash(bad)]
        assert media.status is Status.MANUAL
        assert media.job is Job.MEDIA
        assert media.parent == work_hash(URL)
        assert "unfetchable media URL" in (media.reason or "")
        assert all(call[1] != bad for call in transport.calls)  # never fetched
        assert bad in report

        # And the next run is clean: the park is terminal, nothing retries.
        run_mod.run(make_ctx(instance, driver, transport=transport))
        assert ledger.load(instance.ledger_path)[work_hash(bad)].status is Status.MANUAL

    @staticmethod
    def _crash_before_the_outcome_line(instance, unit_hash: str) -> None:
        """Drop the unit's done line: its file written, its outcome never recorded."""
        lines = [line for line in instance.ledger_path.read_text().split("\n") if line.strip()]
        assert json.loads(lines[-1])["hash"] == unit_hash
        assert json.loads(lines[-1])["status"] == "done"
        instance.ledger_path.write_text("\n".join(lines[:-1]) + "\n")

    def test_a_redownload_a_crash_cut_short_still_overwrites_its_own_file(self, instance):
        # Requeued, re-downloaded, killed before the outcome line: the live
        # line is the requeue, which carries no path, and the line that
        # named the unit's file is the superseded one — the redrain reads
        # its slot there and lands over the file, never beside it.
        driver = self._jpeg_in_the_slot(instance)
        self._redownload(instance, driver, PNG_BYTES)
        self._crash_before_the_outcome_line(instance, work_hash(self.IMG2))
        transport = FakeTransport(
            {self.IMG2: HttpResponse(status=200, content_type="image/png", body=PNG_BYTES)}
        )
        run_mod.run(make_ctx(instance, driver, transport=transport))
        entry = ledger.load(instance.ledger_path)[work_hash(self.IMG2)]
        assert entry.status is Status.DONE
        assert entry.path == f"enrichment/{ITEM}/media-0.png"
        assert sorted(p.name for p in (instance.enrichment_dir / ITEM).glob("media-*")) == [
            "media-0.png"
        ]

    def test_a_file_no_path_names_is_never_taken_over(self, instance):
        # A first download killed before its outcome line leaves a file no
        # line names — and nothing says whose it is, so the redrain lands
        # beside it. Assuming a slot's file was the unit's own is what let
        # one download sweep away a sibling's landed file.
        write_item(instance)
        transport = FakeTransport(
            {self.IMG1: HttpResponse(status=200, content_type="image/png", body=b"png")}
        )
        driver = FakeDriver(fetch_fn=self.media_fetch([self.IMG1]))
        run_mod.run(make_ctx(instance, driver, transport=transport))
        self._crash_before_the_outcome_line(instance, work_hash(self.IMG1))

        run_mod.run(make_ctx(instance, driver, transport=transport))
        entry = ledger.load(instance.ledger_path)[work_hash(self.IMG1)]
        assert entry.status is Status.DONE
        assert entry.path == f"enrichment/{ITEM}/media-1.png"
        assert sorted(p.name for p in (instance.enrichment_dir / ITEM).glob("media-*")) == [
            "media-0.png",
            "media-1.png",
        ]

    def test_media_does_not_count_toward_the_url_cap(self, instance):
        write_item(instance)
        transport = FakeTransport(
            {self.IMG1: HttpResponse(status=200, content_type="image/png", body=b"p")}
        )

        def fetch(unit):
            media = [self.IMG1] if unit.depth == 0 else []
            return Content(meta={}, body="b" * 400, media=media)

        ctx = make_ctx(instance, FakeDriver(fetch_fn=fetch), transport=transport)
        run_mod.run(ctx)
        run_mod.fetch_urls(ctx, ITEM, ["https://example.test/docs"])
        drain = run_mod._Drain(ctx=ctx)  # noqa: SLF001 — asserting the counting rule directly
        assert drain.fetched_count(ITEM) == 2  # seed + child; media excluded


class TestMediaSlots:
    """A media slot belongs to the unit whose recorded path names it."""

    PAGE = "https://example.test/article"
    HERO = "https://cdn.example.test/hero.webp?v=20260916"
    SHOT = "https://cdn.example.test/shot"  # no extension: detection types it web
    WEBP_BYTES = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 16
    GONE = HttpResponse(status=404, content_type="text/html", body=b"")
    BUSY = HttpResponse(status=503, content_type="text/html", body=b"busy")

    def _page(self, *media: str) -> HttpResponse:
        head = "".join(f'<meta property="og:image" content="{url}">' for url in media)
        body = f"<html><head>{head}</head><body>page</body></html>".encode()
        return HttpResponse(status=200, content_type="text/html", body=body)

    def _transport(self, served: dict[str, HttpResponse] | None = None) -> FakeTransport:
        """The post, the article whose og:image is the hero, both images; ``served`` over them."""
        wayback = "https://archive.org/wayback/available?url="
        responses = {
            URL: self._page(),
            self.PAGE: self._page(self.HERO),
            self.HERO: HttpResponse(status=200, content_type="image/webp", body=self.WEBP_BYTES),
            self.SHOT: HttpResponse(status=200, content_type="image/png", body=PNG_BYTES),
            wayback + urllib.parse.quote(self.SHOT, safe=""): self.GONE,
        }
        responses.update(served or {})
        return FakeTransport(responses)

    def _ctx(self, instance, transport: FakeTransport, *, now=None) -> RunContext:
        web = WebDriver(transport=transport, extract=lambda _html: "extracted body " * 40)
        return make_ctx(instance, FakeDriver(), drivers=[web], transport=transport, now=now)

    def _landed(self, instance) -> dict[str, str | None]:
        entries = ledger.load(instance.ledger_path)
        return {url: entries[work_hash(url)].path for url in (self.HERO, self.SHOT)}

    def _on_disk(self, instance) -> list[str]:
        return sorted(p.name for p in (instance.enrichment_dir / ITEM).glob("media-*"))

    def _both_landed_in_one_batch(self, instance) -> None:
        """The field shape: one ``enrich fetch`` promoting a page and a bare image."""
        write_item(instance)
        ctx = self._ctx(instance, self._transport())
        run_mod.run(ctx)
        run_mod.fetch_urls(ctx, ITEM, [self.PAGE, self.SHOT])

    def test_a_unit_rerouted_to_the_media_stage_never_takes_a_siblings_slot(self, instance):
        # The bare image is admitted before the page's hero is emitted, and
        # joins the media stage only when its body turns out to be a
        # picture. Counted by ledger position, both units came to slot 0,
        # and the second download swept the first one's file away.
        self._both_landed_in_one_batch(instance)
        assert self._landed(instance) == {
            self.HERO: f"enrichment/{ITEM}/media-0.webp",
            self.SHOT: f"enrichment/{ITEM}/media-1.png",
        }
        assert self._on_disk(instance) == ["media-0.webp", "media-1.png"]

    def _shot_joins_a_run_later(self, instance) -> None:
        """The hero lands in the first run; the captured image, busy then, in the second."""
        write_item(instance, urls=[URL, self.SHOT])
        post = self._page(self.HERO)
        run_mod.run(self._ctx(instance, self._transport({URL: post, self.SHOT: self.BUSY})))
        assert ledger.load(instance.ledger_path)[work_hash(self.SHOT)].status is Status.BLOCKED
        run_mod.run(self._ctx(instance, self._transport({URL: post}), now=retry_clock(1)))

    def test_a_unit_that_joins_the_media_stage_a_run_later_takes_a_free_slot(self, instance):
        self._shot_joins_a_run_later(instance)
        assert self._landed(instance) == {
            self.HERO: f"enrichment/{ITEM}/media-0.webp",
            self.SHOT: f"enrichment/{ITEM}/media-1.png",
        }
        assert self._on_disk(instance) == ["media-0.webp", "media-1.png"]

    def test_a_landed_unit_fetched_again_keeps_its_slot(self, instance):
        # The captured image now precedes the hero in the ledger AND is a
        # media unit, so a slot counted by position moved the hero to 1 —
        # over the image's file — the next time it was fetched.
        self._shot_joins_a_run_later(instance)
        later = self._ctx(instance, self._transport(), now=retry_clock(1))
        run_mod.fetch_urls(later, ITEM, [self.HERO])
        assert self._landed(instance) == {
            self.HERO: f"enrichment/{ITEM}/media-0.webp",
            self.SHOT: f"enrichment/{ITEM}/media-1.png",
        }
        assert self._on_disk(instance) == ["media-0.webp", "media-1.png"]

    def test_a_refetch_that_parks_keeps_its_slot_for_the_next_run(self, instance):
        # The blocked line carries no path and the run that drains it loads
        # the ledger afresh: the unit's slot is read off the superseded
        # line that landed its file, still standing in the slot.
        self._both_landed_in_one_batch(instance)
        busy = self._transport({self.HERO: self.BUSY})
        run_mod.fetch_urls(self._ctx(instance, busy), ITEM, [self.HERO])
        assert ledger.load(instance.ledger_path)[work_hash(self.HERO)].status is Status.BLOCKED
        run_mod.run(self._ctx(instance, self._transport(), now=retry_clock(1)))
        assert self._landed(instance) == {
            self.HERO: f"enrichment/{ITEM}/media-0.webp",
            self.SHOT: f"enrichment/{ITEM}/media-1.png",
        }
        assert self._on_disk(instance) == ["media-0.webp", "media-1.png"]

    def test_a_requeued_unit_keeps_its_slot_through_a_compact(self, instance):
        # The health check compacts between a migration seeding its reruns
        # and the drain. The landing line is the unit's only claim on its
        # slot, and with its own file standing there unclaimed, the
        # re-download went to a free slot beside it.
        self._both_landed_in_one_batch(instance)
        hero = ledger.load(instance.ledger_path)[work_hash(self.HERO)]
        requeued = dataclasses.replace(
            hero, status=Status.QUEUED, path=None, title=None, rerun=True, via="migration-13"
        )
        ledger.append(instance.ledger_path, requeued)
        ledger.compact(instance.ledger_path)
        run_mod.run(self._ctx(instance, self._transport()))
        assert self._landed(instance) == {
            self.HERO: f"enrichment/{ITEM}/media-0.webp",
            self.SHOT: f"enrichment/{ITEM}/media-1.png",
        }
        assert self._on_disk(instance) == ["media-0.webp", "media-1.png"]

    def test_a_refetch_leaves_a_slot_another_unit_names(self, instance):
        # What the slot-by-position drain left in the field: both done
        # lines name slot 0, and only the second unit's file survived.
        # Fetching the first again lands it in a free slot rather than
        # beside — or over — the file the other line names.
        self._both_landed_in_one_batch(instance)
        item_dir = instance.enrichment_dir / ITEM
        (item_dir / "media-0.webp").unlink()
        (item_dir / "media-1.png").rename(item_dir / "media-0.png")
        shot = ledger.load(instance.ledger_path)[work_hash(self.SHOT)]
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(
                shot, path=f"enrichment/{ITEM}/media-0.png", at=NOW + datetime.timedelta(seconds=1)
            ),
        )

        run_mod.fetch_urls(self._ctx(instance, self._transport()), ITEM, [self.HERO])
        assert self._landed(instance) == {
            self.HERO: f"enrichment/{ITEM}/media-1.webp",
            self.SHOT: f"enrichment/{ITEM}/media-0.png",
        }
        assert self._on_disk(instance) == ["media-0.png", "media-1.webp"]
        assert (item_dir / "media-0.png").read_bytes() == PNG_BYTES

    def test_a_slot_whose_file_is_gone_is_still_its_units(self, instance):
        # An empty slot is not a free one: a new webp landing in slot 0
        # would take the very name the hero's done line records, and that
        # line would then vouch for bytes it never fetched.
        self._both_landed_in_one_batch(instance)
        (instance.enrichment_dir / ITEM / "media-0.webp").unlink()
        more, poster = "https://example.test/more", "https://cdn.example.test/poster.webp"
        transport = self._transport(
            {
                more: self._page(poster),
                poster: HttpResponse(status=200, content_type="image/webp", body=self.WEBP_BYTES),
            }
        )
        run_mod.fetch_urls(self._ctx(instance, transport), ITEM, [more])
        landed = ledger.load(instance.ledger_path)[work_hash(poster)]
        assert landed.path == f"enrichment/{ITEM}/media-2.webp"
        assert self._on_disk(instance) == ["media-1.png", "media-2.webp"]

    def test_another_items_slots_are_not_this_ones(self, instance):
        other_item, other_post = "2026-08-19-other-11ff22", "https://example.test/other"
        other_image = "https://cdn.example.test/other.webp"
        write_item(instance)
        write_item(instance, other_item, urls=[other_post])
        transport = self._transport(
            {
                URL: self._page(self.HERO),
                other_post: self._page(other_image),
                other_image: HttpResponse(
                    status=200, content_type="image/webp", body=self.WEBP_BYTES
                ),
            }
        )
        run_mod.run(self._ctx(instance, transport))
        assert sorted(
            p.relative_to(instance.enrichment_dir).as_posix()
            for p in instance.enrichment_dir.glob("*/media-*")
        ) == [f"{ITEM}/media-0.webp", f"{other_item}/media-0.webp"]


class TestDuplicateMedia:
    """A download whose bytes the item already holds under another unit lands nothing."""

    SIGNED = "https://docs.example.test/~gitbook/image?url=card.png&sign=e0b43641&sv=2"
    RESIGNED = "https://docs.example.test/~gitbook/image?url=card.png&sign=66c16ad3&sv=3"
    MOVED = "https://assets.example.test/media/card.png"
    OTHER = "https://cdn.example.test/diagram.jpg"
    LATER = "https://cdn.example.test/later.png"

    @staticmethod
    def _page(*media: str) -> HttpResponse:
        head = "".join(f'<meta property="og:image" content="{url}">' for url in media)
        body = f"<html><head>{head}</head><body>page</body></html>".encode()
        return HttpResponse(status=200, content_type="text/html", body=body)

    @staticmethod
    def _image(body: bytes) -> HttpResponse:
        return HttpResponse(status=200, content_type="image/png", body=body)

    @staticmethod
    def _ctx(instance, served: dict[str, HttpResponse], day: datetime.date = TODAY) -> RunContext:
        transport = FakeTransport(served)
        web = WebDriver(transport=transport, extract=lambda _html: "extracted body " * 40)
        at = datetime.datetime.combine(day, datetime.time(8), tzinfo=datetime.UTC)
        return make_ctx(
            instance,
            FakeDriver(),
            drivers=[web],
            transport=transport,
            today=lambda: day,
            now=lambda: at,
        )

    @staticmethod
    def _on_disk(instance) -> list[str]:
        return sorted(p.name for p in (instance.enrichment_dir / ITEM).glob("media-*"))

    @staticmethod
    def _requeue(instance, url: str) -> None:
        """What a migration's rerun seed does: the landed unit queued again."""
        landed = ledger.load(instance.ledger_path)[work_hash(url)]
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(
                landed, status=Status.QUEUED, path=None, title=None, rerun=True, via="migration-18"
            ),
        )

    def _reread_after_the_cdn_resigned(self, instance, body: bytes) -> LedgerEntry:
        """The page lands its card, then a rerun finds it behind a new signature."""
        write_item(instance)
        run_mod.run(
            self._ctx(instance, {URL: self._page(self.SIGNED), self.SIGNED: self._image(PNG_BYTES)})
        )
        self._requeue(instance, URL)
        run_mod.run(
            self._ctx(instance, {URL: self._page(self.RESIGNED), self.RESIGNED: self._image(body)})
        )
        return ledger.load(instance.ledger_path)[work_hash(self.RESIGNED)]

    def test_a_rerun_whose_image_was_resigned_lands_no_copy(self, instance):
        resigned = self._reread_after_the_cdn_resigned(instance, PNG_BYTES)
        assert resigned.status is Status.SKIPPED
        assert resigned.reason == "byte-identical to media-0.png, which the item already holds"
        assert resigned.path is None
        assert self._on_disk(instance) == ["media-0.png"]

    def test_two_urls_serving_one_picture_land_it_once(self, instance):
        # An og:image and a twitter:image naming one picture under two URLs.
        write_item(instance)
        ctx = make_ctx(
            instance,
            FakeDriver(
                fetch_fn=lambda _unit: Content(
                    meta={}, body="b" * 400, media=[self.SIGNED, self.MOVED]
                )
            ),
            transport=FakeTransport(
                {self.SIGNED: self._image(PNG_BYTES), self.MOVED: self._image(PNG_BYTES)}
            ),
        )
        run_mod.run(ctx)
        assert entry_for(ctx, self.MOVED).reason == (
            "byte-identical to media-0.png, which the item already holds"
        )
        assert self._on_disk(instance) == ["media-0.png"]

    def test_the_skipped_copy_owes_no_description(self, instance):
        self._reread_after_the_cdn_resigned(instance, PNG_BYTES)
        description = instance.enrichment_dir / ITEM / "media-0.md"
        description.write_text("Describes `media-0.png`\n\nthe docs card\n", encoding="utf-8")
        assert run_mod.items_owing_descriptions(instance) == []

    @pytest.mark.parametrize(
        "body",
        [PNG_BYTES + b"a new image", PNG_BYTES[:-1] + b"?"],
        ids=["another-size", "same-size"],
    )
    def test_a_rerun_whose_image_changed_lands_it_beside_the_first(self, instance, body):
        resigned = self._reread_after_the_cdn_resigned(instance, body)
        assert resigned.status is Status.DONE
        assert resigned.path == f"enrichment/{ITEM}/media-1.png"
        assert (instance.root / resigned.path).read_bytes() == body
        assert self._on_disk(instance) == ["media-0.png", "media-1.png"]

    def test_a_redownload_of_its_own_bytes_still_overwrites_in_place(self, instance):
        # The unit's own file is never a sibling: compared with it, every
        # unchanged re-download would close as a copy of itself.
        write_item(instance)
        served = {URL: self._page(self.SIGNED), self.SIGNED: self._image(PNG_BYTES)}
        run_mod.run(self._ctx(instance, served))
        run_mod.fetch_urls(self._ctx(instance, served), ITEM, [self.SIGNED])
        landed = ledger.load(instance.ledger_path)[work_hash(self.SIGNED)]
        assert landed.status is Status.DONE
        assert landed.path == f"enrichment/{ITEM}/media-0.png"
        assert self._on_disk(instance) == ["media-0.png"]

    def _two_landed(self, instance) -> dict[str, HttpResponse]:
        """The card in slot 0 and another page's diagram in slot 1, the diagram described."""
        more = "https://example.test/more"
        write_item(instance, urls=[URL, more])
        served = {
            URL: self._page(self.SIGNED),
            more: self._page(self.OTHER),
            self.SIGNED: self._image(PNG_BYTES),
            self.OTHER: self._image(JPEG_BYTES),
        }
        run_mod.run(self._ctx(instance, served))
        assert self._on_disk(instance) == ["media-0.png", "media-1.jpg"]
        (instance.enrichment_dir / ITEM / "media-1.md").write_text(
            "Describes `media-1.jpg`\n\na diagram\n", encoding="utf-8"
        )
        return served

    def test_earlier_bytes_of_another_picture_stay_with_their_reading(self, instance):
        # The URL now serves the card another unit holds, and the diagram it
        # landed before is kept as the rerun guard keeps a stored copy.
        served = self._two_landed(instance)
        served[self.OTHER] = self._image(PNG_BYTES)
        report = run_mod.fetch_urls(self._ctx(instance, served), ITEM, [self.OTHER])
        other = ledger.load(instance.ledger_path)[work_hash(self.OTHER)]
        assert other.status is Status.DONE
        assert other.path == f"enrichment/{ITEM}/media-1.jpg"
        item_dir = instance.enrichment_dir / ITEM
        assert self._on_disk(instance) == ["media-0.png", "media-1.jpg", "media-1.md"]
        assert (item_dir / "media-1.jpg").read_bytes() == JPEG_BYTES
        assert (item_dir / "media-1.md").read_text() == "Describes `media-1.jpg`\n\na diagram\n"
        assert f"kept enrichment/{ITEM}/media-1.jpg for {self.OTHER}" in report
        assert "### Already stored — 1 unit" in report

    def test_a_kept_earlier_picture_is_no_newer_than_the_items_digest(self, instance):
        # Nothing landed: the keep carries the day the diagram did, so a
        # digest written since still covers the item.
        served = self._two_landed(instance)
        digest_item(self._ctx(instance, served))
        served[self.OTHER] = self._image(PNG_BYTES)
        run_mod.fetch_urls(self._ctx(instance, served, LATER), ITEM, [self.OTHER])
        other = ledger.load(instance.ledger_path)[work_hash(self.OTHER)]
        assert (other.status, other.date) == (Status.DONE, TODAY)
        assert run_mod.digest_orphans(instance) == []
        status = run_mod.status_report(self._ctx(instance, served, LATER))
        assert "Digest these" not in status

    @pytest.mark.parametrize(
        ("closed", "rerun"), [(False, True), (True, False)], ids=["rerun", "fresh-retry"]
    )
    def test_a_kept_earlier_picture_is_kept_however_the_fetch_was_queued(
        self, instance, closed, rerun
    ):
        # Closed dead since it landed, the unit's fetch is queued as a fresh
        # retry, not a rerun; its landing still names its own slot's file.
        served = self._two_landed(instance)
        if closed:
            landed = ledger.load(instance.ledger_path)[work_hash(self.OTHER)]
            gone = dataclasses.replace(landed, status=Status.DEAD, path=None, reason="HTTP 404")
            ledger.append(instance.ledger_path, gone)
        served[self.OTHER] = self._image(PNG_BYTES)
        run_mod.fetch_urls(self._ctx(instance, served, LATER), ITEM, [self.OTHER])
        other = ledger.load(instance.ledger_path)[work_hash(self.OTHER)]
        assert (other.status, other.path, other.date, other.rerun) == (
            Status.DONE,
            f"enrichment/{ITEM}/media-1.jpg",
            TODAY,
            rerun,
        )
        assert self._on_disk(instance) == ["media-0.png", "media-1.jpg", "media-1.md"]

    def _landed_before_the_fix(self, instance, *landings: tuple[str, str, bytes]) -> None:
        """Done media lines an older engine wrote, each over the file it names."""
        write_item(instance)
        run_mod.run(self._ctx(instance, {URL: self._page()}))
        for url, name, body in landings:
            ledger.append(
                instance.ledger_path,
                LedgerEntry(
                    hash=work_hash(url),
                    url=url,
                    item=ITEM,
                    kind=Kind.WEB,
                    status=Status.DONE,
                    engine="0.2.0",
                    date=TODAY,
                    job=Job.MEDIA,
                    parent=work_hash(URL),
                    depth=1,
                    path=f"enrichment/{ITEM}/{name}",
                ),
            )
            (instance.enrichment_dir / ITEM / name).write_bytes(body)

    def _pair_fetched_again(
        self, instance, url: str, *, described: tuple[str, ...] = ("media-0.md", "media-1.md")
    ) -> str:
        """A pair of one picture an engine before the fix landed; one unit fetched again."""
        self._landed_before_the_fix(
            instance,
            (self.SIGNED, "media-0.png", PNG_BYTES),
            (self.OTHER, "media-1.png", PNG_BYTES),
        )
        item_dir = instance.enrichment_dir / ITEM
        for name in described:
            (item_dir / name).write_text(
                f"Describes `{name.replace('.md', '.png')}`\n\nthe docs card, {name}\n",
                encoding="utf-8",
            )
        served = {URL: self._page(), url: self._image(PNG_BYTES)}
        return run_mod.fetch_urls(self._ctx(instance, served), ITEM, [url])

    @pytest.mark.parametrize(
        "described",
        [("media-0.md", "media-1.md"), ("media-1.md",), ("media-0.md",), ()],
        ids=["both", "copy-only", "original-only", "neither"],
    )
    @pytest.mark.parametrize("fetched", ["copy", "original"])
    def test_a_landed_file_of_a_duplicate_pair_stays_with_its_reading(
        self, instance, described, fetched
    ):
        # Giving either file up for the other deleted a picture and the
        # reading written of it: the original too, where it was fetched again.
        url = self.OTHER if fetched == "copy" else self.SIGNED
        own = "media-1.png" if fetched == "copy" else "media-0.png"
        report = self._pair_fetched_again(instance, url, described=described)
        item_dir = instance.enrichment_dir / ITEM
        assert self._on_disk(instance) == sorted(["media-0.png", "media-1.png", *described])
        for name in described:
            assert (item_dir / name).read_text() == (
                f"Describes `{name.replace('.md', '.png')}`\n\nthe docs card, {name}\n"
            )
        unit = ledger.load(instance.ledger_path)[work_hash(url)]
        assert (unit.status, unit.path, unit.date) == (
            Status.DONE,
            f"enrichment/{ITEM}/{own}",
            TODAY,
        )
        assert f"kept enrichment/{ITEM}/{own} for {url}: it holds the same bytes as" in report

    def test_a_kept_copy_takes_no_page_from_the_item(self, instance):
        # Nothing landed and nothing left: a digest written before still covers the item.
        self._landed_before_the_fix(
            instance,
            (self.SIGNED, "media-0.png", PNG_BYTES),
            (self.OTHER, "media-1.png", PNG_BYTES),
        )
        digest_item(self._ctx(instance, {}))
        served = {URL: self._page(), self.OTHER: self._image(PNG_BYTES)}
        run_mod.fetch_urls(self._ctx(instance, served, LATER), ITEM, [self.OTHER])
        other = ledger.load(instance.ledger_path)[work_hash(self.OTHER)]
        assert (other.status, other.rerun) == (Status.DONE, True)
        assert run_mod.digest_orphans(instance) == []

    def test_one_run_over_a_pair_loses_no_picture(self, instance):
        # The original serves the card both files hold; the copy's URL now
        # serves another picture. Given up for the copy, the original left,
        # and the copy's re-download then overwrote the last file holding it.
        self._landed_before_the_fix(
            instance,
            (self.SIGNED, "media-0.png", PNG_BYTES),
            (self.OTHER, "media-1.png", PNG_BYTES),
        )
        (instance.enrichment_dir / ITEM / "media-0.md").write_text(
            "Describes `media-0.png`\n\nthe docs card\n", encoding="utf-8"
        )
        new_picture = PNG_BYTES + b"a new picture"
        served = {
            URL: self._page(),
            self.SIGNED: self._image(PNG_BYTES),
            self.OTHER: self._image(new_picture),
        }
        run_mod.fetch_urls(self._ctx(instance, served), ITEM, [self.SIGNED, self.OTHER])
        item_dir = instance.enrichment_dir / ITEM
        assert (item_dir / "media-0.png").read_bytes() == PNG_BYTES
        assert (item_dir / "media-0.md").read_text() == "Describes `media-0.png`\n\nthe docs card\n"
        assert (item_dir / "media-1.png").read_bytes() == new_picture

    def test_an_own_slot_whose_file_is_gone_has_nothing_to_settle(self, instance):
        self._landed_before_the_fix(
            instance,
            (self.SIGNED, "media-0.png", PNG_BYTES),
            (self.OTHER, "media-1.png", PNG_BYTES),
        )
        (instance.enrichment_dir / ITEM / "media-1.png").unlink()
        served = {URL: self._page(), self.OTHER: self._image(PNG_BYTES)}
        run_mod.fetch_urls(self._ctx(instance, served), ITEM, [self.OTHER])
        other = ledger.load(instance.ledger_path)[work_hash(self.OTHER)]
        assert other.status is Status.SKIPPED
        assert other.reason == "byte-identical to media-0.png, which the item already holds"
        assert self._on_disk(instance) == ["media-0.png"]

    def test_a_retired_units_landing_reserves_no_slot(self, instance):
        # Retired and its file gone, the unit holds nothing — as it would
        # after the next compact drops the line that landed it.
        served = self._two_landed(instance)
        other = ledger.load(instance.ledger_path)[work_hash(self.OTHER)]
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(other, status=Status.SKIPPED, path=None, reason="retired"),
        )
        (instance.enrichment_dir / ITEM / "media-1.jpg").unlink()
        served[self.LATER] = self._image(PNG_BYTES + b"later")
        run_mod.fetch_urls(self._ctx(instance, served), ITEM, [self.LATER])
        later = ledger.load(instance.ledger_path)[work_hash(self.LATER)]
        assert later.path == f"enrichment/{ITEM}/media-1.png"

    def test_a_copy_never_drops_the_sibling_file_its_own_path_names(self, instance):
        # Damage the slot-by-position drain left: two done lines naming one
        # file, which holds the second unit's bytes. The first, fetched
        # again and serving those bytes, gave its slot up to the sibling —
        # the file under its recorded name is the sibling's, and stays.
        self._landed_before_the_fix(
            instance,
            (self.SIGNED, "media-0.png", PNG_BYTES),
            (self.OTHER, "media-0.png", PNG_BYTES),
        )
        served = {URL: self._page(), self.SIGNED: self._image(PNG_BYTES)}
        run_mod.fetch_urls(self._ctx(instance, served), ITEM, [self.SIGNED])
        signed = ledger.load(instance.ledger_path)[work_hash(self.SIGNED)]
        assert signed.status is Status.SKIPPED
        assert (instance.enrichment_dir / ITEM / "media-0.png").read_bytes() == PNG_BYTES


class TestFetchedCountStaysARecount:
    """The maintained count answers exactly what a full recount would.

    The cap check reads a per-item table kept beside the entries instead of
    recounting the ledger per admission; this pins the table to the recount
    it replaced, across every way the drain's state moves — admissions,
    cap fires, --force past the bound, outcomes that give budget back,
    media lines that never spend it, and ownership re-resolving under a
    rename.
    """

    def _recount(self, drain, item_id):
        # Today's rule, spelled independently of the maintained table.
        return sum(
            1
            for entry in drain.entries.values()
            if drain.owner_of(entry) == item_id
            and entry.job is None
            and entry.status is not Status.SKIPPED
        )

    def _agrees(self, drain, *item_ids):
        for item_id in item_ids:
            assert drain.fetched_count(item_id) == self._recount(drain, item_id)

    def test_agreement_across_admissions_force_outcomes_and_renames(self, instance):
        urls = [f"https://example.test/p{n}" for n in range(MAX_URLS_PER_ITEM)]
        write_item(instance, urls=urls)
        drain = run_mod._Drain(ctx=make_ctx(instance, FakeDriver()))  # noqa: SLF001 — the table under test is drain state
        drain.seed_from_corpus()
        self._agrees(drain, ITEM)

        # A promotion refused at the cap writes only a skipped marker.
        parent = drain.entries[work_hash(urls[0])]
        extra = "https://example.test/extra"
        refused = drain.admit(ITEM, extra, via="harvest", parent=parent)
        assert refused.cap is Cap.URL_REQUESTED
        self._agrees(drain, ITEM)

        # --force admits past the bound: the waived fire plus a queued line.
        forced = drain.admit(ITEM, extra, via="harvest", parent=parent, force=True)
        assert forced.entry is not None
        self._agrees(drain, ITEM)

        # A skip landing on an admitted unit gives its budget back...
        drain.record_outcome(
            drain.entries[work_hash(urls[1])], status=Status.SKIPPED, reason="thin-extraction"
        )
        self._agrees(drain, ITEM)

        # ...and a media line never spent any.
        drain.record(
            LedgerEntry(
                hash=work_hash("https://cdn.example.test/m.png"),
                url="https://cdn.example.test/m.png",
                item=ITEM,
                kind=Kind.WEB,
                status=Status.QUEUED,
                engine="seed",
                date=datetime.date.min,
                job=Job.MEDIA,
                parent=parent.hash,
                depth=1,
            )
        )
        self._agrees(drain, ITEM)

        # A rename re-attributes every unit: the counts must follow the
        # corpus's new answer, not the stored strings.
        renamed = "2026-08-19-renamed-55ad7b"
        write_item(instance, renamed, urls=[*urls, extra])
        (instance.corpus_dir / "2026" / f"{ITEM}.md").unlink()
        drain.resolve_owners()
        self._agrees(drain, ITEM, renamed)
        assert drain.fetched_count(renamed) == self._recount(drain, renamed) > 0


class TestExtractAssets:
    def asset_fetch(self, assets):
        def fetch(_unit):
            return Content(meta={}, body="b" * 400, assets=list(assets))

        return fetch

    def test_assets_do_not_count_toward_the_url_cap(self, instance):
        # The 12-URL cap bounds fetched PAGES; asset entries are byte-writes
        # of embedded images — a document rich in assets must not spend the
        # item's URL budget.
        write_item(instance)
        assets = [Asset(data=b"png", suggested_ext="png"), Asset(data=b"jpg", suggested_ext="jpg")]
        ctx = make_ctx(instance, FakeDriver(fetch_fn=self.asset_fetch(assets)))
        run_mod.run(ctx)
        drain = run_mod._Drain(ctx=ctx)  # noqa: SLF001 — asserting the counting rule directly
        assert drain.fetched_count(ITEM) == 1  # the page alone; both assets excluded
        ledgered = ledger.load(ctx.instance.ledger_path)
        assert sum(1 for e in ledgered.values() if e.job is Job.ASSET) == 2

    def test_assets_write_under_media_caps_ledgered_extract_asset(self, instance):
        write_item(instance)
        assets = [
            Asset(data=b"png-bytes", suggested_ext="png"),
            Asset(data=b"jpg-bytes", suggested_ext="jpg"),
        ]
        ctx = make_ctx(instance, FakeDriver(fetch_fn=self.asset_fetch(assets)))
        run_mod.run(ctx)
        entries = ledger.load(instance.ledger_path)
        parent_hash = work_hash(URL)
        rows = sorted((e for e in entries.values() if e.job is Job.ASSET), key=lambda e: e.url)
        assert len(rows) == 2
        first = rows[0]
        assert first.status is Status.DONE
        assert first.parent == parent_hash
        assert first.kind is Kind.WEB  # the parent's kind
        assert first.url == f"enrichment/{ITEM}/{parent_hash[:6]}-asset-0.png"
        assert first.path == first.url
        assert (instance.root / first.path).read_bytes() == b"png-bytes"

    def test_oversize_asset_is_skipped_with_reason(self, instance):
        write_item(instance)
        huge = Asset(data=b"x" * (run_mod.MEDIA_MAX_BYTES + 1), suggested_ext="png")
        ctx = make_ctx(instance, FakeDriver(fetch_fn=self.asset_fetch([huge])))
        run_mod.run(ctx)
        row = next(e for e in ledger.load(instance.ledger_path).values() if e.job is Job.ASSET)
        assert row.status is Status.SKIPPED
        assert "10MB" in (row.reason or "")
        assert not (instance.root / row.url).exists()

    def test_the_four_file_cap_is_shared_with_the_media_stage(self, instance):
        write_item(instance)
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True)
        for n in range(3):
            (item_dir / f"media-{n}.png").write_bytes(b"m")  # three media downloads already
        assets = [Asset(data=b"a", suggested_ext="png"), Asset(data=b"b", suggested_ext="png")]
        ctx = make_ctx(instance, FakeDriver(fetch_fn=self.asset_fetch(assets)))
        run_mod.run(ctx)
        rows = sorted(
            (e for e in ledger.load(instance.ledger_path).values() if e.job is Job.ASSET),
            key=lambda e: e.url,
        )
        assert [row.status for row in rows] == [Status.DONE, Status.SKIPPED]
        assert "media cap" in (rows[1].reason or "")

    def test_asset_reruns_overwrite_never_duplicate_or_respam_the_ledger(self, instance):
        write_item(instance)
        assets = [Asset(data=b"png-bytes", suggested_ext="png")]
        ctx = make_ctx(instance, FakeDriver(fetch_fn=self.asset_fetch(assets)))
        run_mod.run(ctx)
        entry = entry_for(ctx)
        requeued = dataclasses.replace(
            entry, status=Status.QUEUED, path=None, title=None, rerun=True, via="migration-2"
        )
        ledger.append(instance.ledger_path, requeued)
        run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=self.asset_fetch(assets))))
        item_dir = instance.enrichment_dir / ITEM
        asset_files = sorted(p.name for p in item_dir.glob("*-asset-*"))
        assert asset_files == [f"{work_hash(URL)[:6]}-asset-0.png"]  # overwrite, no duplicate
        audit = [
            json.loads(line)
            for line in instance.ledger_path.read_text().split("\n")
            if line.strip() and json.loads(line).get("job") == "asset"
        ]
        assert len(audit) == 1  # the unchanged rerun added no audit line


class TestIsDrainable:
    def base_entry(self, **overrides):
        base = LedgerEntry(
            hash="73bd784849",
            url=URL,
            item=ITEM,
            kind=Kind.WEB,
            status=Status.QUEUED,
            engine="0.2.0",
            date=TODAY,
        )
        return dataclasses.replace(base, **overrides)

    def ctx(self, instance, provider=None):
        return make_ctx(instance, FakeDriver(), provider_available=provider or no_providers)

    @pytest.mark.parametrize("status", list(Status))
    def test_total_over_every_status(self, instance, status):
        # Exhaustiveness: a valid entry of EVERY status gets a bool, no crash.
        overrides = {
            Status.WAITING: {"needs": Need.TRANSCRIBE},
            Status.BLOCKED: {"attempts": 1},
            Status.ERROR: {"error": "boom"},
            Status.MANUAL: {"reason": "r"},
            Status.SKIPPED: {"reason": "r"},
            Status.DONE: {},
            Status.DEAD: {},
            Status.QUEUED: {},
        }[status]
        entry = self.base_entry(status=status, **overrides)
        assert is_drainable(entry, self.ctx(instance)) in (True, False)

    def test_semantics_table(self, instance, flippable_provider):
        ctx = self.ctx(instance, flippable_provider)
        assert is_drainable(self.base_entry(), ctx) is True
        assert is_drainable(self.base_entry(status=Status.DONE), ctx) is False
        assert is_drainable(self.base_entry(status=Status.DEAD), ctx) is False
        assert is_drainable(self.base_entry(status=Status.SKIPPED, reason="r"), ctx) is False
        assert is_drainable(self.base_entry(status=Status.MANUAL, reason="r"), ctx) is False
        last = MAX_BLOCKED_ATTEMPTS - 1
        assert is_drainable(self.base_entry(status=Status.BLOCKED, attempts=last), ctx) is True
        spent = MAX_BLOCKED_ATTEMPTS
        assert is_drainable(self.base_entry(status=Status.BLOCKED, attempts=spent), ctx) is False
        waiting = self.base_entry(status=Status.WAITING, needs=Need.TRANSCRIBE)
        assert is_drainable(waiting, ctx) is False
        flippable_provider.ok = True
        assert is_drainable(waiting, ctx) is True
        error = self.base_entry(status=Status.ERROR, error="boom", engine="0.2.0")
        assert is_drainable(error, ctx) is False  # ctx runs 0.2.0 — same engine
        newer = make_ctx(instance, FakeDriver(), engine_version="0.3.0")
        assert is_drainable(error, newer) is True

    def test_unparseable_stored_engine_is_drainable_once_not_a_crash(self, instance):
        # A hand-healed line with a garbage engine value must not crash
        # queue-building; the retry re-stamps a valid engine and heals it.
        relic = self.base_entry(status=Status.ERROR, error="boom", engine="hand-healed")
        assert is_drainable(relic, self.ctx(instance)) is True

    def blocked(self, attempts: int, at: datetime.datetime | None) -> LedgerEntry:
        return self.base_entry(status=Status.BLOCKED, attempts=attempts, at=at)

    @pytest.mark.parametrize(
        ("attempts", "wait", "grace"),
        [
            (1, datetime.timedelta(hours=1), datetime.timedelta(minutes=30)),
            (2, datetime.timedelta(hours=2), datetime.timedelta(minutes=30)),
            (3, datetime.timedelta(hours=4), datetime.timedelta(minutes=30)),
            (4, datetime.timedelta(hours=8), datetime.timedelta(minutes=48)),
            (5, datetime.timedelta(hours=16), datetime.timedelta(minutes=96)),
            (6, datetime.timedelta(hours=24), datetime.timedelta(minutes=144)),
            (7, datetime.timedelta(hours=24), datetime.timedelta(minutes=144)),
        ],
    )
    def test_blocked_is_due_once_its_backoff_less_its_grace_has_run_out(
        self, instance, attempts, wait, grace
    ):
        # The grace is a tenth of the wait, never under half an hour.
        ctx = self.ctx(instance)
        failed_at = NOW - (wait - grace)
        assert is_drainable(self.blocked(attempts, failed_at), ctx) is True
        a_moment_later = failed_at + datetime.timedelta(microseconds=1)
        assert is_drainable(self.blocked(attempts, a_moment_later), ctx) is False

    def test_a_precomputed_instant_judges_the_backoff_instead_of_the_clock(self, instance):
        ctx = self.ctx(instance)
        held = self.blocked(1, NOW)
        assert is_drainable(held, ctx) is False
        assert is_drainable(held, ctx, now=FIRST_DUE) is True

    def test_a_blocked_line_written_before_at_existed_is_due_now(self, instance):
        assert is_drainable(self.blocked(1, None), self.ctx(instance)) is True

    def test_a_blocked_line_from_a_clock_set_forward_is_due_now(self, instance):
        # Waiting on a clock that ran days ahead would hold the unit for days.
        ctx = self.ctx(instance)
        allowance = ledger.FUTURE_SKEW_ALLOWANCE
        assert is_drainable(self.blocked(1, NOW + allowance), ctx) is False
        skewed = NOW + allowance + datetime.timedelta(microseconds=1)
        assert is_drainable(self.blocked(1, skewed), ctx) is True

    def test_no_wait_outlasts_the_attempt_cap(self, instance):
        ctx = self.ctx(instance)
        long_ago = NOW - datetime.timedelta(days=30)
        assert is_drainable(self.blocked(MAX_BLOCKED_ATTEMPTS - 1, long_ago), ctx) is True
        assert is_drainable(self.blocked(MAX_BLOCKED_ATTEMPTS, long_ago), ctx) is False


class TestBlockedBackoff:
    """A blocked unit waits out a backoff after each failure before its next try.

    Scheduled runs can be hourly: retried on every one, a rate-limited source
    was met again mid-throttle and spent every attempt within a few hours.
    """

    REFUSED = Refused(evidence="HTTP 429")

    def recovering(self) -> FakeDriver:
        """Refused once, then served."""
        outcomes = iter([self.REFUSED, Content(meta={"title": "t"}, body="body " * 60)])
        return FakeDriver(fetch_fn=lambda _unit: next(outcomes))

    def test_eight_attempts_waiting_an_hour_and_doubling_to_a_day(self):
        assert MAX_BLOCKED_ATTEMPTS == 8
        hours = (1, 2, 4, 8, 16, 24, 24)
        assert tuple(datetime.timedelta(hours=h) for h in hours) == BLOCKED_BACKOFF

    def test_the_cap_holds_a_unit_out_of_tries_not_its_backoff(self):
        last = self.line(URL, status=Status.BLOCKED, attempts=MAX_BLOCKED_ATTEMPTS - 1, at=NOW)
        assert _blocked_next_try(last, NOW) == NOW + datetime.timedelta(hours=21, minutes=36)
        spent = dataclasses.replace(last, attempts=MAX_BLOCKED_ATTEMPTS)
        assert _blocked_next_try(spent, NOW) is None

    def test_a_run_passes_a_unit_its_backoff_holds_and_takes_it_once_due(self, instance):
        write_item(instance)
        driver = self.recovering()
        run_mod.run(make_ctx(instance, driver))
        early = FIRST_DUE - datetime.timedelta(seconds=1)
        report = run_mod.run(make_ctx(instance, driver, now=lambda: early))
        assert "Nothing to report from this run" in report
        assert len(driver.fetched) == 1
        held = entry_for(make_ctx(instance, driver))
        assert (held.status, held.attempts) == (Status.BLOCKED, 1)
        # Held back is still owed: the item stays out of digest.
        assert corpus.read_item(instance.corpus_dir / "2026" / f"{ITEM}.md").status == "raw"

        run_mod.run(make_ctx(instance, driver, now=retry_clock(1)))
        assert len(driver.fetched) == 2
        assert entry_for(make_ctx(instance, driver)).status is Status.DONE

    def test_the_run_report_says_when_the_next_try_falls_due(self, instance):
        write_item(instance)
        report = run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=lambda _unit: self.REFUSED)))
        assert (
            f"- **{ITEM}** · `blocked` · attempt 1 of {MAX_BLOCKED_ATTEMPTS} · "
            "next try after 2026-08-20 10:01 UTC"
        ) in report

    def test_the_standing_view_drops_the_next_try_once_it_is_due(self, instance):
        write_item(instance)
        driver = FakeDriver(fetch_fn=lambda _unit: self.REFUSED)
        run_mod.run(make_ctx(instance, driver))
        held = run_mod.status_report(make_ctx(instance, driver))
        assert "next try after 2026-08-20 10:01 UTC" in held
        due = run_mod.status_report(make_ctx(instance, driver, now=retry_clock(1)))
        assert f"attempt 1 of {MAX_BLOCKED_ATTEMPTS}" in due
        assert "next try" not in due

    def test_the_next_try_is_named_in_utc_whatever_offset_the_line_carries(self, instance):
        write_item(instance)
        east = datetime.timezone(datetime.timedelta(hours=2))
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=ITEM,
                kind=Kind.WEB,
                status=Status.BLOCKED,
                attempts=1,
                engine="0.2.0",
                date=TODAY,
                at=NOW.astimezone(east),
                reason="HTTP 429",
            ),
        )
        report = run_mod.status_report(make_ctx(instance, FakeDriver()))
        assert "next try after 2026-08-20 10:01 UTC" in report

    def line(self, url: str, **fields) -> LedgerEntry:
        return LedgerEntry(
            hash=work_hash(url),
            url=url,
            item=ITEM,
            kind=Kind.WEB,
            engine="0.2.0",
            date=TODAY,
            **fields,
        )

    def test_triage_holds_only_blocked_units_a_backoff_holds(self, instance):
        legacy = self.line("https://example.test/legacy", status=Status.BLOCKED, attempts=1)
        due = self.line(
            "https://example.test/due",
            status=Status.BLOCKED,
            attempts=1,
            at=NOW - (FIRST_DUE - NOW),
        )
        queued = self.line("https://example.test/queued", status=Status.QUEUED, at=NOW)
        spent = self.line(
            "https://example.test/spent",
            status=Status.BLOCKED,
            attempts=MAX_BLOCKED_ATTEMPTS,
            at=NOW,
        )
        held = self.line("https://example.test/held", status=Status.BLOCKED, attempts=1, at=NOW)
        ctx = make_ctx(instance, FakeDriver())
        drainable, waits = _triage([legacy, due, queued, spent, held], ctx, NOW)
        assert drainable == [legacy, due, queued]
        assert waits == [FIRST_DUE]

    @pytest.mark.parametrize(
        ("offset", "taken"),
        [(-datetime.timedelta(microseconds=1), False), (datetime.timedelta(0), True)],
    )
    def test_triage_names_a_unit_held_or_takes_it_never_both(self, instance, offset, taken):
        unit = self.line(URL, status=Status.BLOCKED, attempts=1, at=NOW)
        ctx = make_ctx(instance, FakeDriver())
        expected = ([unit], []) if taken else ([], [FIRST_DUE])
        assert _triage([unit], ctx, FIRST_DUE + offset) == expected

    def test_triage_judges_at_the_instant_it_is_handed(self, instance):
        due = self.line(URL, status=Status.BLOCKED, attempts=1, at=NOW - (FIRST_DUE - NOW))
        earlier = make_ctx(instance, FakeDriver(), now=lambda: NOW - datetime.timedelta(hours=1))
        assert _triage([due], earlier, NOW) == ([due], [])

    def blocked_media(self, at: datetime.datetime) -> LedgerEntry:
        return self.line(
            "https://cdn.example.test/a.png",
            status=Status.BLOCKED,
            attempts=1,
            at=at,
            job=Job.MEDIA,
            parent=work_hash(URL),
            depth=1,
            reason="HTTP 503",
        )

    def test_a_resting_media_unit_is_never_held_by_its_backoff(self, instance):
        # Nothing fetches it until media is turned back on: every run defers it
        # and says why, so a wait holding it took it off the report until the
        # wait lapsed, and naming when it fell due promised a fetch.
        media = self.blocked_media(NOW)
        none = Config(media_fetch=MediaFetch.NONE)
        assert _triage([media], make_ctx(instance, FakeDriver(), config=none), NOW) == (
            [media],
            [],
        )
        assert _triage([media], make_ctx(instance, FakeDriver()), NOW) == ([], [FIRST_DUE])

    def test_a_run_inside_a_resting_units_wait_still_says_media_is_off(self, instance):
        write_item(instance)
        ledger.append(instance.ledger_path, self.blocked_media(NOW))
        inside_the_wait = FIRST_DUE - datetime.timedelta(minutes=10)
        report = run_mod.run(
            make_ctx(
                instance,
                FakeDriver(),
                config=Config(media_fetch=MediaFetch.NONE),
                now=lambda: inside_the_wait,
            )
        )
        assert "media_fetch is `none`" in report
        assert "backoff" not in report
        resting = ledger.load(instance.ledger_path)[work_hash("https://cdn.example.test/a.png")]
        assert (resting.status, resting.attempts) == (Status.BLOCKED, 1)

    def test_no_note_when_nothing_is_held(self):
        assert _backoff_note([]) is None

    def test_one_held_unit_is_named_with_when_it_falls_due(self):
        assert _backoff_note([FIRST_DUE]) == (
            "1 blocked unit waits out its backoff — it falls due 2026-08-20 10:01 UTC"
        )

    def test_held_units_are_counted_and_the_earliest_named(self):
        later = datetime.timedelta(hours=3)
        assert _backoff_note([FIRST_DUE + later, FIRST_DUE, FIRST_DUE + 2 * later]) == (
            "3 blocked units wait out their backoff — the next falls due 2026-08-20 10:01 UTC"
        )

    def test_a_report_rounds_an_instant_up_to_the_minute(self):
        # It names the instant a try happens after: a unit due at 10:15:15 is
        # still refused at 10:15:30, so "after 10:15" would be false.
        on_the_minute = datetime.datetime(2026, 8, 20, 10, 15, tzinfo=datetime.UTC)
        assert _utc_minute(on_the_minute) == "2026-08-20 10:15 UTC"
        just_past = on_the_minute + datetime.timedelta(microseconds=1)
        assert _utc_minute(just_past) == "2026-08-20 10:16 UTC"
        seconds_past = on_the_minute + datetime.timedelta(seconds=30)
        assert _utc_minute(seconds_past) == "2026-08-20 10:16 UTC"

    def test_a_failure_well_into_an_hourly_run_is_taken_by_the_next(self, instance):
        # `at` is stamped as the failure is recorded, up to half an hour into
        # a long run: a wait run out to the instant missed the next run.
        write_item(instance)
        driver = self.recovering()
        failed_at = datetime.datetime(2026, 8, 20, 10, 25, tzinfo=datetime.UTC)
        run_mod.run(make_ctx(instance, driver, now=lambda: failed_at))
        next_run = datetime.datetime(2026, 8, 20, 11, 0, tzinfo=datetime.UTC)
        run_mod.run(make_ctx(instance, driver, now=lambda: next_run))
        assert len(driver.fetched) == 2
        assert entry_for(make_ctx(instance, driver)).status is Status.DONE

    def test_a_day_long_wait_is_taken_by_the_next_days_run(self, instance):
        write_item(instance)
        failed_at = datetime.datetime(2026, 8, 20, 6, 5, tzinfo=datetime.UTC)
        ledger.append(
            instance.ledger_path,
            self.line(URL, status=Status.BLOCKED, attempts=6, at=failed_at, reason="HTTP 429"),
        )
        driver = FakeDriver()
        next_day = datetime.datetime(2026, 8, 21, 6, 0, tzinfo=datetime.UTC)
        run_mod.run(make_ctx(instance, driver, now=lambda: next_day))
        assert len(driver.fetched) == 1
        assert entry_for(make_ctx(instance, driver)).status is Status.DONE

    def test_a_unit_falling_due_mid_drain_is_never_both_named_and_taken(
        self, instance, monkeypatch
    ):
        # Read twice, the clock named the unit held and then queued it. Every
        # reading up to and including the triage's is a moment before it falls
        # due, every later one well past it, however many readings there are.
        write_item(instance)
        driver = FakeDriver(fetch_fn=lambda _unit: self.REFUSED)
        run_mod.run(make_ctx(instance, driver))
        triaged: list[bool] = []

        def triage(*args):
            sorted_scope = _triage(*args)
            triaged.append(True)
            return sorted_scope

        monkeypatch.setattr(run_mod, "_triage", triage)
        early = FIRST_DUE - datetime.timedelta(microseconds=1)
        late = FIRST_DUE + datetime.timedelta(hours=1)
        report = run_mod.run(make_ctx(instance, driver, now=lambda: late if triaged else early))
        assert triaged
        assert "1 blocked unit waits out its backoff" in report
        assert len(driver.fetched) == 1

    def test_a_run_names_the_units_its_backoff_holds(self, instance):
        # Retried on every run, a blocked unit was on every run report. Held
        # back, it is touched by no run until it falls due, and a run that
        # processed nothing said nothing about it.
        write_item(instance)
        driver = FakeDriver(fetch_fn=lambda _unit: self.REFUSED)
        blocked_now = run_mod.run(make_ctx(instance, driver))
        assert "backoff" not in blocked_now  # its parked row says when instead
        early = FIRST_DUE - datetime.timedelta(seconds=1)
        held = run_mod.run(make_ctx(instance, driver, now=lambda: early))
        assert "1 blocked unit waits out its backoff — it falls due 2026-08-20 10:01 UTC" in held
        due = run_mod.run(make_ctx(instance, driver, now=retry_clock(1)))
        assert "waits out its backoff" not in due

    def test_the_owners_fetch_takes_a_held_unit_at_once(self, instance):
        # `enrich fetch` requeues the unit with its attempts reset: the owner
        # asking is the reason to try now, whatever the backoff says.
        write_item(instance)
        driver = self.recovering()
        ctx = make_ctx(instance, driver)
        run_mod.run(ctx)
        run_mod.fetch_urls(ctx, ITEM, [URL])
        assert len(driver.fetched) == 2
        assert entry_for(ctx).status is Status.DONE

    def test_a_unit_marked_blocked_waits_like_one_the_engine_blocked(self, instance):
        # The heal is stamped when it is written, so handing a manual unit
        # back to the engine's retries starts its first wait there.
        write_item(instance)
        driver = FakeDriver(fetch_fn=lambda _unit: Unusable(evidence="thin-extraction"))
        ctx = make_ctx(instance, driver)
        run_mod.run(ctx)
        assert entry_for(ctx).status is Status.MANUAL
        run_mod.mark(ctx, URL, Status.BLOCKED, reason="a bot wall — try again later")
        run_mod.run(ctx)
        assert len(driver.fetched) == 1
        run_mod.run(make_ctx(instance, driver, now=retry_clock(1)))
        assert len(driver.fetched) == 2


class TestFetchingAnotherItemsUnit:
    """``enrich fetch`` of a URL whose unit another item holds.

    One URL is one unit under one owner, and the item asking never becomes
    one. A unit that landed, or is still owed, is refused, the note saying
    which; one that closed with nothing landed is requeued in place under
    its owner, the route the owner's own fetch takes.
    """

    OWNER = "2026-08-19-first-aaaaaa"
    ASKER = "2026-08-19-second-bbbbbb"

    def _held(self, instance, **line) -> None:
        """The owner's only unit, standing as ``line`` says; the asker lists another URL."""
        write_item(instance, self.OWNER, urls=[URL])
        write_item(instance, self.ASKER, urls=["https://example.test/other"])
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=self.OWNER,
                kind=Kind.WEB,
                engine="0.0.1",
                date=datetime.date(2026, 8, 1),
                **line,
            ),
        )

    @pytest.mark.parametrize(
        "closed",
        [
            {"status": Status.DEAD},
            {"status": Status.SKIPPED, "reason": "unstated (pre-migration)"},
            {"status": Status.DONE},
        ],
        ids=["dead", "skipped", "done-without-an-output"],
    )
    def test_a_unit_closed_with_nothing_landed_is_fetched_again_under_its_owner(
        self, instance, closed
    ):
        # Refused as "already enriches", a page an early engine condemned
        # stayed out of reach of every item that wanted it, though nothing of
        # it was ever on disk and the page answers today.
        self._held(instance, **closed)
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.fetch_urls(ctx, self.ASKER, [URL])
        entry = entry_for(ctx)
        assert (entry.item, entry.status) == (self.OWNER, Status.DONE)
        assert entry.path == f"enrichment/{self.OWNER}/web-{entry.hash[:6]}.md"
        assert (instance.root / entry.path).is_file()
        # In place: never admitted as the asker's harvest.
        assert (entry.via, entry.parent, entry.depth) == (None, None, None)
        assert not (instance.enrichment_dir / self.ASKER).exists()
        owner = corpus.read_item(instance.corpus_dir / "2026" / f"{self.OWNER}.md")
        assert owner.enrichment == [f"web-{entry.hash[:6]}.md"]
        assert (
            f"{URL} fetched again under item {self.OWNER}, where it closed "
            f"{closed['status'].value} with nothing landed — one URL enriches under one "
            f"item; its enrichment lands under {self.OWNER}, not {self.ASKER}"
        ) in " ".join(report.split())

    def test_a_dead_harvested_child_is_fetched_again_under_its_owner(self, instance):
        # A promoted URL sits in no frontmatter, so only its parent chain
        # says whose it is.
        primary = f"enrichment/{self.OWNER}/web-{work_hash(URL)[:6]}.md"
        self._held(instance, status=Status.DONE, path=primary)
        (instance.root / primary).parent.mkdir(parents=True)
        (instance.root / primary).write_text(f"---\nurl: {URL}\n---\n\nthe primary page\n")
        child = "https://example.test/harvested"
        held = LedgerEntry(
            hash=work_hash(child),
            url=child,
            item=self.OWNER,
            kind=Kind.WEB,
            status=Status.DEAD,
            engine="0.0.1",
            date=datetime.date(2026, 8, 1),
            via="harvest",
            parent=work_hash(URL),
            depth=1,
        )
        ledger.append(instance.ledger_path, held)
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.fetch_urls(ctx, self.ASKER, [child])
        entry = entry_for(ctx, child)
        assert (entry.item, entry.status) == (self.OWNER, Status.DONE)
        assert entry.path == f"enrichment/{self.OWNER}/web-{entry.hash[:6]}.md"
        assert (instance.root / entry.path).is_file()
        assert (entry.via, entry.parent, entry.depth) == (held.via, held.parent, held.depth)
        assert not (instance.enrichment_dir / self.ASKER).exists()
        assert f"{child} fetched again under item {self.OWNER}," in " ".join(report.split())

    def test_a_landed_unit_is_still_refused_and_nothing_changes(self, instance):
        write_item(instance, self.OWNER, urls=[URL])
        write_item(instance, self.ASKER, urls=["https://example.test/other"])
        run_mod.run(make_ctx(instance, FakeDriver()))
        ledger_before = instance.ledger_path.read_bytes()
        stored_before = sorted(instance.enrichment_dir.rglob("*"))
        driver = FakeDriver()
        report = run_mod.fetch_urls(make_ctx(instance, driver), self.ASKER, [URL])
        assert driver.fetched == []
        assert instance.ledger_path.read_bytes() == ledger_before
        assert sorted(instance.enrichment_dir.rglob("*")) == stored_before
        assert (
            f"{URL} already enriches under item {self.OWNER} — one URL enriches under one "
            f"item; not fetched into {self.ASKER}"
        ) in " ".join(report.split())

    @pytest.mark.parametrize(
        "owed",
        [
            {"status": Status.QUEUED},
            {"status": Status.BLOCKED, "attempts": 2, "reason": "HTTP 429"},
        ],
        ids=["queued", "blocked"],
    )
    def test_a_unit_still_owed_is_answered_as_owed_and_gains_no_line(self, instance, owed):
        # "Already enriches" named an enrichment that does not exist yet.
        self._held(instance, **owed)
        driver = FakeDriver()
        report = run_mod.fetch_urls(make_ctx(instance, driver), self.ASKER, [URL])
        assert driver.fetched == []
        lines = [json.loads(line) for line in instance.ledger_path.read_text().splitlines()]
        assert [line["status"] for line in lines if line["hash"] == work_hash(URL)] == [
            owed["status"].value
        ]
        flat = " ".join(report.split())
        assert (
            f"{URL} is already owed under item {self.OWNER} ({owed['status'].value}) — one "
            f"URL enriches under one item; not fetched into {self.ASKER}"
        ) in flat
        assert "already enriches" not in flat


class TestVerbs:
    def test_fetch_urls_ledgers_children_and_drains_them(self, instance):
        write_item(instance)
        driver = FakeDriver()
        ctx = make_ctx(instance, driver)
        run_mod.run(ctx)
        extra = "https://example.test/pricing"
        report = run_mod.fetch_urls(ctx, ITEM, [extra])
        entry = ledger.load(instance.ledger_path)[work_hash(extra)]
        assert entry.status is Status.DONE
        assert entry.via == "harvest"
        assert entry.parent == work_hash(URL)  # the item's primary work unit
        assert entry.depth == 1
        assert "1 unit processed" in report

    def test_fetch_urls_reports_a_cross_item_url_and_the_batch_continues(self, instance):
        # One URL enriches under one item — but raising aborted the batch
        # mid-flight, losing the report for URLs already ledgered.
        write_item(instance, "2026-08-19-first-aaaaaa", urls=[URL])
        write_item(instance, "2026-08-19-second-bbbbbb", urls=["https://example.test/other"])
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        good = "https://example.test/docs"
        report = run_mod.fetch_urls(ctx, "2026-08-19-second-bbbbbb", [URL, good])
        flat = " ".join(report.split())
        assert "already enriches under item 2026-08-19-first-aaaaaa" in flat
        # The unit stayed with its owner, provenance intact:
        entries = ledger.load(instance.ledger_path)
        assert entries[work_hash(URL)].item == "2026-08-19-first-aaaaaa"
        assert entries[work_hash(URL)].status is Status.DONE
        assert entries[work_hash(good)].item == "2026-08-19-second-bbbbbb"
        assert entries[work_hash(good)].status is Status.DONE  # the batch continued

    def test_fetch_urls_on_the_items_own_unit_is_a_rerun_in_place(self, instance):
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        run_mod.fetch_urls(ctx, ITEM, [URL])  # re-fetch the primary URL itself
        entry = entry_for(ctx)
        assert entry.status is Status.DONE
        assert entry.parent is None  # never re-parented under itself
        assert entry.depth is None
        assert entry.rerun is True
        # And the primary work unit is still resolvable for --parent-less fetches:
        run_mod.fetch_urls(ctx, ITEM, ["https://example.test/docs"])
        child = ledger.load(instance.ledger_path)[work_hash("https://example.test/docs")]
        assert child.parent == work_hash(URL)

    def test_fetch_urls_serves_every_co_claimant_of_a_shared_unit(self, instance):
        # Seeding hands a shared URL's unit to the first item and the line
        # names only that one, but every item listing the URL owns it:
        # resolved as equality with the stored name, only the first
        # claimant could ever `enrich fetch`, and the second was told it
        # had no primary work unit — both implied causes false.
        write_item(instance, ALPHA)
        write_item(instance, BRAVO)  # lists the same URL; alpha wins the dedupe
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        promotions = (
            (ALPHA, "https://example.test/a-doc"),
            (BRAVO, "https://example.test/b-doc"),
        )
        for item_id, url in promotions:
            run_mod.fetch_urls(ctx, item_id, [url])
            child = ledger.load(instance.ledger_path)[work_hash(url)]
            assert child.item == item_id
            assert child.parent == work_hash(URL)  # the shared unit, defaulted
            assert child.depth == 1
            assert child.status is Status.DONE

    def test_fetch_urls_unknown_item_is_loud(self, instance):
        ctx = make_ctx(instance, FakeDriver())
        with pytest.raises(ValueError, match="unknown corpus item"):
            run_mod.fetch_urls(ctx, "2026-01-01-nope-000000", ["https://example.test/x"])

    def test_fetch_urls_parks_a_non_http_url_and_the_batch_continues(self, instance):
        # The sniff HEAD refuses non-http(s) URLs with a ValueError; that
        # parks the ONE bad URL — the rest of the batch drains and the
        # report renders (no partial ledger writes with no report).
        write_item(instance)
        bad = "ftp://example.test/archive.tar"
        good = "https://example.test/docs"
        transport = FakeTransport(
            {bad: ValueError(f"transport fetches http(s) URLs only, got {bad!r}")}
        )
        ctx = make_ctx(instance, FakeDriver(), transport=transport)
        run_mod.run(ctx)
        report = run_mod.fetch_urls(ctx, ITEM, [bad, good])
        entries = ledger.load(instance.ledger_path)
        parked = entries[work_hash(bad)]
        assert parked.status is Status.MANUAL
        # The cause is the park's only pointer to what is wrong with the URL.
        assert "unfetchable fetch URL: transport fetches http(s) URLs only" in (parked.reason or "")
        assert entries[work_hash(good)].status is Status.DONE  # the batch continued
        assert "unfetchable fetch URL" in report  # parked rows are printed

    def test_fetch_urls_respects_the_cap_and_force_exceeds_it(self, instance):
        urls = [f"https://example.test/p{n}" for n in range(MAX_URLS_PER_ITEM)]
        write_item(instance, urls=urls)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        extra = "https://example.test/extra"
        run_mod.fetch_urls(ctx, ITEM, [extra])
        refused = ledger.load(instance.ledger_path)[work_hash(extra)]
        assert refused.status is Status.SKIPPED
        assert refused.cap is Cap.URL_REQUESTED
        assert "url cap" in (refused.reason or "")
        assert refused.forced is False  # a refusal that stood — the drift reading's

        # A repeat WITHOUT --force is refused again — the refusal marker is
        # not an admitted unit and must never sneak in as a "rerun":
        run_mod.fetch_urls(ctx, ITEM, [extra])
        assert ledger.load(instance.ledger_path)[work_hash(extra)].status is Status.SKIPPED

        run_mod.fetch_urls(ctx, ITEM, [extra], force=True)
        forced = ledger.load(instance.ledger_path)[work_hash(extra)]
        assert forced.status is Status.DONE
        # The cap fire stayed in the audit trail, marked as the waiver it is:
        waived = [
            json.loads(line)
            for line in instance.ledger_path.read_text().split("\n")
            if line.strip() and json.loads(line).get("forced")
        ]
        assert len(waived) == 1
        assert waived[0]["cap"] == Cap.URL_REQUESTED.value
        assert "exceeded by --force" in waived[0]["reason"]

    def test_a_capped_fetch_refusal_is_surfaced_with_its_force_route(self, instance):
        # An owner-requested refusal IS surfaced — a bare "skipped 1" leaves
        # the --force affordance unreachable.
        urls = [f"https://example.test/p{n}" for n in range(MAX_URLS_PER_ITEM)]
        write_item(instance, urls=urls)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        extra = "https://example.test/extra"
        report = run_mod.fetch_urls(ctx, ITEM, [extra])
        flat = " ".join(report.split())
        assert extra in flat
        assert "url cap (12 per item) reached — rerun with --force to exceed" in flat

    def test_repeat_capped_refusals_do_not_append_identical_lines(self, instance):
        urls = [f"https://example.test/p{n}" for n in range(MAX_URLS_PER_ITEM)]
        write_item(instance, urls=urls)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        extra = "https://example.test/extra"
        run_mod.fetch_urls(ctx, ITEM, [extra])
        before = instance.ledger_path.read_text()
        report = run_mod.fetch_urls(ctx, ITEM, [extra])  # refused again
        assert instance.ledger_path.read_text() == before  # nothing new to say
        assert "--force" in " ".join(report.split())  # still answered

    def test_cap_markers_are_recognized_by_the_flag_not_the_wording(self, instance):
        urls = [f"https://example.test/p{n}" for n in range(MAX_URLS_PER_ITEM)]
        write_item(instance, urls=urls)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        extra = "https://example.test/extra"
        run_mod.fetch_urls(ctx, ITEM, [extra])
        refused = ledger.load(instance.ledger_path)[work_hash(extra)]
        # Reword the marker's prose entirely — recognition must not read it.
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(refused, reason="twelve fetches is plenty for one item"),
        )
        run_mod.fetch_urls(ctx, ITEM, [extra])
        again = ledger.load(instance.ledger_path)[work_hash(extra)]
        assert again.status is Status.SKIPPED
        assert again.cap is Cap.URL_REQUESTED

    def test_a_marked_skip_with_cap_lookalike_prose_is_not_a_cap_marker(self, instance):
        # Session-authored --reason text lives in the same namespace as the
        # engine's cap wording; only the typed flag may route.
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        run_mod.mark(
            ctx, URL, Status.SKIPPED, reason=f"url cap ({MAX_URLS_PER_ITEM} per item) reached"
        )
        run_mod.fetch_urls(ctx, ITEM, [URL])
        entry = ledger.load(instance.ledger_path)[work_hash(URL)]
        assert entry.status is Status.DONE  # requeued in place and re-fetched
        # In place: never re-admitted under the item as a harvest promotion.
        assert (entry.via, entry.depth) == (None, None)

    def test_mark_heals_through_the_verb(self, instance):
        write_item(instance)
        fetch = lambda _unit: Refused(evidence="HTTP 403")  # noqa: E731
        ctx = make_ctx(instance, FakeDriver(fetch_fn=fetch))
        run_mod.run(ctx)
        confirmation = run_mod.mark(ctx, URL, Status.DONE, path=f"enrichment/{ITEM}/web-000000.md")
        assert work_hash(URL)[:10] in confirmation
        entry = entry_for(ctx)
        assert entry.status is Status.DONE
        assert entry.path == f"enrichment/{ITEM}/web-000000.md"

    def test_mark_done_carries_the_prior_outputs_forward(self, instance):
        # A heal never erases what it does not correct: re-marking a done
        # entry (or overriding just its path) keeps the recorded outputs.
        # (A non-done line cannot HOLD path/title under the schema, so a heal from
        # such a line has nothing to carry — the audit trail keeps history.)
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())  # default fetch records path + title "t"
        run_mod.run(ctx)
        first = entry_for(ctx)
        run_mod.mark(ctx, URL, Status.DONE)  # re-stamp heal, no flags
        healed = entry_for(ctx)
        assert healed.path == first.path
        assert healed.title == first.title
        run_mod.mark(ctx, URL, Status.DONE, path=f"enrichment/{ITEM}/web-corrected.md")
        corrected = entry_for(ctx)
        assert corrected.path == f"enrichment/{ITEM}/web-corrected.md"
        assert corrected.title == first.title  # title survives a path correction

    def test_mark_waiting_can_set_the_need(self, instance):
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        run_mod.mark(ctx, URL, Status.WAITING, needs=run_mod.Need.TRANSCRIBE)
        entry = entry_for(ctx)
        assert entry.status is Status.WAITING
        assert entry.needs is Need.TRANSCRIBE

    def test_mark_waiting_without_a_need_anywhere_is_loud(self, instance):
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        with pytest.raises(ValueError, match="needs"):
            run_mod.mark(ctx, URL, Status.WAITING)

    def test_mark_unknown_url_is_loud(self, instance):
        ctx = make_ctx(instance, FakeDriver())
        with pytest.raises(ValueError, match="no ledger entry"):
            run_mod.mark(ctx, "https://example.test/never-seen", Status.DEAD)

    def test_mark_manual_without_reason_is_loud(self, instance):
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        with pytest.raises(ValueError, match="reason"):
            run_mod.mark(ctx, URL, Status.MANUAL)

    def _torn_ledger(self, instance) -> RunContext:
        """A run's clean ledger with an interrupted append's tail behind it."""
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        with instance.ledger_path.open("a", encoding="utf-8") as f:
            f.write('{"hash": "73bd78')
        return ctx

    def test_mark_on_a_torn_ledger_names_the_line_and_the_repair(self, instance):
        # mark bricks on the tear — it must, the ledger is unreadable —
        # but "unparseable ledger line" alone left the owner with no line
        # to delete and no sanction to delete it under.
        ctx = self._torn_ledger(instance)
        with pytest.raises(ValueError, match="delete this torn line") as err:
            run_mod.mark(ctx, URL, Status.SKIPPED, reason="ruled out")
        assert "enrichment-ledger.jsonl:3" in str(err.value)

    def test_compact_on_a_torn_ledger_names_the_line_and_the_repair(self, instance):
        ctx = self._torn_ledger(instance)
        with pytest.raises(ValueError, match="delete this torn line") as err:
            run_mod.compact(ctx)
        assert "enrichment-ledger.jsonl:3" in str(err.value)

    def test_mark_normalizes_a_multiline_reason_so_the_item_view_still_renders(self, instance):
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        run_mod.mark(ctx, URL, Status.MANUAL, reason="paywalled;\nrescue\tby hand")
        assert entry_for(ctx).reason == "paywalled; rescue by hand"
        view = run_mod.status_report(ctx, item_id=ITEM)  # would raise PayloadError on \n
        assert "paywalled; rescue by hand" in " ".join(view.split())

    def test_mark_whitespace_only_reason_on_manual_is_loud_not_blank(self, instance):
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        with pytest.raises(ValueError, match="reason"):
            run_mod.mark(ctx, URL, Status.MANUAL, reason=" \n\t ")

    def test_mark_heals_a_bad_seed_parked_on_its_raw_url(self, instance):
        # A bad seed is keyed on the URL exactly as captured — canonicalizing
        # it is what failed — so a canonical-only lookup never reaches it and
        # the whole class would be unhealable.
        bad_url = "https://[bad-ipv6"
        write_item(instance, urls=[bad_url])
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        assert ledger.load(instance.ledger_path)[work_hash(bad_url)].status is Status.MANUAL
        confirmation = run_mod.mark(ctx, bad_url, Status.DEAD, reason="the host never existed")
        healed = ledger.load(instance.ledger_path)[work_hash(bad_url)]
        assert healed.status is Status.DEAD
        assert healed.url == bad_url  # the entry keeps its own key
        assert work_hash(bad_url) in confirmation

    def test_mark_heals_a_via_media_entry_by_its_verbatim_url(self, instance):
        # Media URLs are ledgered verbatim — signed params ARE the resource —
        # so the canonical hash of one can never meet its stored key.
        signed = "https://cdn.example.test/hero.png?si=abc123"
        write_item(instance)
        fetch = lambda _unit: Content(meta={}, body="b" * 400, media=[signed])  # noqa: E731
        outage = HttpResponse(status=503, content_type="image/png", body=b"")
        ctx = make_ctx(
            instance, FakeDriver(fetch_fn=fetch), transport=FakeTransport({signed: outage})
        )
        run_mod.run(ctx)
        assert ledger.load(instance.ledger_path)[work_hash(signed)].status is Status.BLOCKED
        run_mod.mark(ctx, signed, Status.SKIPPED, reason="the signed link expired")
        healed = ledger.load(instance.ledger_path)[work_hash(signed)]
        assert healed.status is Status.SKIPPED
        assert healed.job is Job.MEDIA  # the routing mark carried forward

    def test_mark_prefers_the_canonical_match_when_both_keys_exist(self, instance):
        raw = f"{URL}?si=abc123"  # canonicalizes to URL; ledgered verbatim as media
        write_item(instance)
        fetch = lambda _unit: Content(meta={}, body="b" * 400, media=[raw])  # noqa: E731
        image = HttpResponse(status=200, content_type="image/png", body=b"png")
        ctx = make_ctx(instance, FakeDriver(fetch_fn=fetch), transport=FakeTransport({raw: image}))
        run_mod.run(ctx)
        run_mod.mark(ctx, raw, Status.DEAD, reason="the page is gone")
        entries = ledger.load(instance.ledger_path)
        assert entries[work_hash(URL)].status is Status.DEAD  # canonical wins
        assert entries[work_hash(raw)].status is Status.DONE  # the media line untouched

    def test_verbs_survive_a_non_utf8_corpus_item(self, instance):
        # The derived-frontmatter refresh follows the write: a
        # UnicodeDecodeError there used to exit 1 AFTER the ledger (or
        # passes) line had landed, and the retry duplicated the record.
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        (instance.corpus_dir / "2026" / f"{ITEM}.md").write_bytes(b"---\nid: x\n---\n\xff\xfe")
        run_mod.mark(ctx, URL, Status.DEAD, reason="the source is gone")
        assert entry_for(ctx).status is Status.DEAD
        assert run_mod.record_pass(ctx, ITEM, "digest").startswith("recorded")
        assert instance.passes_path.read_text().count("\n") == 1  # one record, no retry

    def test_mark_error_is_refused(self, instance):
        ctx = make_ctx(instance, FakeDriver())
        with pytest.raises(ValueError, match="engine outcomes"):
            run_mod.mark(ctx, URL, Status.ERROR)

    def test_record_pass_appends_with_harvest_rules_version(self, instance):
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.record_pass(ctx, ITEM, "harvest")
        run_mod.record_pass(ctx, ITEM, "digest")
        lines = [
            json.loads(line)
            for line in instance.passes_path.read_text().split("\n")
            if line.strip()
        ]
        assert lines[0] == {
            "stage": "harvest",
            "item": ITEM,
            "date": "2026-08-20",
            "at": NOW.isoformat(),
            "rules": run_mod.HARVEST_RULES_VERSION,
        }
        assert "rules" not in lines[1]

    def test_record_pass_unknown_stage_is_loud(self, instance):
        ctx = make_ctx(instance, FakeDriver())
        with pytest.raises(ValueError, match="stage"):
            run_mod.record_pass(ctx, ITEM, "meditate")

    def test_record_pass_rejects_an_item_that_does_not_exist(self, instance):
        ctx = make_ctx(instance, FakeDriver())
        with pytest.raises(ValueError, match="no corpus item"):
            run_mod.record_pass(ctx, "2026-08-19-typo-ffffff", "digest")
        assert not instance.passes_path.exists()  # nothing was written

    def test_record_pass_rejects_a_multi_line_blob_of_ids(self, instance):
        # The field defect: 23 ids pasted as one argument were accepted as
        # one item and written as one record no item could ever claim —
        # while the session read every stage as covered.
        write_item(instance)
        blob = f"{ITEM}\n2026-08-19-second-aaaaaa\n2026-08-19-third-bbbbbb"
        ctx = make_ctx(instance, FakeDriver())
        with pytest.raises(ValueError, match="no corpus item"):
            run_mod.record_pass(ctx, blob, "digest")
        assert not instance.passes_path.exists()

    def test_record_pass_error_names_the_blob_on_one_line_and_bounded(self, instance):
        blob = "\n".join(f"2026-08-19-item-{i:06d}" for i in range(23))
        ctx = make_ctx(instance, FakeDriver())
        with pytest.raises(ValueError, match="no corpus item") as excinfo:
            run_mod.record_pass(ctx, blob, "digest")
        message = str(excinfo.value)
        assert "\n" not in message
        assert len(message) < 200
        assert "2026-08-19-item-000000" in message  # named, not just bounded

    def test_record_pass_error_shows_an_id_at_the_display_bound_whole(self, instance):
        # The cap trims what is over it, never what meets it: an id of
        # exactly the bound is quoted whole, with no ellipsis after it.
        item_id = "x" * _SHOWN_ID_MAX
        ctx = make_ctx(instance, FakeDriver())
        with pytest.raises(ValueError, match=f"no corpus item '{item_id}'") as excinfo:
            run_mod.record_pass(ctx, item_id, "digest")
        assert "…" not in str(excinfo.value)

    def test_compact_reports_removed_lines(self, instance):
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)  # queued + done = 2 lines, 1 hash
        assert run_mod.compact(ctx) == "compacted: 1 superseded line removed"


class TestStatusReport:
    def test_counts_waiting_cohorts_and_orphans(self, instance):
        write_item(instance)
        fetch = lambda _unit: NeedsCapability(need=Need.TRANSCRIBE, reason="no captions")  # noqa: E731
        ctx = make_ctx(instance, FakeDriver(fetch_fn=fetch))
        run_mod.run(ctx)
        orphan_dir = instance.enrichment_dir / "2026-08-19-orphan-abcdef"
        orphan_dir.mkdir()
        (orphan_dir / "web-abc123.md").write_text("enriched, never digested")
        report = run_mod.status_report(ctx)
        assert "waiting" in report
        assert "transcribe" in report
        assert "2026-08-19-orphan-abcdef" in report
        assert "### Digest these" in report

    def test_parked_work_that_outlived_its_run_is_still_named(self, instance):
        # The session-end invariant: the entries that survive a session are
        # waiting/blocked/error/manual, each parked for a stated reason and
        # each printed. The run report prints what ITS run parked, so a unit
        # parked months ago appeared on no surface at all — `**manual** 1`
        # was the whole of it, while its item sat permanently raw.
        write_item(instance)
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=ITEM,
                kind=Kind.WEB,
                status=Status.MANUAL,
                engine="0.2.0",
                date=datetime.date(2026, 5, 19),
                reason="no extractor for this format",
            ),
        )
        ctx = make_ctx(instance, FakeDriver())
        assert "Nothing to report from this run" in run_mod.run(ctx)  # nothing drainable
        report = run_mod.status_report(ctx)
        assert "### Needs you — 1 entry only you can move" in report
        assert ITEM in report
        assert URL in report
        assert "no extractor for this format" in report

    def test_a_parked_unit_is_named_under_the_item_that_owns_it(self, instance):
        # The standing view asks the corpus who owns the unit, like every
        # other surface: a renamed item's parked work is the renamed item's.
        write_item(instance, "2026-08-19-new-slug-55ad7b")
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item="2026-08-19-old-slug-55ad7b",
                kind=Kind.WEB,
                status=Status.MANUAL,
                engine="0.2.0",
                date=datetime.date(2026, 5, 19),
                reason="rescue by hand",
            ),
        )
        report = run_mod.status_report(make_ctx(instance, FakeDriver()))
        assert "- **2026-08-19-new-slug-55ad7b** · `manual`" in report
        assert "old-slug" not in report

    def test_a_waiting_unit_under_an_active_provider_reads_as_drainable(self, instance):
        # The field defect: the same output listed whisper as active and
        # captioned the waiting unit "retries when a provider appears".
        write_item(instance)
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=ITEM,
                kind=Kind.WEB,
                status=Status.WAITING,
                needs=Need.TRANSCRIBE,
                reason="no captions",
                engine="0.2.0",
                date=TODAY,
            ),
        )
        caps = Capabilities(transcribers=(FakeTranscriber(),), extractors=())
        report = run_mod.status_report(
            make_ctx(instance, FakeDriver(), capabilities=caps, provider_available=caps.available)
        )
        assert "a provider is active — drains on the next run" in report
        assert "retries when a provider appears" not in report

        bare = run_mod.status_report(make_ctx(instance, FakeDriver()))
        assert "retries when a provider appears" in bare  # no provider: the old truth

    def test_a_unit_on_the_cognitive_floor_is_the_readers_work_not_the_engines(self, instance):
        # The same defect from the other side: the capability report lists
        # the floor as OCR's active provider while nothing mechanical will
        # ever appear for the unit, and the standing view captioned it
        # "retries when a provider appears" under the engine's retry list.
        write_item(instance)
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=ITEM,
                kind=Kind.WEB,
                status=Status.WAITING,
                needs=Need.OCR,
                reason="no mechanical OCR provider",
                engine="0.2.0",
                date=TODAY,
            ),
        )
        caps = Capabilities(transcribers=(), extractors=())
        report = run_mod.status_report(
            make_ctx(instance, FakeDriver(), capabilities=caps, provider_available=caps.available)
        )
        assert "Needs you — 1 entry only you can move" in report
        assert "no provider will appear — you read this one" in report
        assert "retries when a provider appears" not in report
        assert "### ocr — 1 provider" in report  # the floor, still listed active

    def test_a_format_no_extractor_supports_is_cognitive_though_another_is_active(self, instance):
        # The capability report is a format-blind inventory: with a
        # CSV-only extractor active, a PDF unit still falls to the floor.
        # Read as "a provider is active" it captioned the PDF unit a retry.
        write_item(instance)
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=ITEM,
                kind=Kind.FILE,
                format=Format.PDF,
                status=Status.WAITING,
                needs=Need.EXTRACT,
                reason="no mechanical extractor supports pdf",
                engine="0.2.0",
                date=TODAY,
            ),
        )
        caps = Capabilities(
            transcribers=(),
            extractors=(FakeExtractor("csv-only", formats=frozenset({Format.CSV})),),
        )
        report = run_mod.status_report(
            make_ctx(instance, FakeDriver(), capabilities=caps, provider_available=caps.available)
        )
        assert "**csv-only** · `active`" in report
        assert "no provider will appear — you read this one" in report
        assert "retries when a provider appears" not in report

    def test_item_view_lists_every_unit_with_provenance(self, instance):
        write_item(instance)

        def fetch(unit):
            if unit.depth == 0:
                return Content(meta={"title": "t"}, body="substantial body " * 30)
            return NeedsCapability(need=Need.TRANSCRIBE, reason="no captions")

        ctx = make_ctx(instance, FakeDriver(fetch_fn=fetch))
        run_mod.run(ctx)
        run_mod.fetch_urls(ctx, ITEM, ["https://example.test/child"])
        report = run_mod.status_report(ctx, item_id=ITEM)
        assert report.startswith(f"## Item {ITEM} — 2 units")
        assert "done" in report
        assert f"↳ wrote `enrichment/{ITEM}/web-" in report
        assert "waiting" in report
        assert "needs `transcribe`" in report
        assert "· via harvest, depth 1" in report
        assert "capabilities" not in report  # a ledger query, not the summary

    def test_item_view_without_units_is_honest(self, instance):
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.status_report(ctx, item_id="2026-08-19-note-aaaaaa")
        assert "No ledger work units" in report

    def test_digested_items_are_not_orphans(self, instance):
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir()
        out = item_dir / "web-abc123.md"
        out.write_text("enriched")
        instance.digests_dir.mkdir(parents=True)
        digest = instance.digests_dir / f"{ITEM}.md"
        digest.write_text("digested")
        past = out.stat().st_mtime - 100
        os.utime(out, (past, past))  # enrichment predates the digest
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.status_report(ctx)
        assert ITEM not in report

    def _enriched_and_digested(self, instance, *, enriched, digested) -> None:
        """One item with a done ledger line and a recorded digest pass."""
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True, exist_ok=True)
        (item_dir / "web-abc123.md").write_text("enriched", encoding="utf-8")
        instance.digests_dir.mkdir(parents=True, exist_ok=True)
        (instance.digests_dir / f"{ITEM}.md").write_text("digested", encoding="utf-8")
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=ITEM,
                kind=Kind.WEB,
                status=Status.DONE,
                engine="0.2.0",
                date=enriched,
                path=f"enrichment/{ITEM}/web-abc123.md",
            ),
        )
        instance.passes_path.write_text(
            json.dumps({"stage": "digest", "item": ITEM, "date": digested.isoformat()}) + "\n",
            encoding="utf-8",
        )

    def test_a_clone_still_sees_stale_enrichment(self, instance):
        # Every file carries the checkout's mtime after a clone; the dates
        # in the ledger and the pass record are what survive git.
        self._enriched_and_digested(
            instance, enriched=datetime.date(2026, 8, 20), digested=datetime.date(2026, 8, 18)
        )
        stamp = (instance.digests_dir / f"{ITEM}.md").stat().st_mtime
        for path in instance.root.rglob("*"):
            if path.is_file():
                os.utime(path, (stamp, stamp))
        assert run_mod.digest_orphans(instance) == [ITEM]

    def test_same_day_enrich_then_digest_is_not_stale(self, instance):
        day = datetime.date(2026, 8, 20)
        self._enriched_and_digested(instance, enriched=day, digested=day)
        assert run_mod.digest_orphans(instance) == []

    @pytest.mark.parametrize(("hours", "orphans"), [(-1, []), (0, []), (1, [ITEM])])
    @pytest.mark.parametrize("by", ["mark", "fetch"])
    def test_a_source_that_lands_after_the_digest_that_day_makes_it_stale(
        self, instance, by, hours, orphans
    ):
        """An owner's evening is news to a digest drawn that morning."""
        write_item(instance)
        run_mod.run(make_ctx(instance, FakeDriver()))
        self._second_unit(instance, Status.MANUAL)
        digest_item(make_ctx(instance, FakeDriver()))
        then = NOW + datetime.timedelta(hours=hours)
        ctx = make_ctx(instance, FakeDriver(), now=lambda: then)
        if by == "mark":
            run_mod.mark(ctx, self.PARKED_URL, Status.DONE)
        else:
            run_mod.fetch_urls(ctx, ITEM, [self.PARKED_URL])
        assert run_mod.digest_orphans(instance) == orphans

    def test_a_digest_recorded_without_its_instant_covers_the_whole_of_its_day(self, instance):
        """As every digest did before a pass was recorded with one."""
        self._enriched_and_digested(instance, enriched=TODAY, digested=TODAY)
        digested = instance.passes_path.read_text()
        self._second_unit(instance, Status.MANUAL)
        run_mod.mark(make_ctx(instance, FakeDriver()), self.PARKED_URL, Status.DONE)
        assert '"at"' not in digested
        assert run_mod.digest_orphans(instance) == []

    @pytest.mark.parametrize(("days", "orphans"), [(0, [ITEM]), (1, [ITEM]), (2, []), (12, [])])
    def test_a_rerun_that_found_its_page_as_it_stood_is_no_news_to_the_digest(
        self, instance, days, orphans
    ):
        """Its line carries the day the page landed, and the instant it was looked at again.

        While that day may still have been the writer's own, the line reads
        as a landing, which costs the item one digest more.
        """
        write_item(instance)
        run_mod.run(make_ctx(instance, FakeDriver()))
        digest_item(make_ctx(instance, FakeDriver()))
        done = entry_for(make_ctx(instance, FakeDriver()))
        queued = dataclasses.replace(done, status=Status.QUEUED, path=None, title=None, rerun=True)
        at = NOW + datetime.timedelta(days=days, seconds=1)
        ctx = make_ctx(instance, FakeDriver(), today=at.date, now=lambda: at)
        ledger.append(instance.ledger_path, dataclasses.replace(queued, at=at))
        run_mod.run(ctx)
        again = entry_for(ctx)
        assert (again.status, again.date, again.at) == (Status.DONE, TODAY, at)
        assert run_mod.digest_orphans(instance) == orphans
        digest_item(ctx)
        assert run_mod.digest_orphans(instance) == []

    def test_a_digest_pass_after_the_enrichment_is_not_stale(self, instance):
        self._enriched_and_digested(
            instance, enriched=datetime.date(2026, 8, 18), digested=datetime.date(2026, 8, 20)
        )
        assert run_mod.digest_orphans(instance) == []

    def test_enrichment_with_no_digest_is_still_an_orphan(self, instance):
        self._enriched_and_digested(
            instance, enriched=datetime.date(2026, 8, 20), digested=datetime.date(2026, 8, 20)
        )
        (instance.digests_dir / f"{ITEM}.md").unlink()
        assert run_mod.digest_orphans(instance) == [ITEM]

    def test_an_unreadable_ledger_makes_no_staleness_claim(self, instance):
        self._enriched_and_digested(
            instance, enriched=datetime.date(2026, 8, 20), digested=datetime.date(2026, 8, 18)
        )
        instance.ledger_path.write_text("{not json\n", encoding="utf-8")
        assert run_mod.digest_orphans(instance) == []

    SECOND_URL = "https://example.test/second"

    def _second_done_unit(self, instance, on: datetime.date) -> None:
        """Another landed unit on the same item, with its own date."""
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(self.SECOND_URL),
                url=self.SECOND_URL,
                item=ITEM,
                kind=Kind.WEB,
                status=Status.DONE,
                engine="0.2.0",
                date=on,
                path=f"enrichment/{ITEM}/web-def456.md",
            ),
        )

    def test_the_newest_landing_decides_staleness_not_the_oldest(self, instance):
        # Two units, one digest pass between them: the item was digested
        # after the first landed and before the second, so it IS stale.
        self._enriched_and_digested(
            instance, enriched=datetime.date(2026, 8, 18), digested=datetime.date(2026, 8, 19)
        )
        self._second_done_unit(instance, datetime.date(2026, 8, 20))
        assert run_mod.digest_orphans(instance) == [ITEM]

    def test_the_newest_digest_pass_decides_it_too_not_the_oldest(self, instance):
        # Two digest passes, the enrichment between them: the item has
        # been digested since it last changed, so it is NOT stale.
        self._enriched_and_digested(
            instance, enriched=datetime.date(2026, 8, 19), digested=datetime.date(2026, 8, 18)
        )
        with instance.passes_path.open("a", encoding="utf-8") as passes:
            passes.write(json.dumps({"stage": "digest", "item": ITEM, "date": "2026-08-20"}) + "\n")
        assert run_mod.digest_orphans(instance) == []

    def test_a_digest_predating_the_pass_record_is_not_stale(self, instance):
        # The deliberate legacy exemption: a digest written before passes
        # were recorded at all has no date to compare. No dates on either
        # side is no claim — never a staleness finding by default.
        self._enriched_and_digested(
            instance, enriched=datetime.date(2026, 8, 20), digested=datetime.date(2026, 8, 18)
        )
        instance.passes_path.write_text("", encoding="utf-8")
        assert run_mod.digest_orphans(instance) == []

    PARKED_URL = "https://example.test/parked"

    def _second_unit(self, instance, status: Status, **fields) -> None:
        """A second unit on the same item — the one that owes the work."""
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(self.PARKED_URL),
                url=self.PARKED_URL,
                item=ITEM,
                kind=Kind.WEB,
                status=status,
                engine="0.2.0",
                date=datetime.date(2026, 8, 20),
                reason="rescue by hand",
                **fields,
            ),
        )

    def test_an_item_still_owing_a_unit_is_never_a_digest_orphan(self, instance):
        # A `manual` unit holds the item `raw`, and the skill forbids
        # digesting a raw item — so listing it as a digest to do reports
        # the same permanently-parked item on every run, forever.
        self._enriched_and_digested(
            instance, enriched=datetime.date(2026, 8, 20), digested=datetime.date(2026, 8, 20)
        )
        (instance.digests_dir / f"{ITEM}.md").unlink()
        self._second_unit(instance, Status.MANUAL)
        assert run_mod.digest_orphans(instance) == []

    def test_a_stale_digest_is_not_claimed_while_a_unit_is_still_owed(self, instance):
        self._enriched_and_digested(
            instance, enriched=datetime.date(2026, 8, 20), digested=datetime.date(2026, 8, 18)
        )
        self._second_unit(instance, Status.BLOCKED, attempts=2)
        assert run_mod.digest_orphans(instance) == []

    def test_the_item_is_listed_the_moment_its_last_unit_lands(self, instance):
        # The other half: the skip is owed work, not the parked status.
        self._enriched_and_digested(
            instance, enriched=datetime.date(2026, 8, 20), digested=datetime.date(2026, 8, 20)
        )
        (instance.digests_dir / f"{ITEM}.md").unlink()
        self._second_unit(instance, Status.MANUAL)
        self._second_unit(instance, Status.SKIPPED)  # last line per hash wins
        assert run_mod.digest_orphans(instance) == [ITEM]


class TestIssueFiling:
    """The filer wiring: error outcomes reach it; the report says so."""

    def _crashing_ctx(self, instance, gh):
        write_item(instance)

        def fetch(_unit):
            raise RuntimeError("engine bug")

        return make_ctx(instance, FakeDriver(fetch_fn=fetch), gh=gh)

    def test_error_outcomes_file_and_appear_on_the_report(self, instance):
        gh = FakeGh()
        ctx = self._crashing_ctx(instance, gh)
        report = run_mod.run(ctx)
        [created] = gh.of("create")
        body = created[created.index("--body") + 1]
        assert f"- engine: {ctx.engine_version}\n" in body
        assert f"- command: {ctx.command}\n" in body
        assert "**Reported upstream** — 1 issue filed" in report
        assert "filed engine issue" in report
        assert (instance.state_dir / "issue-reports.jsonl").exists()

    def test_world_failures_never_file(self, instance):
        write_item(instance)
        gh = FakeGh()
        fetch = lambda _unit: Refused(evidence="HTTP 503")  # noqa: E731
        run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=fetch), gh=gh))
        assert gh.calls == []  # blocked/dead/manual/waiting are not engine bugs

    def test_report_issues_false_files_nothing_but_records_locally(self, instance):
        gh = FakeGh()
        ctx = dataclasses.replace(
            self._crashing_ctx(instance, gh), config=Config(report_issues=False)
        )
        report = run_mod.run(ctx)
        assert gh.calls == []
        assert "reported upstream" not in report
        # The gate stops upstream filing only — the observation still lands
        # in the local memory, filed: false, and the report says so.
        assert "recorded locally" in report
        record = json.loads((instance.state_dir / "issue-reports.jsonl").read_text().split("\n")[0])
        assert record["filed"] is False

    def test_filer_failure_is_a_note_and_the_run_completes(self, instance):
        report = run_mod.run(self._crashing_ctx(instance, refuse_gh))
        assert "issue filing failed" in report
        assert "error" in report  # the unit outcome is still ledgered and reported

    def test_torn_memory_never_loses_the_run_report(self, instance):
        (instance.state_dir / "issue-reports.jsonl").write_text('{"note": "torn"}\n')
        report = run_mod.run(self._crashing_ctx(instance, FakeGh()))
        assert "issue filing failed" in report
        assert "## Enrich run" in report  # the report itself survived


class TestResults:
    """What the run, the transcription drain and the standing view found, as data."""

    VIDEO = "https://example.test/video"
    SCAN = "https://example.test/scan"
    GATED = "https://example.test/gated"
    BROKEN = "https://example.test/broken"

    def mixed(self, instance: Instance) -> RunContext:
        """One item landing a page and owing four more, one untouched by any source."""
        write_item(instance, urls=[URL, self.VIDEO, self.SCAN, self.GATED, self.BROKEN])
        write_item(instance, PHOTO_ITEM, urls=[], kinds=["image"], media=["media/x/photo.png"])
        photo = instance.root / "media" / "x" / "photo.png"
        photo.parent.mkdir(parents=True)
        photo.write_bytes(PNG_BYTES)

        def fetch(unit: WorkUnit) -> Outcome:
            match unit.url:
                case self.VIDEO:
                    return NeedsCapability(need=Need.TRANSCRIBE, reason="no captions")
                case self.SCAN:
                    return NeedsCapability(need=Need.OCR, reason="a scan")
                case self.GATED:
                    return Unusable(evidence="paywalled")
                case self.BROKEN:
                    raise RuntimeError("engine bug")
                case _:
                    return Content(meta={"title": "t"}, body="substantial body " * 30)

        return make_ctx(
            instance,
            FakeDriver(fetch_fn=fetch),
            capabilities=Capabilities.build(Config()),
            gh=FakeGh(),
        )

    def test_a_run_holds_every_row_its_report_shows(self, instance):
        result = run_mod.run_result(self.mixed(instance))
        assert result.counts == {
            Status.DONE: 1,
            Status.WAITING: 2,
            Status.MANUAL: 1,
            Status.ERROR: 1,
        }
        assert result.items == (
            {"id": ITEM, "reason": "1 new enrichment file"},
            {"id": PHOTO_ITEM, "reason": "no-source item — awaiting description + digest"},
        )
        assert {row["url"]: row["status"] for row in result.parked} == {
            self.VIDEO: Status.WAITING,
            self.SCAN: Status.WAITING,
            self.GATED: Status.MANUAL,
            self.BROKEN: Status.ERROR,
        }
        [incomplete] = result.incomplete
        assert (incomplete["item"], incomplete["landed"], incomplete["total"]) == (ITEM, 1, 5)
        assert {"status": Status.WAITING, "needs": Need.OCR, "count": 1} in (
            incomplete["outstanding"]
        )
        assert {"status": Status.MANUAL, "count": 1} in incomplete["outstanding"]
        assert result.cognitive == ({"item": ITEM, "url": self.SCAN, "need": Need.OCR},)
        assert result.undescribed == ({"item": PHOTO_ITEM, "binaries": 1, "described": 0},)
        assert result.unchanged == ()
        assert result.issues_filed == 1
        assert result.report.startswith("## Enrich run — 5 units processed\n")

    def test_a_run_with_nothing_to_do_holds_nothing(self, instance):
        result = run_mod.run_result(make_ctx(instance, FakeDriver()))
        assert result == RunResult(
            report=result.report,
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

    def test_a_note_on_what_the_engine_takes_up_itself_is_told_apart(self, instance):
        write_item(instance)
        (instance.corpus_dir / "2026" / "torn.md").write_text("no frontmatter\n")
        ctx = make_ctx(instance, FakeDriver(fetch_fn=lambda _unit: Refused(evidence="busy")))
        run_mod.run(ctx)
        result = run_mod.run_result(ctx)
        [unreadable, held] = result.notes
        assert "is unreadable" in unreadable
        assert held.startswith("1 blocked unit waits out its backoff")
        assert result.pacing == (held,)
        assert result.broken_notes == (unreadable,)
        [broken] = result.broken
        assert broken["path"] == "corpus/2026/torn.md"
        assert broken["why"].startswith("corpus item must open with")

    def test_a_refetch_to_the_same_bytes_is_unchanged_and_no_item_to_write_up(self, instance):
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(
                entry_for(ctx), status=Status.QUEUED, path=None, title=None, rerun=True
            ),
        )
        result = run_mod.run_result(ctx)
        assert result.unchanged == ({"id": ITEM, "count": 1},)
        assert result.items == ()

    def test_a_transcription_drain_holds_its_own_notes(self, instance):
        result = run_mod.transcribe_result(make_ctx(instance, FakeDriver()))
        [note] = result.notes
        assert note.startswith("no transcription provider available")
        assert note in result.report

    def test_the_standing_view_holds_what_outlived_the_run(self, instance):
        ctx = self.mixed(instance)
        run_mod.run(ctx)
        result = run_mod.status_result(ctx)
        assert result.counts == {
            Status.DONE: 1,
            Status.WAITING: 2,
            Status.MANUAL: 1,
            Status.ERROR: 1,
        }
        assert result.waiting == {Need.TRANSCRIBE: 1, Need.OCR: 1}
        assert {row["url"]: row.get("need") for row in result.parked} == {
            self.VIDEO: Need.TRANSCRIBE,
            self.SCAN: Need.OCR,
            self.GATED: None,
            self.BROKEN: None,
        }
        assert [row["url"] for row in result.parked if "cognitive" in row] == [self.SCAN]
        assert [row["url"] for row in result.parked] == sorted(
            [self.VIDEO, self.SCAN, self.GATED, self.BROKEN]
        )
        assert result.undescribed == ({"item": PHOTO_ITEM, "binaries": 1, "described": 0},)
        assert result.orphans == ()
        assert result.report == run_mod.status_report(ctx)

    def test_the_standing_view_names_the_digest_orphans(self, instance):
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        assert run_mod.status_result(ctx).orphans == (ITEM,)


class TestNoSourceItems:
    """Text/image-only captures seed nothing — the report derives them."""

    def _text_item(self, instance, item_id="2026-08-19-a-thought-aaaaaa"):
        item = corpus.CorpusItem(
            id=item_id,
            source="inbox",
            channel="inbox",
            shared_by="Alex",
            date=datetime.date(2026, 8, 19),
            urls=[],
            kinds=["text"],
            body="a standalone observation\n",
        )
        corpus.write_item(instance.corpus_dir / "2026" / f"{item_id}.md", item)
        return item_id

    def test_raw_text_item_surfaces_as_cognitive_work(self, instance):
        item_id = self._text_item(instance)
        report = run_mod.run(make_ctx(instance, FakeDriver()))
        assert item_id in report
        assert "no-source item — awaiting description + digest" in report

    def test_digested_item_stops_listing(self, instance):
        item_id = self._text_item(instance)
        instance.digests_dir.mkdir(parents=True, exist_ok=True)
        (instance.digests_dir / f"{item_id}.md").write_text("digested\n")
        report = run_mod.run(make_ctx(instance, FakeDriver()))
        assert "no-source item" not in report

    def test_items_with_units_are_not_no_source(self, instance):
        write_item(instance)  # has a URL — its units drive the report instead
        report = run_mod.run(make_ctx(instance, FakeDriver()))
        assert "no-source item" not in report

    def test_a_capture_that_seeded_nothing_still_derives_raw(self, instance):
        # The one item the directory listing still answers for: no units and
        # no files is a text-only share, which owes its description and its
        # digest — and an `any()` over no units would call it finished.
        item_id = self._text_item(instance)
        run_mod.run(make_ctx(instance, FakeDriver()))
        path = instance.corpus_dir / "2026" / f"{item_id}.md"
        assert corpus.read_item(path).status == "raw"

    def test_only_the_full_run_derives_the_listing(self, instance):
        self._text_item(instance)
        report = run_mod.run_transcribe(make_ctx(instance, FakeDriver()))
        assert "no-source item" not in report


class TestClosedWithoutContentItems:
    """Every unit dead or ruled out — the item owes its digest from the note."""

    ALL_DEAD_REASON = "every source dead or ruled out — awaiting description + digest from the note"

    def _dead_ctx(self, instance):
        write_item(instance)
        return make_ctx(instance, FakeDriver(fetch_fn=lambda _u: Missing(evidence="HTTP 404")))

    def test_named_on_the_landing_run_report(self, instance):
        report = run_mod.run(self._dead_ctx(instance))
        assert ITEM in report
        assert self.ALL_DEAD_REASON in report

    def test_listed_by_the_digest_backstop_on_both_surfaces(self, instance):
        run_mod.run(self._dead_ctx(instance))
        assert run_mod.digest_orphans(instance) == [ITEM]
        report = run_mod.status_report(make_ctx(instance, FakeDriver()))
        assert "Digest these" in report
        assert ITEM in report

    def test_drops_off_both_surfaces_once_digested(self, instance):
        ctx = self._dead_ctx(instance)
        run_mod.run(ctx)
        instance.digests_dir.mkdir(parents=True, exist_ok=True)
        (instance.digests_dir / f"{ITEM}.md").write_text("digested\n", encoding="utf-8")
        run_mod.record_pass(ctx, ITEM, "digest")
        assert run_mod.digest_orphans(instance) == []
        report = run_mod.run(self._dead_ctx(instance))
        assert self.ALL_DEAD_REASON not in report

    def test_an_item_with_one_landed_unit_is_not_all_dead(self, instance):
        write_item(instance, urls=[URL, "https://example.test/alive"])

        def fetch(unit):
            if unit.url == URL:
                return Missing(evidence="HTTP 404")
            return Content(meta={"title": "t"}, body="substantial body " * 30)

        report = run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=fetch)))
        assert self.ALL_DEAD_REASON not in report

    def test_a_dead_and_skipped_item_owes_the_same_note_digest(self, instance):
        # The skills' own heal: a dead unit's sibling is marked skipped
        # with the reason stated. The item owes exactly what an all-dead
        # one owes — dead-only as the predicate made it vanish from the
        # report and the backstop while its digest stayed owed.
        write_item(instance, urls=[URL, "https://example.test/sibling"])
        ctx = make_ctx(instance, FakeDriver(fetch_fn=lambda _u: Missing(evidence="HTTP 404")))
        run_mod.run(ctx)
        run_mod.mark(
            ctx,
            "https://example.test/sibling",
            Status.SKIPPED,
            reason="sibling of a dead link — ruled out",
        )
        report = run_mod.run(ctx)
        assert self.ALL_DEAD_REASON in report
        assert run_mod.digest_orphans(instance) == [ITEM]

    def test_an_all_skipped_item_owes_the_same_note_digest(self, instance):
        write_item(instance)
        nothing_there = Unusable(evidence="a site root — no content unit", rescuable=False)
        report = run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=lambda _u: nothing_there)))
        assert self.ALL_DEAD_REASON in report
        assert run_mod.digest_orphans(instance) == [ITEM]

    def test_a_dead_ghost_item_is_never_listed(self, instance):
        # A dead unit whose item has no corpus file is lint's ghost-item
        # finding — never work the backstop can ask anyone to digest.
        run_mod.run(self._dead_ctx(instance))
        (instance.corpus_dir / "2026" / f"{ITEM}.md").unlink()
        assert run_mod.digest_orphans(instance) == []


class TestMachinesInDifferentZones:
    """The day is each machine's own, so one instant has two, and only the instant orders them."""

    PARKED = "https://example.test/parked"
    # Six in the morning of the 21st in Brisbane, and still the 20th in London.
    THEN = datetime.datetime(2026, 8, 20, 20, 0, tzinfo=datetime.UTC)
    HALF_AN_HOUR = datetime.timedelta(minutes=30)
    AHEAD, BEHIND = 10, 0

    @staticmethod
    def machine(instance: Instance, hours: int, at: datetime.datetime) -> RunContext:
        """The engine on a machine ``hours`` ahead of UTC, at the instant ``at``."""
        zone = datetime.timezone(datetime.timedelta(hours=hours))
        day = at.astimezone(zone).date()
        return make_ctx(instance, FakeDriver(), today=lambda: day, now=lambda: at)

    @pytest.fixture
    def digested(self, instance: Instance) -> Instance:
        """An item digested the week before, holding one page and one parked source."""
        write_item(instance, urls=[URL, self.PARKED])

        def fetch(unit):
            if unit.url == self.PARKED:
                return Refused(evidence="a paywall", permanent=True)
            return Content(meta={"title": "t"}, body="substantial body " * 30)

        week_before = self.machine(instance, self.BEHIND, self.THEN - datetime.timedelta(days=7))
        run_mod.run(dataclasses.replace(week_before, drivers=[FakeDriver(fetch_fn=fetch)]))
        assert entry_for(week_before, self.PARKED).status is Status.MANUAL
        digest_item(week_before)
        assert run_mod.digest_orphans(instance, left=[work_hash(self.PARKED)]) == []
        return instance

    @pytest.mark.parametrize("by", ["mark", "fetch"])
    @pytest.mark.parametrize(
        ("lands_in", "digested_in"), [(AHEAD, BEHIND), (BEHIND, AHEAD), (AHEAD, AHEAD)]
    )
    @pytest.mark.parametrize("digest_first", [False, True])
    def test_a_landing_is_news_to_the_digests_before_it_alone(
        self, digested, by, lands_in, digested_in, digest_first
    ):
        def land(at: datetime.datetime) -> None:
            ctx = self.machine(digested, lands_in, at)
            if by == "mark":
                run_mod.mark(ctx, self.PARKED, Status.DONE)
            else:
                run_mod.fetch_urls(ctx, ITEM, [self.PARKED])

        def digest(at: datetime.datetime) -> None:
            digest_item(self.machine(digested, digested_in, at))

        first, then = (digest, land) if digest_first else (land, digest)
        first(self.THEN)
        then(self.THEN + self.HALF_AN_HOUR)
        assert run_mod.digest_orphans(digested) == ([ITEM] if digest_first else [])

    @pytest.mark.parametrize("read_in", ["Australia/Brisbane", "Europe/London", "Etc/GMT+12"])
    @pytest.mark.parametrize("digest_first", [False, True])
    def test_so_is_a_page_a_rerun_changed_wherever_the_ledger_is_read(
        self, digested, monkeypatch, read_in, digest_first
    ):
        """Only its day tells it from a rerun that changed nothing, and that is the writer's."""

        def fetch_again(at: datetime.datetime) -> None:
            ctx = self.machine(digested, self.BEHIND, at)
            ctx = dataclasses.replace(
                ctx,
                drivers=[
                    FakeDriver(
                        fetch_fn=lambda _unit: Content(
                            meta={"title": "t"}, body="a new price " * 40
                        )
                    )
                ],
            )
            run_mod.fetch_urls(ctx, ITEM, [URL])
            assert entry_for(ctx).rerun

        def digest(at: datetime.datetime) -> None:
            digest_item(self.machine(digested, self.AHEAD, at))

        run_mod.mark(
            self.machine(digested, self.BEHIND, self.THEN),
            self.PARKED,
            Status.SKIPPED,
            reason="ruled out",
        )
        first, then = (digest, fetch_again) if digest_first else (fetch_again, digest)
        first(self.THEN)
        then(self.THEN + self.HALF_AN_HOUR)
        monkeypatch.setenv("TZ", read_in)
        time.tzset()
        try:
            assert run_mod.digest_orphans(digested) == ([ITEM] if digest_first else [])
        finally:
            monkeypatch.undo()
            time.tzset()

    @pytest.mark.parametrize("digest_first", [False, True])
    def test_so_is_the_loss_of_a_page(self, digested, digest_first):
        def lose(at: datetime.datetime) -> None:
            ctx = self.machine(digested, self.BEHIND, at)
            gone = FakeDriver(fetch_fn=lambda _unit: Missing(evidence="HTTP 404"))
            ctx = dataclasses.replace(ctx, drivers=[gone])
            (digested.root / str(entry_for(ctx).path)).unlink()
            run_mod.fetch_urls(ctx, ITEM, [URL])

        def digest(at: datetime.datetime) -> None:
            digest_item(self.machine(digested, self.AHEAD, at))

        first, then = (digest, lose) if digest_first else (lose, digest)
        first(self.THEN)
        then(self.THEN + self.HALF_AN_HOUR)
        orphans = run_mod.digest_orphans(digested, left=[work_hash(self.PARKED)])
        assert orphans == ([ITEM] if digest_first else [])


class TestSeveralLandingsAndDigests:
    """An item is drawn whole once each thing that landed has a digest from after it."""

    DAY = datetime.date(2026, 8, 20)

    @classmethod
    def when(cls, days: int, hour: int | None) -> tuple[datetime.date, datetime.datetime | None]:
        day = cls.DAY + datetime.timedelta(days=days)
        at = (
            None
            if hour is None
            else datetime.datetime.combine(day, datetime.time(hour), datetime.UTC)
        )
        return day, at

    @pytest.mark.parametrize(
        ("landings", "digests", "stale"),
        [
            ([(0, 10), (0, 14)], [(0, 12)], True),
            ([(0, 10), (0, 14)], [(0, 12), (0, 15)], False),
            ([(0, 14), (0, 10)], [(0, 15), (0, 12)], False),
            # Where either has no instant their days decide, and a digest covers its whole day.
            ([(0, None), (0, 10)], [(0, 9)], True),
            ([(0, None), (-1, 10)], [(0, 9)], False),
            ([(0, None)], [(-1, 9)], True),
            ([(0, 14)], [(0, 12), (-1, None)], True),
            ([(0, 14)], [(0, 12), (0, None)], False),
            ([(0, 14)], [(0, None)], False),
            ([(0, 14), (1, None)], [(0, None), (0, 15)], True),
            ([(0, 14), (1, None)], [(0, None), (1, 1)], False),
        ],
    )
    def test_one_with_none_since_makes_the_item_stale(self, instance, landings, digests, stale):
        write_item(instance)
        (instance.enrichment_dir / ITEM).mkdir(parents=True)
        for number, landing in enumerate(landings):
            url = f"{URL}/{number}"
            path = f"enrichment/{ITEM}/web-{work_hash(url)[:6]}.md"
            (instance.root / path).write_text("A page.\n", encoding="utf-8")
            day, at = self.when(*landing)
            ledger.append(
                instance.ledger_path,
                LedgerEntry(
                    hash=work_hash(url),
                    url=url,
                    item=ITEM,
                    kind=Kind.WEB,
                    status=Status.DONE,
                    engine="0.3.0",
                    date=day,
                    at=at,
                    path=path,
                ),
            )
        instance.digests_dir.mkdir(parents=True)
        (instance.digests_dir / f"{ITEM}.md").write_text("digested\n", encoding="utf-8")
        with instance.passes_path.open("w", encoding="utf-8") as passes:
            for digest in digests:
                day, at = self.when(*digest)
                record = {"stage": "digest", "item": ITEM, "date": day.isoformat()}
                stamped = record if at is None else {**record, "at": at.isoformat()}
                passes.write(json.dumps(stamped) + "\n")
        assert run_mod.digest_orphans(instance) == ([ITEM] if stale else [])


class TestARerunThatTookAPageAway:
    """A rerun closed with its page gone from disk took that page from the item.

    The field defect: a healing migration deleted a github output it proved
    wrong and seeded a rerun, the re-fetch met a 404, and the unit closed
    dead. The item's digest, written before pass records were kept, had been
    drawn from the deleted page, and both surfaces took the file as proof of
    a digest: the item was named nowhere, with no page left and a digest
    stating what was gone.
    """

    ALL_DEAD_REASON = TestClosedWithoutContentItems.ALL_DEAD_REASON

    def landed(self, instance: Instance, urls: list[str] | None = None) -> None:
        write_item(instance, urls=urls)
        run_mod.run(make_ctx(instance, FakeDriver()))

    def digest_without_a_pass(self, instance: Instance, item_id: str = ITEM) -> None:
        """A digest file no pass records, as sessions wrote them before passes were kept."""
        instance.digests_dir.mkdir(parents=True, exist_ok=True)
        (instance.digests_dir / f"{item_id}.md").write_text("digested\n", encoding="utf-8")

    def lose_the_page(self, instance: Instance, url: str = URL, day: datetime.date = LATER) -> str:
        """Delete the landed page and seed its rerun, as the migration did; re-fetch on ``day``."""
        gone = FakeDriver(fetch_fn=lambda _unit: Missing(evidence="HTTP 404"))
        ctx = on_day(instance, gone, day)
        done = entry_for(ctx, url)
        (instance.root / str(done.path)).unlink()
        requeued = dataclasses.replace(
            done, status=Status.QUEUED, path=None, title=None, rerun=True, via="migration-15"
        )
        ledger.append(instance.ledger_path, requeued)
        return run_mod.run(ctx)

    def test_an_all_dead_item_with_no_digest_pass_is_named_on_both_surfaces(self, instance):
        self.landed(instance)
        self.digest_without_a_pass(instance)
        report = self.lose_the_page(instance)
        assert self.ALL_DEAD_REASON in report
        assert run_mod.digest_orphans(instance) == [ITEM]
        status = run_mod.status_report(make_ctx(instance, FakeDriver()))
        assert "Digest these — 1 item" in status

    def test_recording_its_digest_pass_clears_both_surfaces(self, instance):
        self.landed(instance)
        self.digest_without_a_pass(instance)
        self.lose_the_page(instance)
        digest_item(on_day(instance, FakeDriver(), LATER))
        assert run_mod.digest_orphans(instance) == []
        report = run_mod.run(on_day(instance, FakeDriver(), LATER))
        assert self.ALL_DEAD_REASON not in report

    def test_a_pass_recorded_before_the_page_went_does_not_clear_it(self, instance):
        self.landed(instance)
        digest_item(make_ctx(instance, FakeDriver()))
        report = self.lose_the_page(instance)
        assert self.ALL_DEAD_REASON in report
        assert run_mod.digest_orphans(instance) == [ITEM]

    PAGE_LOST_REASON = "a page it held is gone since its digest — awaiting a digest without it"

    def test_an_item_with_a_page_still_standing_is_named_on_both_surfaces(self, instance):
        self.landed(instance, urls=["https://example.test/kept", URL])
        self.digest_without_a_pass(instance)
        report = " ".join(self.lose_the_page(instance).split())
        assert self.ALL_DEAD_REASON not in report  # one unit still holds its page
        assert f"**{ITEM}** ↳ {self.PAGE_LOST_REASON}" in report
        assert run_mod.digest_orphans(instance) == [ITEM]
        digest_item(on_day(instance, FakeDriver(), LATER))
        report = run_mod.run(on_day(instance, FakeDriver(), LATER))
        assert self.PAGE_LOST_REASON not in " ".join(report.split())

    def test_a_shared_page_lost_names_the_item_it_left_and_its_co_owner(self, instance):
        # The field report: the owner holds a second unit, still done; the
        # co-owner's only unit was the shared page. Both are owed a digest.
        other = "2026-08-19-another-share-9f8e7d"
        write_item(instance, other)
        self.landed(instance, urls=["https://example.test/kept", URL])
        self.digest_without_a_pass(instance)
        self.digest_without_a_pass(instance, other)
        report = " ".join(self.lose_the_page(instance).split())
        assert f"**{other}** ↳ {self.ALL_DEAD_REASON}" in report
        assert f"**{other}** ↳ {self.PAGE_LOST_REASON}" not in report  # one row, not two
        assert f"**{ITEM}** ↳ {self.PAGE_LOST_REASON}" in report

    def test_an_item_that_also_gained_material_carries_both_in_one_row(self, instance):
        kept = "https://example.test/kept"
        self.landed(instance, urls=[kept, URL])
        self.digest_without_a_pass(instance)
        ctx = on_day(instance, FakeDriver(), LATER)
        for url in (kept, URL):
            done = entry_for(ctx, url)
            if url == URL:
                (instance.root / str(done.path)).unlink()
            ledger.append(
                instance.ledger_path,
                dataclasses.replace(done, status=Status.QUEUED, path=None, title=None, rerun=True),
            )

        def fetch(unit):
            if unit.url == URL:
                return Missing(evidence="HTTP 404")
            return Content(meta={}, body="a different body " * 40)

        report = " ".join(run_mod.run(on_day(instance, FakeDriver(fetch_fn=fetch), LATER)).split())
        assert f"**{ITEM}** ↳ 1 rewritten; {self.PAGE_LOST_REASON}" in report

    def test_an_item_still_owing_a_unit_waits_for_it_as_the_backstop_does(self, instance):
        # Raw, which the ingest procedure forbids digesting: named once the
        # parked unit is settled, never before.
        parked = "https://example.test/a-js-shell"
        write_item(instance, urls=["https://example.test/kept", URL, parked])

        def fetch(unit):
            if unit.url == parked:
                return Unusable(evidence="a JS shell with no readable body")
            return Content(meta={}, body="stable prose " * 20)

        run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=fetch)))
        self.digest_without_a_pass(instance)
        report = " ".join(self.lose_the_page(instance).split())
        assert self.PAGE_LOST_REASON not in report
        assert "Not finished — 1 item stays raw" in report
        assert run_mod.digest_orphans(instance) == []
        ctx = on_day(instance, FakeDriver(), LATER)
        run_mod.mark(ctx, parked, Status.SKIPPED, reason="a JS shell nothing reads")
        report = " ".join(run_mod.run(ctx).split())
        assert f"**{ITEM}** ↳ {self.PAGE_LOST_REASON}" in report

    def test_a_ghost_items_lost_page_is_never_named_on_the_report(self, instance):
        self.landed(instance, urls=["https://example.test/kept", URL])
        self.digest_without_a_pass(instance)
        gone = FakeDriver(fetch_fn=lambda _unit: Missing(evidence="HTTP 404"))
        ctx = on_day(instance, gone, LATER)
        done = entry_for(ctx, URL)
        (instance.root / str(done.path)).unlink()
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(done, status=Status.QUEUED, path=None, title=None, rerun=True),
        )
        (instance.corpus_dir / "2026" / f"{ITEM}.md").unlink()
        report = run_mod.run(ctx)
        assert self.PAGE_LOST_REASON not in " ".join(report.split())

    def test_an_item_left_only_a_shared_page_parked_mid_rerun_is_named(self, instance):
        # The second field item: its own units closed, its one live unit a
        # page landed under the item that shared it first, blocked on a
        # rerun that still stands on that landing. Only the loss finds it.
        shared = "https://example.test/paper"
        first = "2026-08-19-a-first-share-111111"
        write_item(instance, first, urls=[shared])
        self.landed(instance, urls=[shared, URL])
        self.digest_without_a_pass(instance)
        self.digest_without_a_pass(instance, first)
        self.lose_the_page(instance)
        refused = FakeDriver(fetch_fn=lambda _unit: Refused(evidence="HTTP 429"))
        ctx = on_day(instance, refused, LATER)
        held = entry_for(ctx, shared)
        requeued = dataclasses.replace(
            held, status=Status.QUEUED, path=None, title=None, rerun=True
        )
        ledger.append(instance.ledger_path, requeued)
        run_mod.run(ctx)
        assert entry_for(ctx, shared).status is Status.BLOCKED
        assert run_mod.digest_orphans(instance) == [ITEM]

    def test_the_newest_loss_decides_not_the_first_seen(self, instance):
        second = "https://example.test/second"
        self.landed(instance, urls=[URL, second])
        self.lose_the_page(instance, second, LATER)
        digest_item(on_day(instance, FakeDriver(), datetime.date(2026, 9, 5)))
        self.lose_the_page(instance, URL, datetime.date(2026, 9, 10))
        assert run_mod.digest_orphans(instance) == [ITEM]

    def test_a_ghost_items_lost_page_is_never_listed(self, instance):
        # The unit's item has no corpus file left: lint's ghost-item finding.
        self.landed(instance)
        self.lose_the_page(instance)
        (instance.corpus_dir / "2026" / f"{ITEM}.md").unlink()
        assert run_mod.digest_orphans(instance) == []

    def retry(self, instance: Instance, day: datetime.date = LATER) -> LedgerEntry:
        """The documented retry, `enrich fetch` on the item's own URL, meeting a 404."""
        gone = FakeDriver(fetch_fn=lambda _unit: Missing(evidence="HTTP 404"))
        ctx = on_day(instance, gone, day)
        run_mod.fetch_urls(ctx, ITEM, [URL])
        return entry_for(ctx)

    def test_a_retried_unit_that_never_landed_took_nothing(self, instance):
        write_item(instance)
        run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=lambda _u: Missing(evidence="404"))))
        self.digest_without_a_pass(instance)
        entry = self.retry(instance)
        assert (entry.status, entry.rerun) == (Status.DEAD, False)  # a retry, never a rerun
        assert run_mod.digest_orphans(instance) == []

    def test_a_retry_of_a_page_already_lost_is_no_new_loss(self, instance):
        self.landed(instance)
        self.lose_the_page(instance)
        digest_item(on_day(instance, FakeDriver(), LATER))
        entry = self.retry(instance, datetime.date(2026, 9, 15))
        assert (entry.status, entry.rerun) == (Status.DEAD, False)
        assert run_mod.digest_orphans(instance) == []

    def test_a_landed_page_deleted_and_re_fetched_is_lost_through_a_compact(self, instance):
        # The keep's own note: delete the stored file first to let the failure land.
        self.landed(instance)
        self.digest_without_a_pass(instance)
        (instance.root / str(entry_for(make_ctx(instance, FakeDriver())).path)).unlink()
        entry = self.retry(instance)
        assert (entry.status, entry.rerun) == (Status.DEAD, True)
        assert run_mod.digest_orphans(instance) == [ITEM]
        run_mod.compact(make_ctx(instance, FakeDriver()))
        assert work_hash(URL) not in ledger.latest_outputs(instance.ledger_path)
        assert run_mod.digest_orphans(instance) == [ITEM]

    def test_a_migrations_lost_page_is_still_lost_after_a_compact(self, instance):
        self.landed(instance)
        self.digest_without_a_pass(instance)
        self.lose_the_page(instance)
        run_mod.compact(make_ctx(instance, FakeDriver()))
        assert work_hash(URL) not in ledger.latest_outputs(instance.ledger_path)
        assert run_mod.digest_orphans(instance) == [ITEM]

    def test_every_item_sharing_the_page_lost_it(self, instance):
        other = "2026-08-19-another-share-9f8e7d"
        write_item(instance, other)
        self.landed(instance)
        self.digest_without_a_pass(instance)
        self.digest_without_a_pass(instance, other)
        self.lose_the_page(instance)
        assert run_mod.digest_orphans(instance) == sorted([ITEM, other])

    def test_an_item_whose_units_died_on_their_first_fetch_keeps_its_older_digest(self, instance):
        # Nothing ever landed, so a digest from before pass records was drawn
        # from the owner's note and still covers the item.
        write_item(instance)
        run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=lambda _u: Missing(evidence="404"))))
        self.digest_without_a_pass(instance)
        report = run_mod.run(make_ctx(instance, FakeDriver()))
        assert self.ALL_DEAD_REASON not in report
        assert run_mod.digest_orphans(instance) == []

    def test_a_heal_that_closed_the_rerun_and_kept_its_page_took_nothing(self, instance):
        self.landed(instance)
        self.digest_without_a_pass(instance)
        TestRerun.seed_rerun(make_ctx(instance, FakeDriver()))
        run_mod.mark(
            on_day(instance, FakeDriver(), LATER),
            URL,
            Status.SKIPPED,
            reason="re-fetch blocked; the stored page stands",
        )
        assert run_mod.digest_orphans(instance) == []
        report = run_mod.run(on_day(instance, FakeDriver(), LATER))
        assert self.ALL_DEAD_REASON not in report

    def test_a_download_gone_from_disk_is_no_page(self, instance):
        # A digest naming media no longer on disk is lint's re-emit finding.
        self.landed(instance)
        self.digest_without_a_pass(instance)
        still = "https://cdn.example.test/still.jpg"
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(still),
                url=still,
                item=ITEM,
                kind=Kind.WEB,
                status=Status.SKIPPED,
                engine="0.2.0",
                date=LATER,
                job=Job.MEDIA,
                parent=work_hash(URL),
                depth=1,
                rerun=True,
                reason="the URL answers with a page, not media",
            ),
        )
        assert run_mod.digest_orphans(instance) == []


PHOTO_ITEM = "2026-08-19-photo-abc123"


class TestUndescribedMedia:
    """Media on disk owes a description — counted per item, never slot-matched."""

    def _item_dir(self, instance, item_id: str = ITEM) -> Path:
        item_dir = instance.enrichment_dir / item_id
        item_dir.mkdir(parents=True, exist_ok=True)
        return item_dir

    def _stated(self, instance, *repo_paths: str) -> list[str]:
        """The stated paths, materialized — only media on disk is countable."""
        for repo_path in repo_paths:
            path = instance.root / repo_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"bytes")
        return list(repo_paths)

    def test_stated_binaries_count_with_no_enrichment_directory(self, instance):
        media = self._stated(instance, "media/x/a.jpg", "media/x/b.pdf")
        row = run_mod.undescribed_media(instance, ITEM, media)
        assert row == {"item": ITEM, "binaries": 2, "described": 0}

    def test_a_download_in_the_enrichment_directory_counts_too(self, instance):
        # A media capture states its path; a downloaded one never reaches
        # frontmatter, so the directory is the only place it shows.
        (self._item_dir(instance) / "media-0.jpg").write_bytes(PNG_BYTES)
        assert run_mod.undescribed_media(instance, ITEM, []) == {
            "item": ITEM,
            "binaries": 1,
            "described": 0,
        }

    def test_a_stated_markdown_path_owes_a_description_too(self, instance):
        # Nothing transcribes or extracts an attached document, so the row is
        # the only thing that ever sends a session to read it.
        media = self._stated(instance, "media/x/notes.md")
        assert run_mod.undescribed_media(instance, ITEM, media) == {
            "item": ITEM,
            "binaries": 1,
            "described": 0,
        }

    def test_a_summarized_markdown_path_clears(self, instance):
        (self._item_dir(instance) / "media-0.md").write_text("what it says\n", encoding="utf-8")
        media = self._stated(instance, "media/x/notes.md")
        assert run_mod.undescribed_media(instance, ITEM, media) is None

    def test_a_stated_path_naming_no_file_counts_nothing(self, instance):
        # The phantom: a stated path no file answers to. No description
        # could ever close a row for it — not one written for something
        # else in the directory either.
        assert run_mod.undescribed_media(instance, ITEM, ["media/x/gone.jpg"]) is None
        (self._item_dir(instance) / "media-0.md").write_text("what it says\n", encoding="utf-8")
        assert run_mod.undescribed_media(instance, ITEM, ["media/x/gone.jpg"]) is None

    def test_the_stated_paths_on_disk_are_counted_beside_a_phantom(self, instance):
        media = [*self._stated(instance, "media/x/a.jpg"), "media/x/gone.jpg"]
        assert run_mod.undescribed_media(instance, ITEM, media) == {
            "item": ITEM,
            "binaries": 1,
            "described": 0,
        }

    def test_a_path_escaping_the_root_counts_nothing(self, instance):
        # It resolves to a real file, which is exactly why it is not
        # countable: seeding parks it manual and never reads it.
        outside = instance.root.parent / "secret.pdf"
        outside.write_bytes(b"%PDF-1.4 not for the corpus")
        assert run_mod.undescribed_media(instance, ITEM, [str(outside), "../secret.pdf"]) is None

    def test_an_unpulled_lfs_pointer_counts_like_any_stated_file(self, instance):
        # What counts is presence on disk, never format: the pointer is a
        # short text file where the image will be, and the description a
        # session owes it is the same one either way.
        pointer = instance.root / "media" / "x" / "scan.png"
        pointer.parent.mkdir(parents=True)
        pointer.write_text("version https://git-lfs.github.com/spec/v1\n", encoding="utf-8")
        assert run_mod.undescribed_media(instance, ITEM, ["media/x/scan.png"]) == {
            "item": ITEM,
            "binaries": 1,
            "described": 0,
        }

    def test_extraction_assets_owe_no_description(self, instance):
        # A figure lifted out of an already-extracted document is not a
        # capture: charging a description for each invents work.
        (self._item_dir(instance) / "abc123-asset-0.png").write_bytes(PNG_BYTES)
        assert run_mod.undescribed_media(instance, ITEM, []) is None

    def test_a_half_written_download_is_neither(self, instance):
        # An interrupted download's temp counted as a binary opens a row no
        # description could ever close; counted as a description it retires
        # the row the file beside it is owed.
        item_dir = self._item_dir(instance)
        (item_dir / "media-0.jpg").write_bytes(PNG_BYTES)
        (item_dir / f"media-0.jpg.abc123{atomic.TEMP_SUFFIX}").write_bytes(b"half")
        assert run_mod.undescribed_media(instance, ITEM, []) == {
            "item": ITEM,
            "binaries": 1,
            "described": 0,
        }

    def test_the_rest_of_the_enrichment_directory_is_not_counted(self, instance):
        # Every item with a fetched URL and a media download holds both
        # kinds of file in one directory, in whatever order it lists them.
        item_dir = self._item_dir(instance)
        (item_dir / "web-abc123.md").write_text("the fetched page\n", encoding="utf-8")
        (item_dir / "media-0.jpg").write_bytes(PNG_BYTES)
        (item_dir / "media-0.md").write_text("what it depicts\n", encoding="utf-8")
        media = self._stated(instance, "media/x/a.jpg")
        assert run_mod.undescribed_media(instance, ITEM, media) == {
            "item": ITEM,
            "binaries": 2,
            "described": 1,
        }

    def test_descriptions_are_counted_until_they_cover_the_media(self, instance):
        item_dir = self._item_dir(instance)
        (item_dir / "media-0.jpg").write_bytes(PNG_BYTES)
        (item_dir / "media-1.jpg").write_bytes(PNG_BYTES)
        (item_dir / "media-0.md").write_text("what the first depicts\n", encoding="utf-8")
        assert run_mod.undescribed_media(instance, ITEM, []) == {
            "item": ITEM,
            "binaries": 2,
            "described": 1,
        }
        (item_dir / "media-1.md").write_text("and the second\n", encoding="utf-8")
        assert run_mod.undescribed_media(instance, ITEM, []) is None

    def _photo_item(self, instance, files: int = 1) -> str:
        """A media capture whose files are on disk, states them, describes none."""
        media = [f"media/{PHOTO_ITEM}/photo-{n}.jpg" for n in range(files)]
        write_item(instance, PHOTO_ITEM, urls=[], kinds=["image"], media=media)
        for repo_path in media:
            path = instance.root / repo_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(PNG_BYTES)
        return PHOTO_ITEM

    def _describe(self, instance, slot: int, item_id: str = PHOTO_ITEM) -> None:
        item_dir = self._item_dir(instance, item_id)
        (item_dir / f"media-{slot}.md").write_text("what it depicts\n", encoding="utf-8")

    def test_the_run_report_names_the_item_and_its_counts(self, instance, monkeypatch):
        self._photo_item(instance, files=3)
        self._describe(instance, 0)
        captured: dict[str, dict] = {}
        rendered = run_mod.surfaces.render

        def spy(surface, payload):
            captured[surface] = dict(payload)
            return rendered(surface, payload)

        monkeypatch.setattr(run_mod.surfaces, "render", spy)
        report = run_mod.run(make_ctx(instance, FakeDriver()))
        assert captured["enrich-report"]["undescribed_media"] == [
            {"item": PHOTO_ITEM, "binaries": 3, "described": 1}
        ]
        # The section is the surface's, off that payload — never hand-drawn.
        assert "### Describe these — 1 item carries media nobody has described" in report
        assert f"- **{PHOTO_ITEM}**" in report
        assert "1 of 3 media files described" in report
        assert f"bin/dex enrich item describe {PHOTO_ITEM} --of <file>" in report

    def test_listed_though_the_item_is_enriched_and_digested(self, instance):
        # The whole point: an item whose units have all landed leaves the
        # unit-driven report, which is where its undescribed media hid.
        path = write_item(
            instance,
            PHOTO_ITEM,
            urls=[],
            kinds=["image"],
            media=self._stated(instance, f"media/{PHOTO_ITEM}/a.jpg", f"media/{PHOTO_ITEM}/b.jpg"),
        )
        self._describe(instance, 0)
        instance.digests_dir.mkdir(parents=True, exist_ok=True)
        (instance.digests_dir / f"{PHOTO_ITEM}.md").write_text("digested\n", encoding="utf-8")
        report = run_mod.run(make_ctx(instance, FakeDriver()))
        assert corpus.read_item(path).status == "enriched"
        assert "1 of 2 media files described" in report

    def test_it_persists_across_runs_until_the_description_lands(self, instance):
        self._photo_item(instance)
        ctx = make_ctx(instance, FakeDriver())
        assert "Describe these" in run_mod.run(ctx)
        assert "Describe these" in run_mod.run(ctx)
        self._describe(instance, 0)
        assert "Describe these" not in run_mod.run(ctx)

    def test_a_described_item_is_never_named(self, instance):
        self._photo_item(instance)
        self._describe(instance, 0)
        assert "Describe these" not in run_mod.run(make_ctx(instance, FakeDriver()))

    def test_an_item_with_no_media_is_never_named(self, instance):
        write_item(instance)
        assert "Describe these" not in run_mod.run(make_ctx(instance, FakeDriver()))

    def test_only_the_full_run_carries_the_queue(self, instance):
        # A transcribe drain or a promotion reports on the units it moved;
        # the standing queue belongs to the run and to `enrich status`.
        self._photo_item(instance)
        report = run_mod.run_transcribe(make_ctx(instance, FakeDriver()))
        assert "Describe these" not in report

    def test_the_standing_listing_appears_and_clears_on_the_same_rule(self, instance):
        self._photo_item(instance, files=2)
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.status_report(ctx)
        assert "### Describe these — 1 item carries media nobody has described" in report
        assert "0 of 2 media files described" in report
        self._describe(instance, 0)
        self._describe(instance, 1)
        assert "Describe these" not in run_mod.status_report(ctx)

    def test_an_unreadable_corpus_item_makes_no_row_and_stops_nothing(self, instance):
        # Naming it is seeding's job and lint's; this listing states no
        # media for a file it could not read — and keeps walking, or one
        # corrupt item hides every describe row sorting behind it.
        (instance.corpus_dir / "2026").mkdir(parents=True, exist_ok=True)
        (instance.corpus_dir / "2026" / "2026-08-19-aaa-000000.md").write_text("not an item\n")
        self._photo_item(instance)
        assert run_mod.items_owing_descriptions(instance) == [
            {"item": PHOTO_ITEM, "binaries": 1, "described": 0}
        ]


ALPHA = "2026-08-19-alpha-111111"
BRAVO = "2026-08-19-bravo-222222"
OLD_ITEM = "2026-08-19-old-slug-55ad7b"
NEW_ITEM = "2026-08-19-new-slug-55ad7b"


class TestOwnershipIsTheCorpusAnswer:
    """Who owns a unit is asked of the corpus, never of the stored string.

    A ledger line's ``item`` is the attribution as of the day it was
    written, and migration 1 carries a stated item verbatim — so an item
    renamed since then has every one of its lines naming an id no corpus
    file answers to, and an ``exclude`` that keeps a line another live item
    claims leaves it naming the purged one.

    Asked on the way in AND on the way out: every reader resolves the work
    to the live item, and so does every write, so the stored string is
    never healed. A stale ``item`` on an old line is history.
    """

    def _renamed(self, instance, **fields) -> Path:
        """One item, renamed since its only ledger line was written."""
        path = write_item(instance, NEW_ITEM)
        out = instance.enrichment_dir / NEW_ITEM / f"web-{work_hash(URL)[:6]}.md"
        out.parent.mkdir(parents=True)
        out.write_text(f"---\nurl: {URL}\nfetched: '2026-08-01'\n---\n\nthe body\n")
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=OLD_ITEM,
                kind=Kind.WEB,
                engine="0.2.0",
                date=datetime.date(2026, 8, 1),
                **fields,
            ),
        )
        return path

    def _waiting(self, instance) -> Path:
        return self._renamed(
            instance, status=Status.WAITING, needs=Need.TRANSCRIBE, reason="no captions"
        )

    def test_a_cognitive_units_pointer_names_the_live_id_on_every_surface(self, instance):
        # The cognitive row is the manual-work pointer. Run report and lint
        # spelled the stored string while `enrich status` resolved the
        # owner, so one unit carried two ids across the surfaces — and the
        # pointer sent the session into enrichment/<dead-id>/, a directory
        # the rename moved away.
        self._renamed(instance, status=Status.WAITING, needs=Need.OCR, reason="scanned pages")
        ctx = make_ctx(
            instance, FakeDriver(), capabilities=Capabilities(transcribers=(), extractors=())
        )
        run_report = run_mod.run(ctx)
        status = run_mod.status_report(ctx, item_id=NEW_ITEM)
        (instance.state_dir / "taxonomy.json").write_text('{"topics": {}, "entities": {}}')
        lint_report = run_lint(
            instance, is_cognitive=lambda _need, _fmt=None: True, today=lambda: TODAY, write=False
        ).report
        assert f"**{NEW_ITEM}** · `ocr`" in run_report
        assert f"**{NEW_ITEM}** · `ocr`" in lint_report
        assert URL in status  # enrich status: the same unit, under the same id
        for report in (run_report, lint_report):
            assert f"{OLD_ITEM}** · `ocr`" not in report

    def test_a_renamed_item_owing_work_is_never_written_enriched(self, instance):
        # The whole point of deriving status from the ledger: an item
        # holding a waiting unit is raw, whatever id the line spells.
        path = self._waiting(instance)
        run_mod.run(make_ctx(instance, FakeDriver()))
        assert corpus.read_item(path).status == "raw"

    def test_the_renamed_items_work_shows_on_its_own_status_view(self, instance):
        self._waiting(instance)
        report = run_mod.status_report(make_ctx(instance, FakeDriver()), item_id=NEW_ITEM)
        assert "No ledger work units" not in report  # it has one, under a dead id
        assert URL in report
        assert "no captions" in report

    def test_a_renamed_item_owing_work_is_not_a_digest_orphan(self, instance):
        # It derives raw, and a raw item is one the ingest procedure
        # forbids digesting — listing it names work nobody may do.
        self._waiting(instance)
        assert run_mod.digest_orphans(instance) == []

    def test_the_stale_line_is_left_exactly_as_it_was_written(self, instance):
        # Ownership is a question the readers and the write path both ask
        # of the corpus, so the stored string never has to be healed — and
        # a run that does no work on a unit writes no line for it. A stale
        # `item` is historical attribution, and history is not repaired.
        self._waiting(instance)
        before = instance.ledger_path.read_text(encoding="utf-8")
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        assert instance.ledger_path.read_text(encoding="utf-8") == before
        assert entry_for(ctx).item == OLD_ITEM

    def test_the_renamed_items_unit_drains_into_the_live_items_enrichment(self, instance):
        # The write path asks the same question the readers ask: without it
        # `record_outcome` carries the dead id forward and `_write_output`
        # lands the file in `enrichment/<dead-id>/`, where the item that
        # owes the work cannot list it.
        self._renamed(instance, status=Status.QUEUED)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        entry = entry_for(ctx)
        assert entry.item == NEW_ITEM
        assert entry.path == f"enrichment/{NEW_ITEM}/web-{entry.hash[:6]}.md"
        assert not (instance.enrichment_dir / OLD_ITEM).exists()

    def test_a_content_emits_media_children_are_born_on_the_live_item(self, instance):
        # Same question the outputs answer, asked of the children a done
        # unit spawns: the drained line still spells the dead id, so the
        # emit reads the line the outcome just wrote.
        self._renamed(instance, status=Status.QUEUED)
        photo = "https://cdn.example.test/photo.png"
        transport = FakeTransport(
            {photo: HttpResponse(status=200, content_type="image/png", body=b"png")}
        )
        driver = FakeDriver(fetch_fn=lambda _unit: Content(meta={}, body="b" * 400, media=[photo]))
        run_mod.run(make_ctx(instance, driver, transport=transport))
        child = ledger.load(instance.ledger_path)[work_hash(photo)]
        assert child.item == NEW_ITEM
        assert child.status is Status.DONE

    def test_a_parks_media_children_are_born_on_the_live_item(self, instance):
        # The park's media stage reads the line the outcome just wrote, not
        # the drained one: the drained line still spells the dead id, and a
        # child born from it would carry the rename's casualty onto a unit
        # written this run.
        self._renamed(instance, status=Status.QUEUED)
        still = "https://cdn.example.test/still.png"
        transport = FakeTransport(
            {still: HttpResponse(status=200, content_type="image/png", body=b"png")}
        )
        driver = FakeDriver(
            fetch_fn=lambda _unit: NeedsCapability(
                need=Need.TRANSCRIBE, media=[still], reason="video awaits transcription"
            )
        )
        run_mod.run(make_ctx(instance, driver, transport=transport))
        child = ledger.load(instance.ledger_path)[work_hash(still)]
        assert child.item == NEW_ITEM
        assert child.status is Status.DONE

    def test_a_child_promoted_under_a_stale_parent_lands_on_the_live_item(self, instance):
        # A promotion names its parent by hash, and that line still spells
        # the dead id — so the dead id would propagate onto units written
        # this run, not just be carried on old ones.
        self._renamed(instance, status=Status.QUEUED)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        child = "https://example.test/harvested"
        run_mod.fetch_urls(ctx, NEW_ITEM, [child], parent=work_hash(URL))
        entry = ledger.load(instance.ledger_path)[work_hash(child)]
        assert entry.item == NEW_ITEM
        assert entry.path == f"enrichment/{NEW_ITEM}/web-{entry.hash[:6]}.md"

    def test_fetch_into_a_renamed_item_finds_its_primary_unit(self, instance):
        # `enrich fetch <live-id> <url>` with no --parent scans for the
        # item's depth-0 unit, which spells the dead id. Scanned on the
        # stored string it aborted "no primary work unit — pass --parent
        # <hash> explicitly", both implied causes false, for every renamed
        # item forever.
        self._renamed(instance, status=Status.DONE, path=f"enrichment/{NEW_ITEM}/web-x.md")
        ctx = make_ctx(instance, FakeDriver())
        child = "https://example.test/docs"
        run_mod.fetch_urls(ctx, NEW_ITEM, [child])
        entry = ledger.load(instance.ledger_path)[work_hash(child)]
        assert entry.item == NEW_ITEM
        assert entry.parent == work_hash(URL)  # the item's own primary unit
        assert entry.depth == 1
        assert entry.status is Status.DONE

    def test_refetching_a_renamed_items_own_url_requeues_in_place(self, instance):
        # The held line spells the dead id, so comparing the stored string
        # refused the item's OWN unit as another item's ("already enriches
        # under item <dead-id>") — the requeue-in-place route unreachable
        # for every pre-rename unit.
        self._renamed(instance, status=Status.DONE, path=f"enrichment/{NEW_ITEM}/web-x.md")
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.fetch_urls(ctx, NEW_ITEM, [URL])
        assert "already enriches" not in report
        entry = entry_for(ctx)
        assert entry.item == NEW_ITEM
        assert entry.status is Status.DONE
        assert entry.rerun is True  # requeued in place, then drained
        assert entry.parent is None  # never re-parented under itself

    def test_the_requeued_line_itself_is_written_under_the_live_id(self, instance):
        # The transient QUEUED line is a write like any other. Carried from
        # the held line it spelled the dead id — superseded by the drain's
        # outcome in the same run, but standing alone if the run dies
        # between the requeue and the drain.
        self._renamed(instance, status=Status.DONE, path=f"enrichment/{NEW_ITEM}/web-x.md")
        ctx = make_ctx(instance, FakeDriver())
        run_mod.fetch_urls(ctx, NEW_ITEM, [URL])
        queued = [
            json.loads(line)
            for line in instance.ledger_path.read_text().split("\n")
            if line.strip() and json.loads(line).get("status") == "queued"
        ]
        assert [line["item"] for line in queued] == [NEW_ITEM]

    def test_another_items_fetch_of_a_dead_pre_rename_unit_lands_under_the_live_id(self, instance):
        # Taken from the stored string, the owner is an id no corpus file
        # answers to: the page would land in `enrichment/<dead-id>/`, where
        # the renamed item cannot see it, and the note would name that id.
        write_item(instance, NEW_ITEM)
        write_item(instance, BRAVO, urls=["https://example.test/bravo"])
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=OLD_ITEM,
                kind=Kind.WEB,
                status=Status.DEAD,
                engine="0.0.1",
                date=datetime.date(2026, 8, 1),
            ),
        )
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.fetch_urls(ctx, BRAVO, [URL])
        entry = entry_for(ctx)
        assert (entry.item, entry.status) == (NEW_ITEM, Status.DONE)
        assert entry.path == f"enrichment/{NEW_ITEM}/web-{entry.hash[:6]}.md"
        assert not (instance.enrichment_dir / OLD_ITEM).exists()
        flat = " ".join(report.split())
        assert f"fetched again under item {NEW_ITEM}," in flat
        assert OLD_ITEM not in flat

    def _spent_budget(self, instance) -> RunContext:
        """The item's 12-URL budget, spent entirely under the old id."""
        self._renamed(instance, status=Status.DONE, path=f"enrichment/{NEW_ITEM}/web-x.md")
        for n in range(MAX_URLS_PER_ITEM - 1):
            url = f"https://example.test/deep{n}"
            ledger.append(
                instance.ledger_path,
                LedgerEntry(
                    hash=work_hash(url),
                    url=url,
                    item=OLD_ITEM,
                    kind=Kind.WEB,
                    status=Status.DONE,
                    engine="0.2.0",
                    date=datetime.date(2026, 8, 1),
                    via="harvest",
                    parent=work_hash(URL),
                    depth=1,
                ),
            )
        return make_ctx(instance, FakeDriver())

    def test_the_url_budget_spans_a_rename(self, instance):
        # The cap counts the entries the item OWNS. Counted on the stored
        # string the live id owns nothing, ever, so a renamed item's budget
        # restarted from zero — unbounded fetches, no cap fire, and the
        # health check's drift reading silenced with it.
        ctx = self._spent_budget(instance)
        extra = "https://example.test/extra"
        run_mod.fetch_urls(ctx, NEW_ITEM, [extra])
        refused = ledger.load(instance.ledger_path)[work_hash(extra)]
        assert refused.status is Status.SKIPPED
        assert refused.cap is Cap.URL_REQUESTED
        assert "url cap" in (refused.reason or "")

    def test_the_url_budget_spanning_a_rename_still_honors_force(self, instance):
        # --force is the deliberate route past the URL bound, rename or not.
        ctx = self._spent_budget(instance)
        extra = "https://example.test/extra"
        run_mod.fetch_urls(ctx, NEW_ITEM, [extra], force=True)
        entry = ledger.load(instance.ledger_path)[work_hash(extra)]
        assert entry.status is Status.DONE
        assert entry.item == NEW_ITEM

    def test_a_renamed_items_unit_reaches_its_driver_under_the_live_id(self, instance):
        # `WorkUnit.item` is what a driver has to reason about the item with
        # — the thread walk-up and the harvest subject rule both read it —
        # and a dead id answers no question a driver can ask.
        self._renamed(instance, status=Status.QUEUED)
        driver = FakeDriver()
        run_mod.run(make_ctx(instance, driver))
        assert [unit.item for unit in driver.fetched] == [NEW_ITEM]

    def test_a_renamed_items_redetected_unit_is_corrected_under_the_live_id(self, instance):
        # The superseding line a mid-fetch kind discovery writes is a line
        # like any other, and it is written before any outcome resolves the
        # attribution for it.
        self._renamed(instance, status=Status.QUEUED)
        driver = FakeDriver(fetch_fn=lambda _unit: Redetected(kind=Kind.PODCAST))
        run_mod.run(make_ctx(instance, driver))
        sniffed = [
            json.loads(line)
            for line in instance.ledger_path.read_text().split("\n")
            if line.strip() and json.loads(line).get("via") == "sniff"
        ]
        assert sniffed[0]["status"] == "queued"  # the correction, ahead of its outcome
        assert sniffed[0]["item"] == NEW_ITEM

    def test_a_unit_two_live_items_share_keeps_the_id_its_line_carries(self, instance):
        # Both claim the work, so ownership has two answers and the line's
        # own is one of them. Taking the first would move the output between
        # two live items run to run, on nothing but id order.
        write_item(instance, ALPHA)
        write_item(instance, BRAVO)
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=BRAVO,  # the later id: alpha would win an ordered pick
                kind=Kind.WEB,
                status=Status.QUEUED,
                engine="0.2.0",
                date=datetime.date(2026, 8, 1),
            ),
        )
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        entry = entry_for(ctx)
        assert entry.item == BRAVO
        assert entry.path == f"enrichment/{BRAVO}/web-{entry.hash[:6]}.md"

    def _media_unit(self, instance, url: str, item_id: str, parent: str) -> None:
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(url),
                url=url,
                item=item_id,
                kind=Kind.WEB,
                status=Status.QUEUED,
                engine="0.2.0",
                date=datetime.date(2026, 8, 1),
                job=Job.MEDIA,
                parent=parent,
                depth=1,
            ),
        )

    def test_a_renamed_items_media_downloads_into_the_live_items_directory(self, instance):
        # A media unit redrained from a previous run comes off the ledger
        # carrying whatever id its line was written under, so this is the
        # one download path the parent's corrected line does not cover.
        self._renamed(instance, status=Status.DONE, path=f"enrichment/{NEW_ITEM}/web-x.md")
        hero = "https://example.test/hero.png"
        self._media_unit(instance, hero, OLD_ITEM, work_hash(URL))
        transport = FakeTransport(
            {hero: HttpResponse(status=200, content_type="image/png", body=b"png")}
        )
        run_mod.run(make_ctx(instance, FakeDriver(), transport=transport))
        entry = ledger.load(instance.ledger_path)[work_hash(hero)]
        assert entry.item == NEW_ITEM
        assert entry.path == f"enrichment/{NEW_ITEM}/media-0.png"
        assert (instance.root / entry.path).read_bytes() == b"png"

    def _landed_media(self, instance, url: str, item_id: str, slot: int, body: bytes) -> None:
        """A media unit that landed before the rename, its file moved with it."""
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(url),
                url=url,
                item=item_id,
                kind=Kind.WEB,
                status=Status.DONE,
                engine="0.2.0",
                date=datetime.date(2026, 8, 1),
                job=Job.MEDIA,
                parent=work_hash(URL),
                depth=1,
                path=f"enrichment/{item_id}/media-{slot}.png",
            ),
        )
        out = instance.enrichment_dir / NEW_ITEM / f"media-{slot}.png"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(body)

    def test_a_new_media_unit_never_takes_a_landed_siblings_slot(self, instance):
        # A sibling's recorded path claims its slot, and the item is the
        # OWNING one on both sides. Asked of the stored string, a sibling
        # that landed before the rename is invisible to a unit ledgered
        # after it, which then takes slot 0 and overwrites the sibling's
        # file in place.
        self._renamed(instance, status=Status.DONE, path=f"enrichment/{NEW_ITEM}/web-x.md")
        landed, fresh = "https://example.test/a.png", "https://example.test/b.png"
        self._landed_media(instance, landed, OLD_ITEM, 0, b"first")
        self._media_unit(instance, fresh, NEW_ITEM, work_hash(URL))
        transport = FakeTransport(
            {fresh: HttpResponse(status=200, content_type="image/png", body=b"second")}
        )
        run_mod.run(make_ctx(instance, FakeDriver(), transport=transport))
        item_dir = instance.enrichment_dir / NEW_ITEM
        assert (item_dir / "media-0.png").read_bytes() == b"first"
        assert (item_dir / "media-1.png").read_bytes() == b"second"

    def test_the_media_cap_counts_the_live_items_files(self, instance):
        # The cap counts media-family files that EXIST, in the directory the
        # download would land in. Counted in the dead id's directory it
        # finds nothing there, ever, and a renamed item's media budget
        # becomes unbounded.
        self._renamed(instance, status=Status.DONE, path=f"enrichment/{NEW_ITEM}/web-x.md")
        item_dir = instance.enrichment_dir / NEW_ITEM
        for slot in range(4):  # MEDIA_MAX_FILES, all landed before the rename
            self._landed_media(instance, f"https://example.test/{slot}.png", OLD_ITEM, slot, b"png")
        fifth = "https://example.test/fifth.png"
        self._media_unit(instance, fifth, OLD_ITEM, work_hash(URL))
        transport = FakeTransport(
            {fifth: HttpResponse(status=200, content_type="image/png", body=b"png")}
        )
        run_mod.run(make_ctx(instance, FakeDriver(), transport=transport))
        entry = ledger.load(instance.ledger_path)[work_hash(fifth)]
        assert entry.status is Status.SKIPPED
        assert "media cap" in str(entry.reason)
        assert sorted(p.name for p in item_dir.glob("media-*")) == [
            f"media-{slot}.png" for slot in range(4)
        ]

    def test_mark_drops_a_superseded_output_beside_its_replacement(self, instance):
        # The stale file leaves from the directory the replacement is in.
        # Read off the line's stored item instead, the search runs in a
        # directory a rename left empty and the item keeps two files for
        # one unit, serving the pre-correction view to the digest forever.
        self._renamed(instance, status=Status.DONE, path=f"enrichment/{NEW_ITEM}/web-x.md")
        unit_hash = work_hash(URL)
        item_dir = instance.enrichment_dir / NEW_ITEM
        stale = item_dir / f"podcast-{unit_hash[:6]}.md"
        stale.write_text(f"---\nurl: {URL}\nfetched: '2026-08-01'\n---\n\nold\n")
        fresh = item_dir / f"web-{unit_hash[:6]}.md"
        fresh.write_text(f"---\nurl: {URL}\nfetched: '2026-08-02'\n---\n\nnew\n")
        run_mod.mark(
            make_ctx(instance, FakeDriver()),
            URL,
            Status.DONE,
            path=f"enrichment/{NEW_ITEM}/{fresh.name}",
        )
        assert not stale.exists()
        assert fresh.exists()

    def _drained_then_renamed(
        self, instance, *, assets=(), media=(), children=(), move_enrichment: bool = True
    ) -> FakeTransport:
        """A real drain under the old id, then the rename that moves it all.

        The state a run meets after a rename is whatever the drain left —
        so it is the drain that builds it here, not a hand-written line.
        ``children`` are promoted with ``enrich fetch`` before the rename,
        exactly as a session deepens an item — harvested depth-1 units
        whose hashes no frontmatter ever lists.
        ``move_enrichment=False`` is the interrupted rename: a rename is
        judgment work a session does in steps, and one interrupted between
        the corpus file and the enrichment directory leaves exactly that.
        """
        write_item(instance, OLD_ITEM)
        transport = FakeTransport(
            {url: HttpResponse(status=200, content_type="image/png", body=b"png") for url in media}
        )

        def fetch(_unit):
            return Content(
                meta={"title": "t"}, body="b" * 400, media=list(media), assets=list(assets)
            )

        run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=fetch), transport=transport))
        if children:
            run_mod.fetch_urls(
                make_ctx(instance, FakeDriver(fetch_fn=fetch), transport=transport),
                OLD_ITEM,
                list(children),
            )
        old = instance.corpus_dir / "2026" / f"{OLD_ITEM}.md"
        item = corpus.read_item(old)
        corpus.write_item(
            instance.corpus_dir / "2026" / f"{NEW_ITEM}.md", dataclasses.replace(item, id=NEW_ITEM)
        )
        old.unlink()
        if move_enrichment:
            (instance.enrichment_dir / OLD_ITEM).rename(instance.enrichment_dir / NEW_ITEM)
        return transport

    def test_a_rename_carried_through_leaves_nothing_to_repair(self, instance):
        # Corpus file and enrichment directory both moved. Every line still
        # names the old id and every one of them is history: the outputs are
        # under the live item, its listing and status derive from them, and
        # neither output check has anything to say. Only the ghost row
        # shows, saying what is true — the id on the line was renamed away.
        self._drained_then_renamed(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        entry = entry_for(ctx)
        assert entry.item == OLD_ITEM
        assert entry.path == f"enrichment/{OLD_ITEM}/web-{entry.hash[:6]}.md"
        item = corpus.read_item(instance.corpus_dir / "2026" / f"{NEW_ITEM}.md")
        assert item.status == "enriched"
        assert item.enrichment == [f"web-{entry.hash[:6]}.md"]
        report = self._lint(instance)
        assert f"**{OLD_ITEM}** — 1 entry (renamed — {NEW_ITEM} lists this work)" in report
        assert "done entries whose output file is gone from disk — none" in report
        assert "done entries whose output sits under another item's directory — none" in report

    def test_an_interrupted_rename_does_not_become_invisible(self, instance):
        # The corpus file moved and the enrichment directory did not. The
        # item owes nothing, so it derives `enriched` and is not stuck; but
        # its own directory is empty and its listing says so, and no run
        # surface says why. Moving files is not the drain's business; naming
        # the state is lint's, and the state must stay named — against the
        # live id, which is the one with an empty directory.
        self._drained_then_renamed(instance, move_enrichment=False)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        entry = entry_for(ctx)
        assert entry.item == OLD_ITEM
        assert entry.status is Status.DONE
        assert entry.path == f"enrichment/{OLD_ITEM}/web-{entry.hash[:6]}.md"
        item = corpus.read_item(instance.corpus_dir / "2026" / f"{NEW_ITEM}.md")
        assert item.enrichment == []  # the file is not in its directory
        report = self._lint(instance)
        assert f"**{OLD_ITEM}** — 1 entry (renamed — {NEW_ITEM} lists this work)" in report
        assert "done entries whose output sits under another item's directory — **1**" in report
        assert f"**{NEW_ITEM}** → `enrichment/{OLD_ITEM}/web-{entry.hash[:6]}.md`" in report

    def _lint(self, instance) -> str:
        (instance.state_dir / "taxonomy.json").write_text('{"topics": {}, "entities": {}}')
        return run_lint(
            instance, is_cognitive=lambda _need, _fmt=None: False, today=lambda: TODAY, write=False
        ).report

    CHILD = "https://example.test/harvested-doc"
    HERO = "https://example.test/hero.png"

    def test_a_completed_rename_resolves_the_whole_family_to_the_live_id(self, instance):
        # The driven scenario, whole: an item with a harvested child
        # (enrich fetch, depth 1) and a media unit, renamed per the skills
        # — corpus file moved with its id field updated, enrichment
        # directory moved, ledger untouched. The children's hashes appear
        # in no frontmatter, so their only corpus answer travels through
        # the parent chain; read off `urls:` hashing alone they were
        # "unclaimed work" whose outputs were "gone from disk" — advice
        # that pointed at deleting live state, standing forever.
        self._drained_then_renamed(instance, media=[self.HERO], children=[self.CHILD])
        report = self._lint(instance)
        assert "ledger items with no corpus file — **1**" in report
        assert f"**{OLD_ITEM}** — 3 entries (renamed — {NEW_ITEM} lists this work)" in report
        assert "no exclusions.tsv record" not in report
        assert "done entries whose output file is gone from disk — none" in report
        assert "done entries whose output sits under another item's directory — none" in report

    def test_a_completed_renames_status_view_carries_the_whole_family(self, instance):
        self._drained_then_renamed(instance, media=[self.HERO], children=[self.CHILD])
        status = run_mod.status_report(make_ctx(instance, FakeDriver()), item_id=NEW_ITEM)
        for url in (URL, self.CHILD, self.HERO):
            assert url in status

    def test_the_digest_backstop_attributes_the_renamed_family_once(self, instance):
        self._drained_then_renamed(instance, media=[self.HERO], children=[self.CHILD])
        assert run_mod.digest_orphans(instance) == [NEW_ITEM]  # once, under the live id

    def test_a_pre_rename_digest_still_covers_the_live_item(self, instance):
        # The skills' rename moves the corpus file and the enrichment
        # directory; state/digests/<old-id>.md stays where it was written.
        # Resolved by shortid it still covers the item — asking for the
        # live id's filename re-listed the item as owing a digest already
        # recorded, and the re-digest that answered it left a ninth digest
        # beside eight items, named on no surface, forever.
        self._drained_then_renamed(instance)
        instance.digests_dir.mkdir(parents=True, exist_ok=True)
        (instance.digests_dir / f"{OLD_ITEM}.md").write_text("digested\n", encoding="utf-8")
        run_mod.record_pass(make_ctx(instance, FakeDriver()), OLD_ITEM, "digest")
        assert run_mod.digest_orphans(instance) == []

    def test_a_pass_under_a_pre_rename_id_refreshes_the_live_item(self, instance):
        # The record keeps the id as given — its readers resolve it — but
        # the refresh has to reach the item that exists: refreshing the
        # given id found no corpus file and silently left the live item
        # stale, exactly the state the refresh exists to end.
        path = write_item(instance, NEW_ITEM, urls=[], kinds=["image"])
        item_dir = instance.enrichment_dir / NEW_ITEM
        item_dir.mkdir(parents=True)
        (item_dir / "media-0.md").write_text("described by hand\n", encoding="utf-8")
        run_mod.record_pass(make_ctx(instance, FakeDriver()), OLD_ITEM, "digest")
        item = corpus.read_item(path)
        assert (item.status, item.enrichment) == ("enriched", ["media-0.md"])
        record = json.loads(instance.passes_path.read_text(encoding="utf-8").splitlines()[0])
        assert record["item"] == OLD_ITEM  # as given, never rewritten

    def test_a_pre_rename_digest_gone_stale_is_still_stale(self, instance):
        # The other direction: enrichment lands AFTER the rename, so the
        # old digest is genuinely stale. The pass record names the old id,
        # and unresolved it dated nothing — the staleness reading went
        # silent exactly when it had something to say.
        self._drained_then_renamed(instance)
        instance.digests_dir.mkdir(parents=True, exist_ok=True)
        (instance.digests_dir / f"{OLD_ITEM}.md").write_text("digested\n", encoding="utf-8")
        run_mod.record_pass(make_ctx(instance, FakeDriver()), OLD_ITEM, "digest")
        later = on_day(instance, FakeDriver(), datetime.date(2026, 8, 22))
        run_mod.fetch_urls(later, NEW_ITEM, [URL])
        assert run_mod.digest_orphans(instance) == [NEW_ITEM]

    def test_the_newest_pass_across_a_rename_decides_whatever_the_file_order(self, instance):
        # A union merge writes two machines' pass lines in git's order, so
        # the pass recorded last need not be the last line.
        self._drained_then_renamed(instance)
        instance.digests_dir.mkdir(parents=True, exist_ok=True)
        (instance.digests_dir / f"{NEW_ITEM}.md").write_text("digested\n", encoding="utf-8")
        later = datetime.date(2026, 8, 22)
        run_mod.fetch_urls(make_ctx(instance, FakeDriver(), today=lambda: later), NEW_ITEM, [URL])
        instance.passes_path.write_text(
            "".join(
                json.dumps({"stage": "digest", "item": item_id, "date": day}) + "\n"
                for item_id, day in ((OLD_ITEM, "2026-08-23"), (NEW_ITEM, "2026-08-21"))
            ),
            encoding="utf-8",
        )
        assert run_mod.digest_orphans(instance) == []

    def test_write_time_marks_land_under_the_live_owner(self, instance):
        # `mark` is a write like any other: healed on the stored string it
        # re-records a renamed item's unit under the dead id, and the
        # superseded-output drop searches a directory the rename moved.
        self._drained_then_renamed(instance, children=[self.CHILD])
        run_mod.mark(
            make_ctx(instance, FakeDriver()),
            self.CHILD,
            Status.MANUAL,
            reason="superseded by the live copy",
        )
        entry = ledger.load(instance.ledger_path)[work_hash(self.CHILD)]
        assert entry.item == NEW_ITEM
        assert entry.status is Status.MANUAL

    def test_an_extraction_asset_that_moved_with_the_item_is_never_re_fetched(self, instance):
        # A `job: asset` unit's work key is a repo path, not a URL,
        # so anything that queues one for a fetch can only ever raise: the
        # unit sat in `error`, holding the item `raw` out of digest and wiki
        # forever, with the asset on disk under the new name the whole time.
        # Nothing re-derives an output name now, so nothing judges it lost.
        self._drained_then_renamed(instance, assets=[Asset(data=b"png-bytes", suggested_ext="png")])
        driver = FakeDriver()
        run_mod.run(make_ctx(instance, driver))
        asset = next(e for e in ledger.load(instance.ledger_path).values() if e.job is Job.ASSET)
        assert asset.status is Status.DONE
        assert (
            instance.enrichment_dir / NEW_ITEM / f"{work_hash(URL)[:6]}-asset-0.png"
        ).read_bytes() == b"png-bytes"
        assert driver.fetched == []  # nothing was requeued, so nothing re-fetched
        item = corpus.read_item(instance.corpus_dir / "2026" / f"{NEW_ITEM}.md")
        assert item.status == "enriched"

    def test_a_media_download_that_moved_with_the_item_is_not_re_downloaded(self, instance):
        # The milder half of the same case: a file that moved with the item
        # was re-fetched and reported as new material.
        hero = "https://example.test/hero.png"
        transport = self._drained_then_renamed(instance, media=[hero])
        transport.calls.clear()
        run_mod.run(make_ctx(instance, FakeDriver(), transport=transport))
        entry = ledger.load(instance.ledger_path)[work_hash(hero)]
        assert entry.status is Status.DONE
        assert (instance.enrichment_dir / NEW_ITEM / "media-0.png").is_file()
        assert transport.calls == []

    def test_a_renamed_items_error_line_keeps_its_retry_on_a_newer_engine(self, instance):
        # `is_drainable` retries an `error` once per newer engine. Nothing
        # re-stamps the line before the drain builds its queue, so the run
        # that meets the rename is the run that rescues the unit — sharpest
        # right after a sync, where migration 1 stamps old lines `0.0.1`.
        self._renamed(instance, status=Status.ERROR, error="ValueError: boom")
        driver = FakeDriver()
        ctx = make_ctx(instance, driver, engine_version="0.3.0")
        run_mod.run(ctx)
        assert [unit.url for unit in driver.fetched] == [URL]  # the rescue run rescued it
        entry = entry_for(ctx)
        assert entry.item == NEW_ITEM
        assert entry.status is Status.DONE

    def test_a_unit_no_live_item_claims_is_written_under_the_id_it_carries(self, instance):
        # Ownership resolves to a live corpus item or it does not resolve;
        # nobody gets clever rescuing a dead item's work, so the write path
        # falls back exactly as the read side does.
        self._renamed(instance, status=Status.QUEUED)
        (instance.corpus_dir / "2026" / f"{NEW_ITEM}.md").unlink()
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        entry = entry_for(ctx)
        assert entry.item == OLD_ITEM
        assert entry.path == f"enrichment/{OLD_ITEM}/web-{entry.hash[:6]}.md"

    def _shared_then_excluded(self, instance) -> RunContext:
        """Two items on one URL; the one the ledger line names is purged."""
        write_item(instance, ALPHA)
        write_item(instance, BRAVO)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)  # alpha wins the dedupe, so the line names alpha
        run_exclude(
            instance,
            [{"id": ALPHA, "reason": "out of scope"}],
            today=lambda: TODAY,
            now=lambda: NOW,
            version=lambda: "0.2.0",
        )
        return ctx

    def test_the_survivors_url_is_fetched_after_its_twin_is_excluded(self, instance):
        # `exclude` rightly keeps the line — bravo still claims the work —
        # but deletes the enrichment with alpha, leaving a `done` hash whose
        # product is gone and which seeding's short-circuit never revisits.
        ctx = self._shared_then_excluded(instance)
        assert not (instance.enrichment_dir / BRAVO).exists()
        run_mod.run(ctx)
        entry = entry_for(ctx)
        assert entry.item == BRAVO
        assert entry.status is Status.DONE
        assert entry.path == f"enrichment/{BRAVO}/web-{entry.hash[:6]}.md"
        assert (instance.root / entry.path).is_file()

    def test_the_survivor_is_not_reported_as_a_no_source_item(self, instance):
        # bravo lists a URL; "no-source item — awaiting description" says
        # the opposite of what its own frontmatter says.
        ctx = self._shared_then_excluded(instance)
        assert "no-source item" not in run_mod.run(ctx)

    def test_a_live_twin_sharing_the_url_is_not_a_no_source_item(self, instance):
        # The same rule with no exclusion anywhere — the case the survivor
        # test cannot pin, because there `exclude` re-queues the stranded
        # landing and the run rewrites it under bravo. Here alpha is alive
        # and keeps the line, so "has this item any units" can only be
        # answered by the corpus.
        write_item(instance, ALPHA)
        write_item(instance, BRAVO)
        report = run_mod.run(make_ctx(instance, FakeDriver()))
        assert "no-source item" not in report

    def test_the_shape_of_what_is_missing_counts_a_shared_unit_too(self, instance):
        # bravo's two units are one line naming bravo and one naming alpha,
        # and the report's shape has to be read off the same map its `raw`
        # is — "0 of 1 landed" for an item that owes two says the ledger
        # holds less of bravo's work than it does.
        second = "https://example.test/second"
        write_item(instance, ALPHA)
        write_item(instance, BRAVO, urls=[URL, second])

        def fetch(unit):
            if unit.url == second:
                return Content(meta={"title": "t"}, body="body " * 30)
            return NeedsCapability(need=Need.TRANSCRIBE, reason="no captions")

        report = run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=fetch)))
        flat = " ".join(report.split())
        assert f"**{BRAVO}** ↳ 1 of 2 units landed — 1 waiting on transcription" in flat

    def test_the_staleness_backstop_reads_a_renamed_items_landing_date(self, instance):
        # `_last_enriched` keyed on the stored string files the landing date
        # under a dead id, so the renamed item has no date to compare and
        # the interrupted-session backstop — the one surface that catches
        # "enriched, never digested" — quietly stops naming it.
        self._renamed(
            instance,
            status=Status.DONE,
            path=f"enrichment/{NEW_ITEM}/web-{work_hash(URL)[:6]}.md",
        )
        instance.digests_dir.mkdir(parents=True, exist_ok=True)
        (instance.digests_dir / f"{NEW_ITEM}.md").write_text("digested\n", encoding="utf-8")
        instance.passes_path.write_text(
            json.dumps({"stage": "digest", "item": NEW_ITEM, "date": "2026-07-01"}) + "\n",
            encoding="utf-8",
        )
        assert run_mod.digest_orphans(instance) == [NEW_ITEM]

    def test_mark_refreshes_the_item_the_corpus_says_owns_the_unit(self, instance):
        # `mark` copies the prior line's item, so a heal on a renamed item's
        # unit refreshed an id with no corpus file — a silent no-op — and
        # left the live item reading `raw` with its enrichment on disk.
        path = self._waiting(instance)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.mark(
            ctx, URL, Status.DONE, path=f"enrichment/{NEW_ITEM}/web-{work_hash(URL)[:6]}.md"
        )
        item = corpus.read_item(path)
        assert item.status == "enriched"
        assert item.enrichment == [f"web-{work_hash(URL)[:6]}.md"]

    def test_a_done_unit_whose_output_stands_is_never_re_fetched(self, instance):
        # The dedupe is the design, not a fault: alpha holds the one file
        # for the shared URL and bravo has none, on 80 hashes in one real
        # instance. Only a landing with nothing on disk is re-fetched.
        write_item(instance, ALPHA)
        write_item(instance, BRAVO)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        run_mod.run(ctx)
        assert not (instance.enrichment_dir / BRAVO).exists()
        assert entry_for(ctx).item == ALPHA

    def test_a_twin_is_enriched_by_the_landing_under_its_co_claimant(self, instance):
        # Seeding dedupes by work hash, so bravo's only URL is ledgered and
        # enriched under alpha. Reading bravo's own empty directory as "not
        # enriched" left it `raw` permanently, on no surface, with nothing
        # that could move it: `fetch` refuses a URL another item enriches,
        # `mark` heals the unit — which was never the thing that was wrong —
        # and a digest pass cannot lift a status it does not derive.
        write_item(instance, ALPHA)
        bravo = write_item(instance, BRAVO)
        run_mod.run(make_ctx(instance, FakeDriver()))
        item = corpus.read_item(bravo)
        assert item.status == "enriched"
        # And its listing stays empty, deliberately: the field is the item's
        # OWN directory, its entries are bare filenames every reader
        # resolves against `enrichment/<id>/`, and one file for one unit is
        # named by one item. `enrich status <item>` is where the shared unit
        # shows, and it does.
        assert item.enrichment == []
        assert URL in run_mod.status_report(make_ctx(instance, FakeDriver()), item_id=BRAVO)

    def test_a_twin_reaches_the_digest_backstop_with_no_directory_of_its_own(self, instance):
        # The interrupted-session case the backstop exists for: the run
        # landed the shared URL and the session stopped before digesting
        # bravo. bravo owes nothing, so it is digestible — and it has no
        # enrichment directory for a disk walk to find it by.
        write_item(instance, ALPHA)
        write_item(instance, BRAVO)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        assert not (instance.enrichment_dir / BRAVO).exists()
        assert run_mod.digest_orphans(instance) == [ALPHA, BRAVO]
        assert BRAVO in run_mod.status_report(ctx)

    def test_a_digested_twin_leaves_the_backstop(self, instance):
        # The backstop names an interrupted session, not a standing state:
        # once the digest pass is recorded, bravo stops being listed.
        write_item(instance, ALPHA)
        write_item(instance, BRAVO)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        instance.digests_dir.mkdir(parents=True, exist_ok=True)
        (instance.digests_dir / f"{BRAVO}.md").write_text("digested\n", encoding="utf-8")
        run_mod.record_pass(ctx, BRAVO, "digest")
        assert run_mod.digest_orphans(instance) == [ALPHA]

    def test_a_dead_id_holding_a_landing_is_not_offered_as_digestible(self, instance):
        # The candidate set gained "the ledger records a landing for it", so
        # it has to keep the live-item bound the disk walk gave it for free:
        # a done line naming an id no corpus file answers to is lint's
        # ghost-item finding, not work anyone can be asked to do.
        write_item(instance, ALPHA)
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        (instance.corpus_dir / "2026" / f"{ALPHA}.md").unlink()
        shutil.rmtree(instance.enrichment_dir / ALPHA)  # what `exclude` leaves behind
        assert run_mod.digest_orphans(instance) == []

    def test_an_outstanding_shared_unit_holds_every_item_listing_it_raw(self, instance):
        # The line names alpha, but bravo lists the URL too, so bravo owes
        # the work — and an item owing work is out of digest and wiki.
        second = "https://example.test/second"
        write_item(instance, ALPHA)
        bravo_path = write_item(instance, BRAVO, urls=[URL, second])

        def fetch(unit):
            if unit.url == second:
                return Content(meta={"title": "t"}, body="body " * 30)
            return NeedsCapability(need=Need.TRANSCRIBE, reason="no captions")

        run_mod.run(make_ctx(instance, FakeDriver(fetch_fn=fetch)))
        assert corpus.read_item(bravo_path).status == "raw"


class TestRenameAwareDigestBackstop:
    """An orphaned enrichment directory resolves to the live item by shortid."""

    def _mid_rename(self, instance) -> None:
        """File + id renamed; the enrichment directory left under the old name."""
        write_item(instance, NEW_ITEM)
        out = instance.enrichment_dir / OLD_ITEM / f"web-{work_hash(URL)[:6]}.md"
        out.parent.mkdir(parents=True)
        out.write_text(f"---\nurl: {URL}\nfetched: '2026-08-01'\n---\n\nthe body\n")
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(URL),
                url=URL,
                item=OLD_ITEM,
                kind=Kind.WEB,
                status=Status.DONE,
                engine="0.2.0",
                date=datetime.date(2026, 8, 1),
                path=f"enrichment/{OLD_ITEM}/web-{work_hash(URL)[:6]}.md",
            ),
        )

    def test_only_the_live_id_is_listed(self, instance):
        # Not the dead directory name the digest verb would refuse, and
        # not both — once, under the live id.
        self._mid_rename(instance)
        assert run_mod.digest_orphans(instance) == [NEW_ITEM]

    def test_digesting_the_listed_id_succeeds_and_clears_the_listing(self, instance):
        self._mid_rename(instance)
        ctx = make_ctx(instance, FakeDriver())
        payload = instance.cache_dir / "digest.json"
        payload.write_text(
            json.dumps(
                {
                    "id": NEW_ITEM,
                    "signal": "medium",
                    "topics": ["uncategorized-shares"],
                    "facts": ["one fact"],
                }
            ),
            encoding="utf-8",
        )
        confirmation = item_digest(payload, ctx=ctx)
        assert "digest pass recorded" in confirmation
        assert run_mod.digest_orphans(instance) == []

    @pytest.mark.parametrize(("media", "owes"), [(MediaFetch.NONE, [ITEM]), (MediaFetch.LEAD, [])])
    def test_media_the_config_rests_holds_no_item_back(self, instance, media, owes):
        write_item(instance)
        driver = FakeDriver(
            fetch_fn=lambda _unit: Content(
                meta={"title": "Renewals"}, body="Slips.\n", media=["https://example.test/a.jpg"]
            )
        )
        run_mod.run(make_ctx(instance, driver, config=Config(media_fetch=MediaFetch.NONE)))
        assert run_mod.digest_orphans(instance, Config(media_fetch=media)) == owes
        assert run_mod.never_harvested(instance, Config(media_fetch=media)) == owes

    def test_a_directory_matching_no_live_shortid_keeps_its_name(self, instance):
        # Nothing to attribute to — the name stands, as it always did.
        stray = instance.enrichment_dir / "2026-01-01-gone-abcdef"
        stray.mkdir(parents=True)
        (stray / "web-abc123.md").write_text("enriched", encoding="utf-8")
        assert run_mod.digest_orphans(instance) == ["2026-01-01-gone-abcdef"]


class TestRerunPacing:
    """Reruns pace themselves: fresh work first, then at most 50 per run."""

    def _seed_reruns(self, ctx, count, start=0):
        for i in range(start, start + count):
            url = f"https://example.test/rerun-{i}"
            ledger.append(
                ctx.instance.ledger_path,
                LedgerEntry(
                    hash=work_hash(url),
                    url=url,
                    item=ITEM,
                    kind=Kind.WEB,
                    status=Status.QUEUED,
                    engine="0.0.1",
                    date=TODAY,
                    via="migration-2",
                    rerun=True,
                ),
            )

    def test_fresh_work_drains_before_reruns(self, instance):
        driver = FakeDriver()
        ctx = make_ctx(instance, driver)
        write_item(instance)  # one fresh URL
        self._seed_reruns(ctx, 1)
        run_mod.run(ctx, limit=1)  # room for exactly one unit
        assert [unit.url for unit in driver.fetched] == [URL]  # the fresh one
        rerun_entry = entry_for(ctx, "https://example.test/rerun-0")
        assert rerun_entry.status is Status.QUEUED  # untouched, queues on

    def test_rerun_cap_holds_and_remainder_queues_across_runs(self, instance):
        driver = FakeDriver()
        ctx = make_ctx(instance, driver)
        self._seed_reruns(ctx, run_mod.RERUN_DRAIN_CAP + 5)
        report = run_mod.run(ctx)
        done = [
            e for e in ledger.load(ctx.instance.ledger_path).values() if e.status is Status.DONE
        ]
        queued = [
            e for e in ledger.load(ctx.instance.ledger_path).values() if e.status is Status.QUEUED
        ]
        assert len(done) == run_mod.RERUN_DRAIN_CAP
        assert len(queued) == 5
        assert (
            f"rerun cohort: {run_mod.RERUN_DRAIN_CAP} of "
            f"{run_mod.RERUN_DRAIN_CAP + 5} drained; 5 queue for the next run"
        ) in report
        # The next run drains the remainder and says so.
        second = run_mod.run(make_ctx(instance, FakeDriver()))
        remaining = [
            e for e in ledger.load(ctx.instance.ledger_path).values() if e.status is Status.QUEUED
        ]
        assert remaining == []
        assert "rerun cohort: 5 of 5 drained" in second
        assert "queue for the next run" not in second

    def test_limit_binds_the_total_cap_binds_the_slice(self, instance):
        ctx = make_ctx(instance, FakeDriver())
        self._seed_reruns(ctx, 10)
        report = run_mod.run(ctx, limit=3)
        assert "rerun cohort: 3 of 10 drained; 7 queue for the next run" in report

    def test_no_reruns_no_cohort_note(self, instance):
        write_item(instance)
        report = run_mod.run(make_ctx(instance, FakeDriver()))
        assert "rerun cohort" not in report


class TestRedetection:
    """Mid-fetch kind discovery: same URL, same hash, corrected identity."""

    PDF_URL = "https://example.test/whitepaper"
    HTML = b"<!DOCTYPE html>\n<html><body>a page pretending to be a paper</body></html>"

    def _drivers(self, instance, transport):
        capabilities = Capabilities(
            transcribers=(), extractors=(FakeExtractor(markdown="extracted pdf text " * 30),)
        )
        return [
            FileDriver(capabilities=capabilities, root=instance.root, transport=transport),
            WebDriver(transport=transport),  # the catch-all stays last
        ]

    def _lineage(self, ctx, url):
        lines = [
            json.loads(line)
            for line in ctx.instance.ledger_path.read_text().split("\n")
            if line.strip()
        ]
        return [
            (line["kind"], line["status"], line.get("via"))
            for line in lines
            if line["hash"] == work_hash(url)
        ]

    def test_lying_head_reroutes_web_to_file_in_run(self, instance):
        # The server reports text/html on HEAD and GET alike; the body is a
        # real PDF. Detection trusts the HEAD (web); the web driver's magic
        # sniff catches the lie mid-fetch.
        transport = FakeTransport(
            {
                self.PDF_URL: HttpResponse(
                    status=200, content_type="text/html", body=fixture_bytes("paper.pdf")
                )
            }
        )
        write_item(instance, urls=[self.PDF_URL])
        ctx = make_ctx(instance, FakeDriver(), drivers=self._drivers(instance, transport))
        result = run_mod.run_result(ctx)
        report = result.report
        assert result.did == result.notes
        entry = entry_for(ctx, self.PDF_URL)
        assert entry.status is Status.DONE
        assert entry.kind is Kind.FILE
        assert entry.path is not None
        assert (instance.root / entry.path).exists()  # extraction output landed
        assert entry.path.endswith(f"file-{entry.hash[:6]}.md")
        assert self._lineage(ctx, self.PDF_URL) == [
            ("web", "queued", None),  # seeded as detection said
            ("file", "queued", "sniff"),  # corrected mid-fetch
            ("file", "done", "sniff"),  # drained through the file driver, same run
        ]
        assert f"re-detected: {self.PDF_URL} — web → file/pdf" in report

    EPISODE_URL = "https://engineering-distilled.test/episodes/ledgers-as-work-queues"
    EPISODE_FEED = "https://feeds.pods.test/engineering-distilled.rss"

    def test_an_indie_episode_page_reroutes_web_to_podcast_in_run(self, instance):
        # The podcast detection's third route, end to end: no URL pattern claims this page, so
        # the catch-all fetches it, sees the audio it carries, and hands the
        # unit to the podcast driver — which resolves the feed's enclosure.
        transport = FakeTransport(
            {
                self.EPISODE_URL: HttpResponse(
                    status=200,
                    content_type="text/html",
                    body=fixture_text("podcast", "indie-episode-page.html").encode("utf-8"),
                ),
                self.EPISODE_FEED: HttpResponse(
                    status=200,
                    content_type="application/rss+xml",
                    body=fixture_text("podcast", "feed.xml").encode("utf-8"),
                ),
            }
        )
        write_item(instance, urls=[self.EPISODE_URL])
        drivers = [PodcastDriver(transport=transport), WebDriver(transport=transport)]
        ctx = make_ctx(instance, FakeDriver(), drivers=drivers)
        report = run_mod.run(ctx)
        entry = entry_for(ctx, self.EPISODE_URL)
        assert entry.kind is Kind.PODCAST
        assert entry.status is Status.WAITING
        assert entry.needs is Need.TRANSCRIBE
        assert self._lineage(ctx, self.EPISODE_URL) == [
            ("web", "queued", None),  # nothing but the catch-all claimed it
            ("podcast", "queued", "sniff"),  # corrected on the page's own audio
            ("podcast", "waiting", "sniff"),  # resolved, parked for the drain
        ]
        park = instance.enrichment_dir / ITEM / f"podcast-{entry.hash[:6]}.md"
        content = park.read_text()
        assert '"https://cdn.pods.test/ed/ep42.mp3?sig=abc123"' in content  # the drain's pointer
        assert "Ada Guest" in content  # the feed's show notes, richer than the page
        assert f"re-detected: {self.EPISODE_URL} — web → podcast" in " ".join(report.split())

    BLOB_URL = "https://github.com/acme/pipeline-kit/blob/main/docs/whitepaper.pdf"
    BLOB_CONTENTS = ("api", "repos/acme/pipeline-kit/contents/docs/whitepaper.pdf?ref=main")

    def test_a_github_blob_pdf_reroutes_to_file_and_extracts(self, instance):
        # The blob URL serves an HTML viewer, so the file driver reads its
        # bytes through the same gh seam the github driver uses — which is
        # why the refusal that used to park this manual no longer holds.
        gh = FakeGhApi({self.BLOB_CONTENTS: gh_contents(fixture_bytes("paper.pdf"))})
        capabilities = Capabilities(
            transcribers=(), extractors=(FakeExtractor(markdown="extracted pdf text " * 30),)
        )
        drivers = [
            GitHubDriver(gh=gh),
            FileDriver(capabilities=capabilities, root=instance.root, gh=gh),
            WebDriver(transport=FakeTransport({})),  # the catch-all stays last
        ]
        write_item(instance, urls=[self.BLOB_URL])
        ctx = make_ctx(instance, FakeDriver(), drivers=drivers)
        report = run_mod.run(ctx)
        entry = entry_for(ctx, self.BLOB_URL)
        assert entry.status is Status.DONE
        assert entry.kind is Kind.FILE
        assert entry.format is Format.PDF
        assert entry.path is not None
        assert (instance.root / entry.path).exists()
        assert self._lineage(ctx, self.BLOB_URL) == [
            ("github", "queued", None),  # seeded as detection said
            ("file", "queued", "sniff"),  # the blob's bytes are a document
            ("file", "done", "sniff"),  # extracted in the same run
        ]
        assert f"re-detected: {self.BLOB_URL} — github → file/pdf" in " ".join(report.split())

    def test_blocked_head_still_corrects_on_the_get(self, instance):
        pdf = HttpResponse(
            status=200, content_type="application/octet-stream", body=fixture_bytes("paper.pdf")
        )
        blocked = HttpResponse(status=403, content_type="text/html", body=b"")

        class MethodAware:
            def __call__(self, url, *, method="GET", limit=None):  # noqa: ARG002 — routes on method alone
                return blocked if method == "HEAD" else pdf

        write_item(instance, urls=[self.PDF_URL])
        transport = MethodAware()
        ctx = make_ctx(instance, FakeDriver(), drivers=self._drivers(instance, transport))
        run_mod.run(ctx)
        entry = entry_for(ctx, self.PDF_URL)
        assert entry.status is Status.DONE
        assert entry.kind is Kind.FILE

    def test_mutual_redetection_parks_manual_never_loops(self, instance):
        # content-type says PDF, the body is HTML: web re-routes to file on
        # the content type, file re-routes back on the bytes — the second
        # correction hits the once-only guard.
        transport = FakeTransport(
            {self.PDF_URL: HttpResponse(status=200, content_type="application/pdf", body=self.HTML)}
        )
        write_item(instance, urls=[self.PDF_URL])
        ctx = make_ctx(instance, FakeDriver(), drivers=self._drivers(instance, transport))
        report = run_mod.run(ctx)
        entry = entry_for(ctx, self.PDF_URL)
        assert entry.status is Status.MANUAL
        assert "re-detection loop" in (entry.reason or "")
        assert self._lineage(ctx, self.PDF_URL) == [
            ("web", "queued", None),
            ("file", "queued", "sniff"),
            ("file", "manual", "sniff"),
        ]
        assert "re-detected" in report  # the first correction is still noted

    IMAGE_URL = "https://cdn.example.test/photo.jpg"

    def test_an_image_body_reroutes_web_to_the_media_stage(self, instance):
        # The bug: a bare image URL fell to the catch-all, extracted
        # nothing, and parked manual with thin-extraction — the picture
        # never entered the KB at all.
        transport = FakeTransport(
            {self.IMAGE_URL: HttpResponse(status=200, content_type="image/jpeg", body=JPEG_BYTES)}
        )
        write_item(instance, urls=[self.IMAGE_URL])
        ctx = make_ctx(
            instance,
            FakeDriver(),
            drivers=self._drivers(instance, transport),
            transport=transport,
        )
        report = run_mod.run(ctx)
        entry = entry_for(ctx, self.IMAGE_URL)
        assert entry.status is Status.DONE
        assert entry.job is Job.MEDIA
        assert entry.kind is Kind.WEB  # the stage moved, not the kind
        assert (instance.enrichment_dir / ITEM / "media-0.jpg").is_file()
        assert entry.path == f"enrichment/{ITEM}/media-0.jpg"
        assert self._lineage(ctx, self.IMAGE_URL) == [
            ("web", "queued", None),  # nothing but the catch-all claimed it
            ("web", "queued", "sniff"),  # corrected on the body's own bytes
            ("web", "done", "sniff"),  # downloaded in the same run
        ]
        assert f"re-detected: {self.IMAGE_URL} — web → media" in " ".join(report.split())
        # And the picture is now the session's to describe.
        assert "0 of 1 media file described" in report

    def test_a_media_landing_drops_the_units_earlier_page_output(self, instance):
        # A unit healed by hand under its page kind, then corrected to media
        # work, kept the hand-written view beside the picture: the item
        # listed a page enrichment no ledger line owned any more.
        transport = FakeTransport(
            {self.IMAGE_URL: HttpResponse(status=200, content_type="image/jpeg", body=JPEG_BYTES)}
        )
        item_path = write_item(instance, urls=[self.IMAGE_URL])
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True, exist_ok=True)
        healed = item_dir / "healed-by-hand.md"
        healed.write_text(f'---\nurl: "{self.IMAGE_URL}"\n---\n\na reading of the picture\n')
        neighbour = item_dir / "web-aaaaaa.md"
        neighbour.write_text('---\nurl: "https://elsewhere.test/page"\n---\n\ntheir view\n')
        ctx = make_ctx(
            instance,
            FakeDriver(),
            drivers=self._drivers(instance, transport),
            transport=transport,
        )
        run_mod.run(ctx)
        assert entry_for(ctx, self.IMAGE_URL).path == f"enrichment/{ITEM}/media-0.jpg"
        assert not healed.exists()
        assert neighbour.exists()
        assert corpus.read_item(item_path).enrichment == ["web-aaaaaa.md"]

    def test_a_depth_zero_media_unit_needs_no_parent(self, instance):
        # Every media unit until now was a child of the page that named it;
        # a corrected one is the item's own URL, parentless at depth 0.
        transport = FakeTransport(
            {self.IMAGE_URL: HttpResponse(status=200, content_type="image/jpeg", body=JPEG_BYTES)}
        )
        write_item(instance, urls=[self.IMAGE_URL])
        ctx = make_ctx(
            instance,
            FakeDriver(),
            drivers=self._drivers(instance, transport),
            transport=transport,
        )
        run_mod.run(ctx)
        entry = entry_for(ctx, self.IMAGE_URL)
        assert (entry.parent, entry.depth) == (None, None)
        assert entry.path == f"enrichment/{ITEM}/media-0.jpg"

    def test_a_corrected_media_line_rests_queued_under_media_fetch_none(self, instance):
        transport = FakeTransport(
            {self.IMAGE_URL: HttpResponse(status=200, content_type="image/jpeg", body=JPEG_BYTES)}
        )
        write_item(instance, urls=[self.IMAGE_URL])
        ctx = make_ctx(
            instance,
            FakeDriver(),
            drivers=self._drivers(instance, transport),
            transport=transport,
            config=Config(media_fetch=MediaFetch.NONE),
        )
        report = run_mod.run(ctx)
        entry = entry_for(ctx, self.IMAGE_URL)
        assert entry.status is Status.QUEUED  # rests like any media unit
        assert entry.job is Job.MEDIA
        assert not list((instance.enrichment_dir / ITEM).glob("media-0.*"))
        assert "media_fetch is `none`" in report

    def test_thin_html_never_false_redetects_end_to_end(self, instance):
        transport = FakeTransport(
            {URL: HttpResponse(status=200, content_type="text/html", body=self.HTML)}
        )
        write_item(instance)
        ctx = make_ctx(instance, FakeDriver(), drivers=self._drivers(instance, transport))
        report = run_mod.run(ctx)
        entry = entry_for(ctx)
        assert entry.status is Status.MANUAL
        assert entry.reason == "thin-extraction"
        assert entry.kind is Kind.WEB
        assert "re-detected" not in report

    def _requeue(self, ctx, url, **overrides):
        entry = entry_for(ctx, url)
        requeued = dataclasses.replace(
            entry, status=Status.QUEUED, path=None, title=None, rerun=True, **overrides
        )
        ledger.append(ctx.instance.ledger_path, requeued)

    def test_cross_run_redetect_unlinks_the_stale_old_kind_output(self, instance):
        # Run 1: an ordinary web page, extracted and listed. The world then
        # changes — the URL serves a PDF — and a reseeded rerun corrects the
        # kind. The superseded web output must leave the disk AND the item's
        # enrichment: listing; the ledger audit trail is the history.
        article = fixture_text("web", "article.html")
        responses = {
            self.PDF_URL: HttpResponse(status=200, content_type="text/html", body=article.encode())
        }
        transport = FakeTransport(responses)
        item_path = write_item(instance, urls=[self.PDF_URL])
        quiet = Config(media_fetch=MediaFetch.NONE)  # the fixture's og:image is not under test
        ctx = make_ctx(
            instance, FakeDriver(), drivers=self._drivers(instance, transport), config=quiet
        )
        run_mod.run(ctx)
        first = entry_for(ctx, self.PDF_URL)
        assert first.kind is Kind.WEB
        assert first.status is Status.DONE
        web_out = instance.root / str(first.path)
        assert web_out.exists()
        assert corpus.read_item(item_path).enrichment == [web_out.name]

        responses[self.PDF_URL] = HttpResponse(
            status=200, content_type="text/html", body=fixture_bytes("paper.pdf")
        )
        self._requeue(ctx, self.PDF_URL, via="migration-2")
        run_mod.run(
            make_ctx(
                instance, FakeDriver(), drivers=self._drivers(instance, transport), config=quiet
            )
        )
        entry = entry_for(ctx, self.PDF_URL)
        assert entry.kind is Kind.FILE
        assert entry.status is Status.DONE
        assert not web_out.exists()  # the correction superseded it
        assert corpus.read_item(item_path).enrichment == [f"file-{entry.hash[:6]}.md"]

    def test_cross_run_re_correction_succeeds_after_a_requeue(self, instance):
        # The guard is per-run state, not ledger history: a unit corrected
        # to file months ago (via sniff on its lines) that now serves HTML
        # corrects BACK to web on a later requeue — never a false
        # "re-detection loop".
        responses = {
            self.PDF_URL: HttpResponse(
                status=200, content_type="text/html", body=fixture_bytes("paper.pdf")
            )
        }
        transport = FakeTransport(responses)
        write_item(instance, urls=[self.PDF_URL])
        ctx = make_ctx(instance, FakeDriver(), drivers=self._drivers(instance, transport))
        run_mod.run(ctx)
        corrected = entry_for(ctx, self.PDF_URL)
        assert (corrected.kind, corrected.via) == (Kind.FILE, "sniff")

        article = fixture_text("web", "article.html")
        responses[self.PDF_URL] = HttpResponse(
            status=200, content_type="text/html", body=article.encode()
        )
        self._requeue(ctx, self.PDF_URL)  # keeps via: sniff — provenance, not a lock
        report = run_mod.run(
            make_ctx(
                instance,
                FakeDriver(),
                drivers=self._drivers(instance, transport),
                config=Config(media_fetch=MediaFetch.NONE),
            )
        )
        entry = entry_for(ctx, self.PDF_URL)
        assert entry.kind is Kind.WEB
        assert entry.status is Status.DONE
        assert "re-detection loop" not in report
        assert not (instance.enrichment_dir / ITEM / f"file-{entry.hash[:6]}.md").exists()

    def test_a_failed_correction_keeps_the_old_kinds_landing_until_one_replaces_it(self, instance):
        # The wild rerun path: an item enriched as web re-detects to file,
        # and the corrected fetch fails. Unlinking the web output at
        # redetect time left the item at `raw` with an orphaned digest and
        # nothing on disk to re-derive from; parking the unit then left the
        # web view on disk with no line naming it.
        item_path = write_item(instance)
        mode = {"redetect": False, "extract": False}

        def web_fetch(_unit):
            if mode["redetect"]:
                return Redetected(kind=Kind.FILE, format=Format.PDF)
            return Content(meta={"title": "t"}, body="b" * 400)

        def file_fetch(_unit):
            if mode["extract"]:
                return Content(meta={"title": "t"}, body="extracted " * 5)
            return Unusable(evidence="no extractor for pdf here")

        web = FakeDriver(kind=Kind.WEB, fetch_fn=web_fetch)
        files = FakeDriver(kind=Kind.FILE, fetch_fn=file_fetch)
        ctx = make_ctx(instance, web, drivers=[web, files])
        run_mod.run(ctx)
        web_out = instance.enrichment_dir / ITEM / f"web-{work_hash(URL)[:6]}.md"
        assert web_out.exists()

        mode["redetect"] = True
        self._requeue(ctx, URL)
        report = run_mod.run(make_ctx(instance, web, drivers=[web, files]))
        kept = entry_for(ctx)
        assert (kept.kind, kept.status) == (Kind.WEB, Status.DONE)
        assert kept.path == f"enrichment/{ITEM}/{web_out.name}"
        assert f"kept the stored copy of {URL}" in report
        assert corpus.read_item(item_path).enrichment == [web_out.name]
        assert corpus.read_item(item_path).status == "enriched"

        # The success that replaces it is what drops it, however much
        # shorter the new kind's reading is: the stub guard weighs a copy
        # against its own kind only.
        mode["extract"] = True
        self._requeue(ctx, URL)
        run_mod.run(make_ctx(instance, web, drivers=[web, files]))
        done = entry_for(ctx)
        assert done.status is Status.DONE
        assert not web_out.exists()
        assert corpus.read_item(item_path).enrichment == [f"file-{done.hash[:6]}.md"]
        assert corpus.read_item(item_path).status == "enriched"

    def test_the_rerun_after_a_kept_correction_re_detects_and_lands_the_new_kind(self, instance):
        # The keep recorded the web view as the web landing it is, so the
        # next rerun starts from web: it re-detects the PDF, and a reading
        # that lands takes the file kind's own name like any other landing.
        item_path = write_item(instance)
        mode = {"redetect": False, "extract": False}

        def web_fetch(_unit):
            if mode["redetect"]:
                return Redetected(kind=Kind.FILE, format=Format.PDF)
            return Content(meta={"title": "t"}, body="b" * 400)

        def file_fetch(_unit):
            if mode["extract"]:
                return Content(meta={"title": "the pdf"}, body="extracted " * 60)
            return Unusable(evidence="no extractor for pdf here")

        web = FakeDriver(kind=Kind.WEB, fetch_fn=web_fetch)
        files = FakeDriver(kind=Kind.FILE, fetch_fn=file_fetch)
        ctx = make_ctx(instance, web, drivers=[web, files])
        run_mod.run(ctx)
        mode["redetect"] = True
        self._requeue(ctx, URL)
        run_mod.run(make_ctx(instance, web, drivers=[web, files]))
        assert (entry_for(ctx).kind, entry_for(ctx).format) == (Kind.WEB, None)

        mode["extract"] = True
        self._requeue(ctx, URL)
        report = run_mod.run(make_ctx(instance, web, drivers=[web, files]))
        landed = entry_for(ctx)
        own = f"file-{landed.hash[:6]}.md"
        assert f"re-detected: {URL} — web → file/pdf" in report
        assert (landed.kind, landed.format, landed.status) == (Kind.FILE, Format.PDF, Status.DONE)
        assert landed.path == f"enrichment/{ITEM}/{own}"
        assert corpus.read_item(item_path).enrichment == [own]

    # These two URLs share a sha1[:6] (6f0d01) and detect as different
    # kinds, so under one item they want output names that differ only by
    # the kind prefix — the shape a name-pattern drop cannot tell apart.
    COLLIDING_WEB = "https://example.test/post-26969"
    COLLIDING_PDF = "https://example.test/doc-2.pdf"

    def test_a_hash6_collision_never_drops_the_neighbours_output(self, instance):
        assert work_hash(self.COLLIDING_WEB)[:6] == work_hash(self.COLLIDING_PDF)[:6]
        article = fixture_text("web", "article.html")
        transport = FakeTransport(
            {
                self.COLLIDING_WEB: HttpResponse(
                    status=200, content_type="text/html", body=article.encode()
                ),
                self.COLLIDING_PDF: HttpResponse(
                    status=200, content_type="application/pdf", body=fixture_bytes("paper.pdf")
                ),
            }
        )
        item_path = write_item(instance, urls=[self.COLLIDING_WEB, self.COLLIDING_PDF])
        quiet = Config(media_fetch=MediaFetch.NONE)
        ctx = make_ctx(
            instance, FakeDriver(), drivers=self._drivers(instance, transport), config=quiet
        )
        run_mod.run(ctx)
        entries = [entry_for(ctx, self.COLLIDING_WEB), entry_for(ctx, self.COLLIDING_PDF)]
        assert [e.status for e in entries] == [Status.DONE, Status.DONE]
        # A done line pointing at nothing is the failure this pins.
        for entry in entries:
            assert entry.path is not None
            assert (instance.root / entry.path).is_file()
        shared = work_hash(self.COLLIDING_WEB)[:6]
        assert corpus.read_item(item_path).enrichment == [
            f"file-{shared}.md",
            f"web-{shared}.md",
        ]

    def test_a_mark_landed_output_drops_the_superseded_one(self, instance):
        # The route for a web→file correction the engine could not read,
        # whose corrected fetch parked beside the web view: the session
        # writes the enrichment by hand and closes it with `enrich mark ...
        # done --path`. The stale web view of the PDF must leave with it —
        # the drain's route is not the only one.
        item_path = write_item(instance)
        mode = {"redetect": False}

        def web_fetch(_unit):
            if mode["redetect"]:
                return Redetected(kind=Kind.FILE, format=Format.PDF)
            return Content(meta={"title": "t"}, body="b" * 400)

        def file_fetch(_unit):
            return NeedsCapability(need=Need.OCR, reason="scanned pdf — no extractor")

        web = FakeDriver(kind=Kind.WEB, fetch_fn=web_fetch)
        files = FakeDriver(kind=Kind.FILE, fetch_fn=file_fetch)
        ctx = make_ctx(instance, web, drivers=[web, files])
        run_mod.run(ctx)
        web_out = instance.enrichment_dir / ITEM / f"web-{work_hash(URL)[:6]}.md"
        assert web_out.exists()

        mode["redetect"] = True
        self._requeue(ctx, URL)
        run_mod.run(make_ctx(instance, web, drivers=[web, files]))
        assert entry_for(ctx).status is Status.WAITING
        assert web_out.exists()  # the parked correction keeps the web landing

        # The session reads the PDF with its eyes and closes the unit.
        hand_written = instance.enrichment_dir / ITEM / f"file-{work_hash(URL)[:6]}.md"
        hand_written.write_text(
            render_enrichment(URL, TODAY, {"title": "t"}, "read by hand " * 40),
            encoding="utf-8",
        )
        run_mod.mark(ctx, URL, Status.DONE, path=f"enrichment/{ITEM}/{hand_written.name}")
        assert not web_out.exists()
        assert corpus.read_item(item_path).enrichment == [hand_written.name]

    def test_redetected_rerun_spends_one_cohort_slot(self, instance):
        url = self.PDF_URL
        transport = FakeTransport(
            {
                url: HttpResponse(
                    status=200, content_type="text/html", body=fixture_bytes("paper.pdf")
                )
            }
        )
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(url),
                url=url,
                item=ITEM,
                kind=Kind.WEB,
                status=Status.QUEUED,
                engine="0.0.1",
                date=TODAY,
                via="migration-2",
                rerun=True,
            ),
        )
        ctx = make_ctx(instance, FakeDriver(), drivers=self._drivers(instance, transport))
        report = run_mod.run(ctx)
        assert entry_for(ctx, url).status is Status.DONE  # popped twice, completed
        assert "rerun cohort: 1 of 1 drained" in report
        assert "2 of" not in report

    def test_limit_defers_the_corrected_unit_to_the_next_run(self, instance):
        transport = FakeTransport(
            {
                self.PDF_URL: HttpResponse(
                    status=200, content_type="text/html", body=fixture_bytes("paper.pdf")
                )
            }
        )
        write_item(instance, urls=[self.PDF_URL])
        ctx = make_ctx(instance, FakeDriver(), drivers=self._drivers(instance, transport))
        report = run_mod.run(ctx, limit=1)  # the web fetch spends the whole budget
        deferred = entry_for(ctx, self.PDF_URL)
        assert (deferred.kind, deferred.status, deferred.via) == (
            Kind.FILE,
            Status.QUEUED,
            "sniff",
        )
        assert "re-detected" in report
        assert not (instance.enrichment_dir / ITEM / f"file-{deferred.hash[:6]}.md").exists()
        # The next run drains the corrected unit.
        run_mod.run(make_ctx(instance, FakeDriver(), drivers=self._drivers(instance, transport)))
        assert entry_for(ctx, self.PDF_URL).status is Status.DONE


class TestYamlValue:
    # Values a YAML 1.1 reader would retype (booleans, nulls, numbers in
    # every 1.1 spelling, dates/timestamps) or that break/restructure the
    # line (leading indicators, padding, interior tabs — a tab in a plain
    # scalar invalidates the whole frontmatter block): each must survive
    # the frontmatter round trip as the intended string.
    RETYPED = (
        "col1\tcol2",
        "- 10 lessons",
        "? maybe",
        ", and more",
        "yes",
        "No",
        "TRUE",
        "false",
        "on",
        "Off",
        "null",
        "~",
        "42",
        "-42",
        "+42",
        "3.14",
        ".5",
        "1e5",
        "1_000",
        "0x1A",
        "0o17",
        "0b101",
        "05",
        ".inf",
        "-.Inf",
        ".NaN",
        "20260810",
        "2026-08-21",
        "2026-08-99",  # shape-matching but calendar-invalid: 1.1 readers RAISE on it bare
        "2026-8-21T10:00:00",
        "2026-08-21 10:00:00",
        "2001-12-14 21:59:43.10 -5",
        " padded ",
    )

    def test_retyping_and_indicator_values_round_trip(self, tmp_path):
        for value in self.RETYPED:
            text = render_enrichment("https://example.test/post", TODAY, {"title": value}, "body")
            record = tmp_path / "web-abc123.md"
            record.write_text(text)
            fields, _ = read_enrichment(record)
            assert fields["title"] == value, value

    def test_retyping_shapes_are_emitted_quoted(self):
        for value in self.RETYPED:
            assert _yaml_value(value) == json.dumps(value, ensure_ascii=False), value

    def test_plain_prose_stays_unquoted(self):
        for value in ("Ledgers at Scale", "10 lessons from prod", "a-b (c)", "v1.2 notes"):
            assert _yaml_value(value) == value

    def test_timestamp_near_misses_stay_bare(self):
        # Colon-free shapes the 1.1 timestamp resolver rejects — these
        # load as strings already, so they need no quotes. (Anything with
        # a time part carries ':' and is quoted by the unsafe-char rule.)
        for value in ("2026-8-15", "2026-08", "21-08-2026"):
            assert _yaml_value(value) == value

    def test_ints_are_emitted_bare(self):
        assert _yaml_value(42) == "42"

    @pytest.mark.parametrize(
        "url",
        [
            "file:media/plan: v2.pdf",  # wild filenames are space-rich
            "file:media/2026-08-21/notes: draft.docx",
            "https://example.test/post",
        ],
    )
    def test_the_url_line_is_a_value_like_any_other(self, url, tmp_path):
        # A work key carrying a colon-space made the whole block unparseable
        # — and the url line is the one field that used to bypass quoting.
        text = render_enrichment(url, TODAY, {"title": "t"}, "body")
        record = tmp_path / "file-abc123.md"
        record.write_text(text)
        head = text[4:].partition("\n---\n")[0]
        assert yaml.safe_load(head)["url"] == url
        fields, _ = read_enrichment(record)
        assert fields["url"] == url  # and the engine's own reader round-trips it

    def test_tabbed_value_leaves_the_block_parseable_by_a_real_yaml_reader(self, tmp_path):
        value = "col1\tcol2"
        text = render_enrichment("https://example.test/post", TODAY, {"title": value}, "body")
        record = tmp_path / "web-abc123.md"
        record.write_text(text)
        fields, _ = read_enrichment(record)
        assert fields["title"] == value
        head = text[4:].partition("\n---\n")[0]
        assert yaml.safe_load(head)["title"] == value


class TestMediaSniff:
    def docx_bytes(self, padding: int = 20_000) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("[Content_Types].xml", "<Types/>")
            archive.writestr("word/document.xml", "x" * padding)
        return buf.getvalue()

    def test_sniff_bytes_is_bounded_for_non_zip_files(self, tmp_path):
        clip = tmp_path / "clip.mp4"
        clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 100_000)
        assert len(_sniff_bytes(clip)) == _SNIFF_PREFIX_BYTES

    def test_zip_containers_read_fully_for_their_package_identity(self, tmp_path):
        # A ZIP's package identity lives in the central directory at the
        # END of the file — a prefix would misdetect every large OOXML/ODF.
        data = self.docx_bytes()
        assert len(data) > _SNIFF_PREFIX_BYTES
        doc = tmp_path / "big.docx"
        doc.write_bytes(data)
        assert _sniff_bytes(doc) == data

    def test_small_and_missing_files_read_as_before(self, tmp_path):
        small = tmp_path / "pointer.pdf"
        small.write_bytes(b"%PDF-1.7 tiny")
        assert _sniff_bytes(small) == b"%PDF-1.7 tiny"
        assert _sniff_bytes(tmp_path / "absent.pdf") == b""

    def test_seeding_outcomes_identical_for_large_files(self, instance):
        media_dir = instance.root / "media" / "aaa111"
        media_dir.mkdir(parents=True)
        (media_dir / "paper.pdf").write_bytes(b"%PDF-1.7 " + b"x" * 50_000)
        (media_dir / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 50_000)
        (media_dir / "big.docx").write_bytes(self.docx_bytes())
        write_item(
            instance,
            urls=[],
            media=[
                "media/aaa111/paper.pdf",
                "media/aaa111/clip.mp4",
                "media/aaa111/big.docx",
            ],
        )
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        entries = ledger.load(instance.ledger_path)
        assert entries[work_hash("file:media/aaa111/paper.pdf")].format is Format.PDF
        assert entries[work_hash("file:media/aaa111/big.docx")].format is Format.DOCX
        # Images/video still never become file work — and no longer cost a
        # full read every run to say so.
        assert work_hash("file:media/aaa111/clip.mp4") not in entries
