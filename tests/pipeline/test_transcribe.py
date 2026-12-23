"""Transcribe-drain tests: acquisition, priming, lifecycle, caps."""

import dataclasses
import datetime
import json
import os
import re
import shutil
from pathlib import Path

import pytest

from dex_engine import corpus
from dex_engine.capabilities import Capabilities
from dex_engine.capabilities.transcribe.speech import cannot_tell, hears_speech
from dex_engine.drivers.instagram import InstagramDriver
from dex_engine.drivers.podcast import PodcastDriver
from dex_engine.drivers.transport import HttpResponse, urllib_transport
from dex_engine.drivers.web import WebDriver
from dex_engine.drivers.x import XDriver
from dex_engine.drivers.youtube import YouTubeDriver, _video_meta
from dex_engine.drivers.ytdlp import ProbeError, YoutubeAudio, cached_audio
from dex_engine.pipeline import ledger
from dex_engine.pipeline import run as run_mod
from dex_engine.pipeline import transcribe as transcribe_mod
from dex_engine.pipeline.classify import (
    Classification,
    ProviderInputError,
    ProviderUnavailableError,
)
from dex_engine.pipeline.enrichment import holds_transcript, pre_transcript, read_enrichment
from dex_engine.pipeline.registry import build_drivers
from dex_engine.pipeline.run import _Drain
from dex_engine.pipeline.transcribe import (
    HEAD_MAX_TOKENS,
    TRANSCRIBE_RUN_CAP,
    Acquired,
    _download_enclosure,
    _prompt,
    acquire_youtube_audio,
    estimated_tokens,
    keep_last_tokens,
)
from dex_engine.pipeline.types import (
    Availability,
    Config,
    Format,
    Instance,
    Job,
    Kind,
    LedgerEntry,
    MediaFetch,
    Need,
    Status,
)
from dex_engine.pipeline.urls import work_hash
from tests.capabilities.conftest import FakeTranscriber, fixture_bytes, video_only
from tests.conftest import FakeDriver
from tests.drivers.conftest import (
    FakeTransport,
    fixture_text,
    html_response,
    json_response,
    truncating_server,
)
from tests.drivers.test_instagram import BASE as PROXY_BASE
from tests.drivers.test_instagram import (
    REEL_CODE,
    image_url,
    og_page,
    post_url,
    probe_url,
    walk,
)
from tests.pipeline.test_run import (
    FIRST_DUE,
    ITEM,
    LATER,
    NOW,
    TODAY,
    digest_item,
    entry_for,
    make_ctx,
    retry_clock,
    write_item,
)

VIDEO_URL = "https://youtube.com/watch?v=abc123"


class FakeDownload:
    """A scriptable yt-dlp seam: writes fake audio into the cache."""

    def __init__(
        self,
        *,
        raise_: Exception | None = None,
        description: str = "A talk about anydoc, JSONL and dex.",
    ) -> None:
        self.raise_ = raise_
        self.description = description
        self.calls: list[tuple[str, str]] = []

    def __call__(self, url, cache_dir, stem) -> YoutubeAudio:
        self.calls.append((url, stem))
        if self.raise_ is not None:
            raise self.raise_
        cache_dir.mkdir(parents=True, exist_ok=True)
        path = cache_dir / f"{stem}.m4a"
        path.write_bytes(b"fake-audio")
        return YoutubeAudio(
            path=path,
            title="Ledgers at Scale",
            channel="Engineering Distilled",
            description=self.description,
            duration_min=42,
            upload_date="20260810",
        )


def seed_waiting(
    instance: Instance, url: str = VIDEO_URL, *, kind: Kind = Kind.YOUTUBE
) -> LedgerEntry:
    entry = LedgerEntry(
        hash=work_hash(url),
        url=url,
        item=ITEM,
        kind=kind,
        status=Status.WAITING,
        needs=Need.TRANSCRIBE,
        reason="no captions available",
        engine="0.2.0",
        date=TODAY,
    )
    ledger.append(instance.ledger_path, entry)
    return entry


def transcribe_ctx(  # noqa: PLR0913 — the transcribe drain's seams, and its clock
    instance, *, transcriber=None, download=None, transport=None, hears=None, now=None
):
    caps = Capabilities(
        transcribers=(transcriber if transcriber is not None else FakeTranscriber(),),
        extractors=(),
    )
    return make_ctx(
        instance,
        FakeDriver(),
        capabilities=caps,
        provider_available=caps.available,
        download_audio=download if download is not None else FakeDownload(),
        transport=transport if transport is not None else FakeTransport({}),
        hears_speech=hears if hears is not None else cannot_tell,
        now=now,
    )


class FakeDetector:
    """A scriptable voice detector: one answer, and every clip it was asked about."""

    def __init__(self, *, answer: bool | None) -> None:
        self.answer = answer
        self.asked: list[Path] = []

    def __call__(self, audio: Path) -> bool | None:
        self.asked.append(audio)
        return self.answer


def audio_files(instance: Instance) -> list[str]:
    audio_dir = instance.cache_dir / "audio"
    return sorted(p.name for p in audio_dir.glob("*")) if audio_dir.is_dir() else []


class TestYoutubeDrain:
    def test_end_to_end_acquire_prime_write_delete(self, instance):
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        transcriber = FakeTranscriber("whisper-local", text="The transcript text.", model="medium")
        download = FakeDownload()
        ctx = transcribe_ctx(instance, transcriber=transcriber, download=download)
        report = run_mod.run_transcribe(ctx)

        # Acquisition went through the drain's seam, keyed by the unit hash.
        assert download.calls == [(VIDEO_URL, work_hash(VIDEO_URL))]
        # Priming carried the item's known vocabulary.
        audio, prompt = transcriber.calls[0]
        assert audio.name == f"{work_hash(VIDEO_URL)}.m4a"
        assert "Ledgers at Scale" in prompt
        assert "anydoc" in prompt
        # The transcript wrote the youtube description+transcript pattern,
        # stamped via/model, and the ledger closed with the path.
        entry = entry_for(ctx, VIDEO_URL)
        assert entry.status is Status.DONE
        assert entry.title == "Ledgers at Scale"
        content = (instance.root / str(entry.path)).read_text()
        assert "via: whisper-local" in content
        assert "model: medium" in content
        assert "duration_min: 42" in content
        # Captions-path parity; quoted — bare it would retype as a YAML int.
        assert 'upload_date: "20260810"' in content
        assert "## Description" in content
        assert "## Transcript\n\nThe transcript text." in content
        # Audio lifecycle: deleted on successful transcription.
        assert audio_files(instance) == []
        assert ITEM in report  # the item lands on the cognitive work list

    def test_a_renamed_items_park_file_is_read_from_the_live_items_directory(self, instance):
        # The transcribe drain composes onto the file the park wrote, and
        # it finds that file at `enrichment/<item>/<kind>-<hash6>.md`. The
        # unit comes off the ledger carrying whatever id its line was
        # written under, so a rename since leaves the drain reading a
        # directory that is gone — and it would write a transcript with the
        # description silently dropped, over the park that held it.
        renamed = "2026-08-19-example-renamed-55ad7b"
        write_item(instance, renamed, urls=[VIDEO_URL])
        park = instance.enrichment_dir / renamed / f"youtube-{work_hash(VIDEO_URL)[:6]}.md"
        park.parent.mkdir(parents=True)
        park.write_text(
            f"---\nurl: {VIDEO_URL}\nfetched: '2026-08-01'\n---\n\n"
            "## Description\n\nRecorded on a phone.\n",
            encoding="utf-8",
        )
        entry = seed_waiting(instance)  # the line still names the old id
        assert entry.item == ITEM
        run_mod.run_transcribe(
            transcribe_ctx(instance, transcriber=FakeTranscriber("whisper-local", text="Words."))
        )
        content = park.read_text()
        assert "Recorded on a phone." in content  # the park's own description stands
        assert "## Transcript\n\nWords." in content

    def _park_through_the_driver(self, instance) -> Path:
        """Park the video the way the real driver does, and return its file."""
        write_item(instance, urls=[VIDEO_URL])
        info = json.loads(fixture_text("youtube", "info-without-captions.json"))
        driver = YouTubeDriver(probe=lambda _url: info, transport=FakeTransport({}))
        run_mod.run(make_ctx(instance, FakeDriver(), drivers=[driver]))
        return instance.enrichment_dir / ITEM / f"youtube-{work_hash(VIDEO_URL)[:6]}.md"

    def test_the_transcript_joins_the_parks_description_in_one_file(self, instance):
        # The driver's park wrote the description; the drain must append to
        # it, never write over it — and the two modules must agree on the
        # section headings they compose around.
        park = self._park_through_the_driver(instance)
        assert "Recorded on a phone" in park.read_text()
        transcriber = FakeTranscriber("whisper-local", text="The transcript text.", model="medium")
        run_mod.run_transcribe(transcribe_ctx(instance, transcriber=transcriber))
        content = park.read_text()
        assert "Recorded on a phone" in content  # the park's own description stands
        assert "anydoc" not in content  # not the re-probe's, which differs
        assert "## Transcript\n\nThe transcript text." in content

    def test_a_rerun_through_the_driver_keeps_the_transcript_the_drain_wrote(self, instance):
        # End to end: the driver parks, the drain transcribes, and a rerun's
        # driver parks again — without the keep, over the transcript. The
        # re-probe's own meta lands, with the transcript and its stamps.
        park = self._park_through_the_driver(instance)
        words = FakeTranscriber("whisper-local", text="The transcript text.", model="medium")
        run_mod.run_transcribe(transcribe_ctx(instance, transcriber=words))
        description = pre_transcript(*read_enrichment(park))
        done = ledger.load(instance.ledger_path)[work_hash(VIDEO_URL)]
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(done, status=Status.QUEUED, path=None, title=None, rerun=True),
        )
        info = json.loads(fixture_text("youtube", "info-without-captions.json"))
        driver = YouTubeDriver(probe=lambda _url: info, transport=FakeTransport({}))
        report = run_mod.run(make_ctx(instance, FakeDriver(), drivers=[driver]))
        entry = ledger.load(instance.ledger_path)[work_hash(VIDEO_URL)]
        assert (entry.status, entry.path, entry.title) == (Status.DONE, done.path, info["title"])
        fields, body = read_enrichment(park)
        assert (fields["via"], fields["model"]) == ("whisper-local", "medium")
        assert body == f"{description}\n\n## Transcript\n\nThe transcript text."
        assert "kept the stored transcript" in report

    def test_a_re_drain_never_duplicates_the_transcript(self, instance):
        park = self._park_through_the_driver(instance)
        first = FakeTranscriber("whisper-local", text="First pass words.")
        run_mod.run_transcribe(transcribe_ctx(instance, transcriber=first))
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(
                ledger.load(instance.ledger_path)[work_hash(VIDEO_URL)],
                status=Status.WAITING,
                needs=Need.TRANSCRIBE,
                path=None,
                title=None,
            ),
        )
        second = FakeTranscriber("whisper-local", text="Second pass words.")
        run_mod.run_transcribe(transcribe_ctx(instance, transcriber=second))
        content = park.read_text()
        assert content.count("## Transcript") == 1
        assert content.count("## Description") == 1
        assert "Recorded on a phone" in content
        assert "Second pass words." in content
        assert "First pass words." not in content  # superseded, not stacked

    def _park_naming_the_transcript_heading(self, instance) -> Path:
        """Park a video whose own description contains a ``## Transcript`` line."""
        write_item(instance, urls=[VIDEO_URL])
        info = json.loads(fixture_text("youtube", "info-without-captions.json"))
        info["description"] = (
            "Chapters below.\n\n## Transcript\n\nauto-generated, see the pinned "
            "comment\n\nNotes: https://example.test/ep-notes"
        )
        driver = YouTubeDriver(probe=lambda _url: info, transport=FakeTransport({}))
        run_mod.run(make_ctx(instance, FakeDriver(), drivers=[driver]))
        park = instance.enrichment_dir / ITEM / f"youtube-{work_hash(VIDEO_URL)[:6]}.md"
        assert "https://example.test/ep-notes" in park.read_text()  # the park wrote it whole
        return park

    def _requeue_for_a_re_drain(self, instance) -> None:
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(
                ledger.load(instance.ledger_path)[work_hash(VIDEO_URL)],
                status=Status.WAITING,
                needs=Need.TRANSCRIBE,
                path=None,
                title=None,
            ),
        )

    def test_a_description_naming_the_transcript_heading_survives_the_drain(self, instance):
        # A description is arbitrary author text, headings included. Reading
        # the park's description back by splitting on the heading truncated
        # it at the author's own line, and the drain then wrote the
        # truncation back — the tail gone from disk, unrecoverable.
        park = self._park_naming_the_transcript_heading(instance)
        transcriber = FakeTranscriber("whisper-local", text="The transcript text.")
        run_mod.run_transcribe(transcribe_ctx(instance, transcriber=transcriber))
        content = park.read_text()
        assert "https://example.test/ep-notes" in content  # and the drain kept it whole
        assert "auto-generated, see the pinned comment" in content
        assert "## Transcript\n\nThe transcript text." in content

    def test_such_a_description_survives_a_re_drain_too(self, instance):
        # Once the file HAS a transcript section, the heading is the split
        # again — and the section the drain appended is the last one.
        park = self._park_naming_the_transcript_heading(instance)
        run_mod.run_transcribe(
            transcribe_ctx(instance, transcriber=FakeTranscriber("whisper-local", text="First."))
        )
        self._requeue_for_a_re_drain(instance)
        run_mod.run_transcribe(
            transcribe_ctx(instance, transcriber=FakeTranscriber("whisper-local", text="Second."))
        )
        content = park.read_text()
        assert "https://example.test/ep-notes" in content
        assert content.endswith("## Transcript\n\nSecond.\n")
        assert "First." not in content
        assert content.count("## Description") == 1

    def test_a_transcript_with_no_description_is_still_its_own_section(self, instance):
        # No description on either side — park or probe. The transcript
        # keeps its heading anyway: without it a re-drain reads the stored
        # transcript back as "description" and stacks itself under it.
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        ctx = transcribe_ctx(
            instance,
            transcriber=FakeTranscriber("whisper-local", text="First pass words."),
            download=FakeDownload(description=""),
        )
        run_mod.run_transcribe(ctx)
        park = instance.root / str(entry_for(ctx, VIDEO_URL).path)
        _, body = read_enrichment(park)
        assert body == "## Transcript\n\nFirst pass words."
        self._requeue_for_a_re_drain(instance)
        run_mod.run_transcribe(
            transcribe_ctx(
                instance,
                transcriber=FakeTranscriber("whisper-local", text="Second pass words."),
                download=FakeDownload(description=""),
            )
        )
        _, body = read_enrichment(park)
        assert body == "## Transcript\n\nSecond pass words."

    def test_drained_meta_shape_matches_the_captions_path(self, instance, tmp_path):
        # One frontmatter shape per kind, whichever route produced the
        # transcript: the drain's meta keys are exactly
        # the captions path's.
        entry = seed_waiting(instance)
        acquired = acquire_youtube_audio(entry, tmp_path / "park.md", tmp_path, FakeDownload())
        assert isinstance(acquired, Acquired)
        assert set(acquired.meta) == set(_video_meta({}))

    def test_bad_audio_is_manual_and_the_audio_is_kept(self, instance):
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        angry = FakeTranscriber(raise_=ProviderInputError("could not decode the audio"))
        ctx = transcribe_ctx(instance, transcriber=angry)
        run_mod.run_transcribe(ctx)
        entry = entry_for(ctx, VIDEO_URL)
        assert entry.status is Status.MANUAL
        assert "could not decode" in (entry.reason or "")
        assert audio_files(instance) == [f"{work_hash(VIDEO_URL)}.m4a"]  # kept for the human

    def test_call_time_capability_failure_stays_waiting(self, instance):
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        flaky = FakeTranscriber(raise_=ProviderUnavailableError("whisper-api returned HTTP 429"))
        ctx = transcribe_ctx(instance, transcriber=flaky)
        run_mod.run_transcribe(ctx)
        entry = entry_for(ctx, VIDEO_URL)
        assert entry.status is Status.WAITING
        assert entry.needs is Need.TRANSCRIBE
        assert "HTTP 429" in (entry.reason or "")
        assert audio_files(instance) == [f"{work_hash(VIDEO_URL)}.m4a"]  # retries reuse it

    def test_transient_acquisition_failure_takes_the_blocked_lifecycle(self, instance):
        # Acquisition failures are NOT provider failures — a failed audio
        # download is blocked with attempts, never no-clock waiting.
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        download = FakeDownload(raise_=ProbeError("HTTP Error 429: Too Many Requests"))
        ctx = transcribe_ctx(instance, download=download)
        run_mod.run_transcribe(ctx)
        entry = entry_for(ctx, VIDEO_URL)
        assert entry.status is Status.BLOCKED
        assert entry.attempts == 1
        assert entry.needs is Need.TRANSCRIBE  # the typed routing signal
        assert (entry.reason or "").startswith("audio acquisition failed")

    def test_acquisition_failures_escalate_manual_at_the_last_attempt(self, instance):
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        failing = FakeDownload(raise_=ProbeError("HTTP Error 429: Too Many Requests"))
        for expected_attempts in range(1, run_mod.MAX_BLOCKED_ATTEMPTS):
            now = retry_clock(expected_attempts - 1)
            run_mod.run_transcribe(transcribe_ctx(instance, download=failing, now=now))
            entry = ledger.load(instance.ledger_path)[work_hash(VIDEO_URL)]
            assert entry.status is Status.BLOCKED
            assert entry.attempts == expected_attempts
        last = transcribe_ctx(
            instance, download=failing, now=retry_clock(run_mod.MAX_BLOCKED_ATTEMPTS - 1)
        )
        run_mod.run_transcribe(last)
        entry = ledger.load(instance.ledger_path)[work_hash(VIDEO_URL)]
        assert entry.status is Status.MANUAL
        assert f"still blocked after {run_mod.MAX_BLOCKED_ATTEMPTS} attempts" in (
            entry.reason or ""
        )
        assert "audio acquisition failed" in (entry.reason or "")
        # Manual is terminal for the mechanical drain — no further attempts.
        run_mod.run_transcribe(last)
        assert ledger.load(instance.ledger_path)[work_hash(VIDEO_URL)].status is Status.MANUAL

    def test_a_rerun_acquisition_giving_up_parks_manual_over_its_park_file(self, instance):
        # A rerun keeps a landing its FETCH failed to replace. A transcribe
        # job's stored file is the park its fetch wrote — a description
        # still owed its transcript — so giving up on it stays a manual park.
        park = self._park_through_the_driver(instance)
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(
                ledger.load(instance.ledger_path)[work_hash(VIDEO_URL)], rerun=True
            ),
        )
        failing = FakeDownload(raise_=ProbeError("HTTP Error 429: Too Many Requests"))
        for failed in range(run_mod.MAX_BLOCKED_ATTEMPTS):
            now = retry_clock(failed)
            run_mod.run_transcribe(transcribe_ctx(instance, download=failing, now=now))
        entry = ledger.load(instance.ledger_path)[work_hash(VIDEO_URL)]
        assert (entry.status, entry.rerun) == (Status.MANUAL, True)
        assert park.is_file()

    def test_blocked_acquisition_retry_routes_back_to_the_drain_and_completes(self, instance):
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        failing = FakeDownload(raise_=ProbeError("HTTP Error 429: Too Many Requests"))
        run_mod.run_transcribe(transcribe_ctx(instance, download=failing))
        assert ledger.load(instance.ledger_path)[work_hash(VIDEO_URL)].status is Status.BLOCKED
        # The world recovers: the blocked retry goes straight back through
        # the transcribe path (never the driver) and completes.
        ctx = transcribe_ctx(instance, now=retry_clock(1))
        run_mod.run_transcribe(ctx)
        assert entry_for(ctx, VIDEO_URL).status is Status.DONE

    def test_a_blocked_acquisition_waits_out_its_backoff(self, instance):
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        failing = FakeDownload(raise_=ProbeError("HTTP Error 429: Too Many Requests"))
        run_mod.run_transcribe(transcribe_ctx(instance, download=failing))
        recovered = FakeDownload()
        early = FIRST_DUE - datetime.timedelta(seconds=1)
        held = transcribe_ctx(instance, download=recovered, now=lambda: early)
        run_mod.run_transcribe(held)
        assert recovered.calls == []
        assert entry_for(held, VIDEO_URL).status is Status.BLOCKED
        due = transcribe_ctx(instance, download=recovered, now=retry_clock(1))
        run_mod.run_transcribe(due)
        assert len(recovered.calls) == 1
        assert entry_for(due, VIDEO_URL).status is Status.DONE

    def test_the_transcribe_drain_names_the_jobs_its_backoff_holds(self, instance):
        # A held page is outside the verb's scope: it names transcribe jobs only.
        page = "https://example.test/an-article"
        write_item(instance, urls=[VIDEO_URL, page])
        seed_waiting(instance)
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(page),
                url=page,
                item=ITEM,
                kind=Kind.WEB,
                status=Status.BLOCKED,
                attempts=1,
                engine="0.2.0",
                date=TODAY,
                at=NOW,
                reason="HTTP 429",
            ),
        )
        failing = FakeDownload(raise_=ProbeError("HTTP Error 429: Too Many Requests"))
        run_mod.run_transcribe(transcribe_ctx(instance, download=failing))
        early = FIRST_DUE - datetime.timedelta(seconds=1)
        report = run_mod.run_transcribe(transcribe_ctx(instance, now=lambda: early))
        assert "1 blocked unit waits out its backoff — it falls due 2026-08-20 10:01 UTC" in report

    def test_blocked_retry_routes_by_the_typed_field_not_the_reason_wording(self, instance):
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        failing = FakeDownload(raise_=ProbeError("HTTP Error 429: Too Many Requests"))
        run_mod.run_transcribe(transcribe_ctx(instance, download=failing))
        blocked = ledger.load(instance.ledger_path)[work_hash(VIDEO_URL)]
        assert blocked.needs is Need.TRANSCRIBE
        # Reword the parked prose entirely — routing must survive it.
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(blocked, reason="the tube said no; try again later"),
        )
        ctx = transcribe_ctx(instance, now=retry_clock(1))
        run_mod.run_transcribe(ctx)
        assert entry_for(ctx, VIDEO_URL).status is Status.DONE

    def test_prose_mimicking_the_old_acquisition_wording_never_routes(self, instance):
        # A session-authored reason lives in the same namespace as the
        # engine's park wording; without `needs` it must not become a
        # transcribe job.
        page = "https://example.test/an-article"
        write_item(instance, urls=[page])
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=work_hash(page),
                url=page,
                item=ITEM,
                kind=Kind.WEB,
                status=Status.BLOCKED,
                attempts=1,
                reason="audio acquisition failed: session note, not a signal",
                engine="0.2.0",
                date=TODAY,
            ),
        )
        ctx = transcribe_ctx(instance)
        run_mod.run_transcribe(ctx)
        after = ledger.load(instance.ledger_path)[work_hash(page)]
        assert after.status is Status.BLOCKED  # untouched — not transcribe work
        assert after.attempts == 1

    def test_confirmed_gone_video_is_dead(self, instance):
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        download = FakeDownload(raise_=ProbeError("Video unavailable. This video was removed"))
        ctx = transcribe_ctx(instance, download=download)
        run_mod.run_transcribe(ctx)
        assert entry_for(ctx, VIDEO_URL).status is Status.DEAD

    def test_no_provider_notes_and_drains_nothing(self, instance):
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        broken = FakeTranscriber(ok=False, reason="faster-whisper not importable")
        ctx = transcribe_ctx(instance, transcriber=broken)
        report = run_mod.run_transcribe(ctx)
        assert "no transcription provider available" in report
        assert "faster-whisper not importable" in report
        assert entry_for(ctx, VIDEO_URL).status is Status.WAITING

    def test_first_run_model_download_is_noted(self, instance):
        # The report surfaces the slow first run.
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        fresh = FakeTranscriber(
            "whisper-local", reason="model 'medium' is not cached yet — downloads on first use"
        )
        ctx = transcribe_ctx(instance, transcriber=fresh)
        report = run_mod.run_transcribe(ctx)
        assert "not cached yet" in report

    def test_default_limit_is_ten_per_run(self, instance):
        urls = [f"https://youtube.com/watch?v=v{n:02d}" for n in range(12)]
        write_item(instance, urls=urls)
        for url in urls:
            seed_waiting(instance, url)
        ctx = transcribe_ctx(instance)
        run_mod.run_transcribe(ctx)  # default limit: TRANSCRIBE_RUN_CAP
        entries = ledger.load(instance.ledger_path)
        done = [e for e in entries.values() if e.status is Status.DONE]
        waiting = [e for e in entries.values() if e.status is Status.WAITING]
        assert len(done) == TRANSCRIBE_RUN_CAP
        assert len(waiting) == 2
        run_mod.run_transcribe(transcribe_ctx(instance))
        entries = ledger.load(instance.ledger_path)
        assert all(e.status is Status.DONE for e in entries.values() if e.kind is Kind.YOUTUBE)

    def test_explicit_limit_overrides(self, instance):
        urls = [f"https://youtube.com/watch?v=v{n:02d}" for n in range(3)]
        write_item(instance, urls=urls)
        for url in urls:
            seed_waiting(instance, url)
        run_mod.run_transcribe(transcribe_ctx(instance), limit=1)
        statuses = sorted(e.status.value for e in ledger.load(instance.ledger_path).values())
        assert statuses == ["done", "waiting", "waiting"]

    def test_failed_acquisitions_do_not_burn_the_limit_budget(self, instance):
        # The cap bounds attempts that REACH a provider — a failed
        # download must not starve the drainable rest of the cohort.
        urls = [f"https://youtube.com/watch?v=v{n:02d}" for n in range(3)]
        write_item(instance, urls=urls)
        for url in urls:
            seed_waiting(instance, url)
        good = FakeDownload()

        def download(url, cache_dir, stem):
            if url == urls[0]:
                raise ProbeError("HTTP Error 429: Too Many Requests")
            return good(url, cache_dir, stem)

        run_mod.run_transcribe(transcribe_ctx(instance, download=download), limit=1)
        statuses = sorted(e.status.value for e in ledger.load(instance.ledger_path).values())
        # The first unit's failed acquisition spent nothing: the second
        # reached the provider (the whole budget), the third deferred.
        assert statuses == ["blocked", "done", "waiting"]

    def test_provider_missing_passes_do_not_burn_the_run_cap(self, instance):
        urls = [f"https://youtube.com/watch?v=v{n:02d}" for n in range(TRANSCRIBE_RUN_CAP + 2)]
        write_item(instance, urls=urls)
        for url in urls:
            seed_waiting(instance, url)
        # The drain seam reports available but no capability registry is
        # wired: every unit re-parks waiting without reaching a provider —
        # none of those passes may count against the per-run cap.
        ctx = make_ctx(
            instance,
            FakeDriver(),
            provider_available=lambda _need, _fmt: Availability(ok=True),
        )
        report = run_mod.run(ctx)
        assert "transcription capped" not in report
        entries = ledger.load(instance.ledger_path)
        assert all(e.status is Status.WAITING for e in entries.values() if e.kind is Kind.YOUTUBE)


class TestPodcastDrain:
    APPLE_URL = "https://podcasts.apple.com/us/podcast/engineering/id9990001?i=8880042"
    # Keyed by the show id (9990001), not the ?i= episode id — the lookup
    # API resolves show ids only.
    LOOKUP_URL = "https://itunes.apple.com/lookup?id=9990001&entity=podcastEpisode&limit=200"
    FEED_URL = "https://feeds.pods.test/engineering-distilled.rss"
    ENCLOSURE = "https://cdn.pods.test/ed/ep42.mp3?sig=abc123"

    def park_via_driver(self, instance, *, feed: str | None = None) -> run_mod.RunContext:
        """Run the real podcast driver so the park writes its enclosure record."""
        write_item(instance, urls=[self.APPLE_URL])
        transport = FakeTransport(
            {
                self.LOOKUP_URL: html_response(fixture_text("podcast", "itunes-lookup.json")),
                self.FEED_URL: html_response(
                    feed if feed is not None else fixture_text("podcast", "feed.xml")
                ),
            }
        )
        ctx = make_ctx(
            instance,
            FakeDriver(),
            drivers=[PodcastDriver(transport=transport)],
            transport=transport,
        )
        run_mod.run(ctx)
        return ctx

    def entry(self, instance) -> LedgerEntry:
        driver = PodcastDriver()
        canonical = driver.canonical(self.APPLE_URL)
        return ledger.load(instance.ledger_path)[work_hash(canonical)]

    def noteless_feed(self) -> str:
        """The fixture feed with the matched episode's show notes removed."""
        feed = fixture_text("podcast", "feed.xml")
        return re.sub(r"\s*<description>.*?</description>", "", feed, count=1, flags=re.DOTALL)

    def drain(self, instance, *, text: str = "Episode words.") -> run_mod.RunContext:
        """One transcribe drain against a canned enclosure download."""
        transcriber = FakeTranscriber("whisper-local", text=text, model="medium")
        transport = FakeTransport({self.ENCLOSURE: html_response("AUDIO-BYTES")})
        ctx = transcribe_ctx(instance, transcriber=transcriber, transport=transport)
        run_mod.run_transcribe(ctx)
        return ctx

    def test_the_prompt_anchors_on_title_and_show(self, instance):
        # The names go LAST so an overflowing prompt loses vocabulary, not
        # them — and the show has to actually be one of them.
        self.park_via_driver(instance)
        transcriber = FakeTranscriber("whisper-local", text="words", model="medium")
        transport = FakeTransport({self.ENCLOSURE: html_response("AUDIO-BYTES")})
        ctx = transcribe_ctx(instance, transcriber=transcriber, transport=transport)
        run_mod.run_transcribe(ctx)
        [(_audio, prompt)] = transcriber.calls
        assert prompt.endswith("Ledgers as Work Queues — Engineering Distilled")

    def test_a_fresh_instance_grows_its_cache_path_on_first_download(self, instance):
        # cache/ is gitignored, so a fresh clone has neither it nor
        # cache/audio/ — the first enclosure download creates both.
        self.park_via_driver(instance)
        shutil.rmtree(instance.cache_dir, ignore_errors=True)
        self.drain(instance)
        assert self.entry(instance).status is Status.DONE

    def test_park_writes_show_notes_with_the_enclosure_pointer(self, instance):
        self.park_via_driver(instance)
        entry = self.entry(instance)
        assert entry.status is Status.WAITING
        assert entry.needs is Need.TRANSCRIBE
        assert entry.path is None  # path is success-only
        record = instance.enrichment_dir / ITEM / f"podcast-{entry.hash[:6]}.md"
        fields, body = read_enrichment(record)
        assert fields["enclosure"] == self.ENCLOSURE  # the drain's re-fetch pointer
        assert fields["title"] == "Ledgers as Work Queues"
        assert "[Ada Guest](https://example.test/guest)" in body

    def test_park_is_not_cognitive_work_yet(self, instance):
        ctx = self.park_via_driver(instance)
        report = run_mod.run(ctx)  # a second run: nothing new
        assert "Nothing to report from this run" in report

    def test_park_file_appears_in_the_items_enrichment_listing(self, instance):
        # The frontmatter refresh keys on every write, not only counted
        # outcomes — a waiting park's file must show in `enrichment:`
        # deterministically.
        self.park_via_driver(instance)
        entry = self.entry(instance)
        assert entry.status is Status.WAITING
        item = corpus.read_item(instance.corpus_dir / "2026" / f"{ITEM}.md")
        assert f"podcast-{entry.hash[:6]}.md" in item.enrichment

    def test_no_show_notes_park_still_writes_the_enclosure_pointer(self, instance):
        # Blocker regression: an episode without <description> parks
        # with body=None — the park file must exist anyway, because the
        # drain re-fetches audio from ITS frontmatter; without it the unit
        # would loop manual ("re-resolve") forever.
        self.park_via_driver(instance, feed=self.noteless_feed())
        entry = self.entry(instance)
        assert entry.status is Status.WAITING
        record = instance.enrichment_dir / ITEM / f"podcast-{entry.hash[:6]}.md"
        fields, body = read_enrichment(record)
        assert fields["enclosure"] == self.ENCLOSURE
        assert fields["title"] == "Ledgers as Work Queues"
        assert body == ""

    def test_no_show_notes_drain_succeeds_and_redrain_never_duplicates(self, instance):
        self.park_via_driver(instance, feed=self.noteless_feed())
        entry = self.entry(instance)
        self.drain(instance)
        drained = ledger.load(instance.ledger_path)[entry.hash]
        assert drained.status is Status.DONE
        _, body = read_enrichment(instance.root / str(drained.path))
        assert body == "## Transcript\n\nEpisode words."
        # Re-drain (requeue/heal): the stored transcript opens the body, so
        # a naive notes split would hand it back as "show notes" and
        # duplicate it in front of the fresh transcript.
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash=drained.hash,
                url=drained.url,
                item=drained.item,
                kind=Kind.PODCAST,
                status=Status.WAITING,
                needs=Need.TRANSCRIBE,
                reason="requeued for a re-drain",
                engine="0.2.0",
                date=TODAY,
            ),
        )
        self.drain(instance)
        final = ledger.load(instance.ledger_path)[entry.hash]
        assert final.status is Status.DONE
        _, body = read_enrichment(instance.root / str(final.path))
        assert body.count("## Transcript") == 1
        assert body.count("Episode words.") == 1

    def test_show_notes_naming_the_transcript_heading_survive_the_drain(self, instance):
        # Show notes are the publisher's prose, and one that publishes its
        # own transcript writes exactly this heading.
        feed = fixture_text("podcast", "feed.xml").replace(
            "<p>We discuss append-only ledgers with "
            '<a href="https://example.test/guest">Ada Guest</a>.</p>',
            "<p>We discuss append-only ledgers.</p><p>## Transcript</p>"
            "<p>Full text at https://engineering-distilled.test/ep42</p>",
        )
        self.park_via_driver(instance, feed=feed)
        entry = self.entry(instance)
        record = instance.enrichment_dir / ITEM / f"podcast-{entry.hash[:6]}.md"
        assert "https://engineering-distilled.test/ep42" in record.read_text()
        self.drain(instance)
        _, body = read_enrichment(
            instance.root / str(ledger.load(instance.ledger_path)[entry.hash].path)
        )
        assert "https://engineering-distilled.test/ep42" in body
        assert body.endswith("## Transcript\n\nEpisode words.")

    def test_partial_download_is_deleted_and_refetched_never_reused(self, instance):
        # A crash mid-download leaves yt-dlp-style partials in the cache;
        # transcribing one would ledger truncated audio as done.
        self.park_via_driver(instance)
        entry = self.entry(instance)
        audio_dir = instance.cache_dir / "audio"
        audio_dir.mkdir(parents=True)
        (audio_dir / f"{entry.hash}.mp3.part").write_bytes(b"TRUNCATED")
        transcriber = FakeTranscriber("whisper-local", text="Episode words.", model="medium")
        transport = FakeTransport({self.ENCLOSURE: html_response("AUDIO-BYTES")})
        ctx = transcribe_ctx(instance, transcriber=transcriber, transport=transport)
        run_mod.run_transcribe(ctx)
        assert ledger.load(instance.ledger_path)[entry.hash].status is Status.DONE
        # The enclosure was re-fetched — the partial never reached whisper.
        assert ("GET", self.ENCLOSURE) in transport.calls
        assert transcriber.calls[0][0].name == f"{entry.hash}.mp3"
        assert audio_files(instance) == []  # partial deleted, audio deleted on success

    def test_drain_gets_enclosure_appends_transcript_deletes_audio(self, instance):
        self.park_via_driver(instance)
        entry = self.entry(instance)
        transcriber = FakeTranscriber("whisper-local", text="Episode words.", model="medium")
        transport = FakeTransport(
            {
                self.ENCLOSURE: html_response("AUDIO-BYTES"),
            }
        )
        ctx = transcribe_ctx(instance, transcriber=transcriber, transport=transport)
        run_mod.run_transcribe(ctx)

        drained = ledger.load(instance.ledger_path)[entry.hash]
        assert drained.status is Status.DONE
        record = instance.root / str(drained.path)
        fields, body = read_enrichment(record)
        assert fields["via"] == "whisper-local"
        assert fields["model"] == "medium"
        assert fields["enclosure"] == self.ENCLOSURE  # the re-fetch pointer survives
        assert body.index("Ada Guest") < body.index("## Transcript")  # notes, then transcript
        assert body.rstrip().endswith("Episode words.")
        # Priming used title + show notes vocabulary.
        prompt = transcriber.calls[0][1]
        assert "Ledgers as Work Queues" in prompt
        assert audio_files(instance) == []  # deleted on success

    def test_enclosure_fetch_failure_takes_the_blocked_lifecycle(self, instance):
        self.park_via_driver(instance)
        transport = FakeTransport({self.ENCLOSURE: OSError("connection reset")})
        ctx = transcribe_ctx(instance, transport=transport)
        run_mod.run_transcribe(ctx)
        entry = ledger.load(instance.ledger_path)[self.entry(instance).hash]
        assert entry.status is Status.BLOCKED
        assert entry.attempts == 1
        assert entry.needs is Need.TRANSCRIBE  # the typed routing signal
        assert (entry.reason or "").startswith("audio acquisition failed")

    def test_truncated_enclosure_is_blocked_never_an_engine_error(self, instance):
        # A server hanging up mid-body is the routine failure for a 100MB
        # enclosure; the IncompleteRead it raises is not an OSError, so
        # unnormalized it landed `error` + a filed issue, frozen until the
        # next engine release.
        self.park_via_driver(instance)
        entry = self.entry(instance)
        record = instance.enrichment_dir / ITEM / f"podcast-{entry.hash[:6]}.md"
        with truncating_server() as url:
            record.write_text(
                record.read_text(encoding="utf-8").replace(self.ENCLOSURE, url), encoding="utf-8"
            )
            ctx = transcribe_ctx(instance, transport=urllib_transport)
            run_mod.run_transcribe(ctx)
        drained = ledger.load(instance.ledger_path)[entry.hash]
        assert drained.status is Status.BLOCKED
        assert drained.attempts == 1
        assert "truncated response body" in (drained.reason or "")
        # The issue filer fires on `error` outcomes only — none here.
        assert drained.error is None

    def test_cdn_error_page_takes_the_blocked_lifecycle_not_manual(self, instance):
        # A 200 carrying an error page cached as <hash>.mp3 decoded as
        # garbage and parked the episode manual forever; nothing about the
        # EPISODE was learned, so it is blocked and retried.
        self.park_via_driver(instance)
        page = html_response("<!DOCTYPE html>\n<html><body>Access denied</body></html>")
        ctx = transcribe_ctx(instance, transport=FakeTransport({self.ENCLOSURE: page}))
        run_mod.run_transcribe(ctx)
        entry = ledger.load(instance.ledger_path)[self.entry(instance).hash]
        assert entry.status is Status.BLOCKED
        assert entry.attempts == 1
        assert entry.needs is Need.TRANSCRIBE
        assert "HTML page" in (entry.reason or "")
        assert audio_files(instance) == []  # the page never became cached "audio"

    def test_real_audio_that_will_not_decode_still_parks_manual(self, instance):
        # The guards must not swallow the genuine bad-audio case: bytes
        # that are not markup reach the provider, and its verdict stands.
        self.park_via_driver(instance)
        angry = FakeTranscriber(raise_=ProviderInputError("could not decode the audio"))
        transport = FakeTransport({self.ENCLOSURE: html_response("AUDIO-BYTES")})
        ctx = transcribe_ctx(instance, transcriber=angry, transport=transport)
        run_mod.run_transcribe(ctx)
        entry = ledger.load(instance.ledger_path)[self.entry(instance).hash]
        assert entry.status is Status.MANUAL
        # The provider's verdict, whole and alone — the caption disposition
        # an instagram unit carries is instagram's, never a podcast's.
        assert entry.reason == "could not decode the audio"

    def test_gone_enclosure_is_manual_with_the_reresolve_route(self, instance):
        # A 404ing enclosure is often an expired signed URL — the episode is
        # NOT confirmed gone; manual, with the requeue route stated.
        self.park_via_driver(instance)
        transport = FakeTransport(
            {self.ENCLOSURE: HttpResponse(status=404, content_type="text/html", body=b"")}
        )
        ctx = transcribe_ctx(instance, transport=transport)
        run_mod.run_transcribe(ctx)
        entry = ledger.load(instance.ledger_path)[self.entry(instance).hash]
        assert entry.status is Status.MANUAL
        assert "re-resolves" in (entry.reason or "")

    def test_missing_enrichment_record_is_manual(self, instance):
        write_item(instance, urls=["https://feeds.pods.test/x.rss"])
        seed_waiting(instance, "https://feeds.pods.test/x.rss", kind=Kind.PODCAST)
        ctx = transcribe_ctx(instance)
        run_mod.run_transcribe(ctx)
        entry = ledger.load(instance.ledger_path)[work_hash("https://feeds.pods.test/x.rss")]
        assert entry.status is Status.MANUAL
        assert "no enrichment record" in (entry.reason or "")


class TestInstagramDrain:
    """A reel parks with its caption and the proxy pointer, then transcribes."""

    POST_URL = post_url(REEL_CODE)
    ENCLOSURE = probe_url(REEL_CODE, 1)
    CAPTION = "Ledger mechanics with anydoc and CTranslate2"
    PARKED_BODY = f"@ada — March 18, 2025\n\n{CAPTION}"

    def park_via_driver(self, instance) -> run_mod.RunContext:
        """Run the real instagram driver so the park writes its proxy pointer."""
        write_item(instance, urls=[self.POST_URL])
        transport = FakeTransport(
            {
                self.POST_URL: og_page(caption=self.CAPTION, code=REEL_CODE),
                **walk(REEL_CODE, "video/mp4"),
            }
        )
        ctx = make_ctx(
            instance,
            FakeDriver(),
            drivers=[
                InstagramDriver(
                    base_url=PROXY_BASE, transport=transport, pace=lambda _seconds: None
                )
            ],
            transport=transport,
        )
        run_mod.run(ctx)
        return ctx

    def video(self) -> HttpResponse:
        """What the proxy's 302 lands on: MP4 bytes, straight from the CDN."""
        return HttpResponse(
            status=200, content_type="video/mp4", body=b"\x00\x00\x00\x18ftypmp42VIDEO-BYTES"
        )

    def record(self, instance, entry: LedgerEntry) -> Path:
        return instance.enrichment_dir / ITEM / f"instagram-{entry.hash[:6]}.md"

    def drain(
        self, instance, *, transcriber=None, transport=None, hears=None, now=None
    ) -> run_mod.RunContext:
        """One transcribe drain against a canned proxy download."""
        if transport is None:
            transport = FakeTransport({self.ENCLOSURE: self.video()})
        ctx = transcribe_ctx(
            instance, transcriber=transcriber, transport=transport, hears=hears, now=now
        )
        run_mod.run_transcribe(ctx)
        return ctx

    def test_one_run_takes_a_reel_from_fetch_to_transcript(self, instance):
        # The field defect: the park landed and the run ended with whisper
        # active, so every reel cost a second run (or a hand-run drain
        # verb) while the wait reason claimed no provider existed. A park
        # the run itself can drain re-queues and drains in the same run.
        write_item(instance, urls=[self.POST_URL])
        transport = FakeTransport(
            {
                self.POST_URL: og_page(caption=self.CAPTION, code=REEL_CODE),
                **walk(REEL_CODE, "video/mp4"),
                self.ENCLOSURE: self.video(),
            }
        )
        caps = Capabilities(
            transcribers=(FakeTranscriber("whisper-local", text="Reel words.", model="medium"),),
            extractors=(),
        )
        ctx = make_ctx(
            instance,
            FakeDriver(),
            drivers=[
                InstagramDriver(
                    base_url=PROXY_BASE, transport=transport, pace=lambda _seconds: None
                )
            ],
            transport=transport,
            capabilities=caps,
            provider_available=caps.available,
        )
        report = run_mod.run(ctx)
        entry = entry_for(ctx, self.POST_URL)
        assert entry.status is Status.DONE
        fields, body = read_enrichment(instance.root / str(entry.path))
        assert fields["via"] == "whisper-local"
        assert "Reel words." in body
        assert self.CAPTION in body  # the park's caption survives the landing
        assert "Waiting on the engine" not in report  # nothing survived the session
        assert audio_files(instance) == []  # the transcript superseded the audio

    def test_a_mixed_carousel_lands_its_stills_beside_its_transcript(self, instance):
        # The field defect: an 8-slide post with one video had its seven
        # stills dropped at the park, and the item was digested on the
        # caption and the transcript alone. Both halves land in one run now.
        write_item(instance, urls=[self.POST_URL])
        stills = {
            image_url(REEL_CODE, index): HttpResponse(
                status=200, content_type="image/jpeg", body=f"still-{index}".encode()
            )
            for index in (1, 3)
        }
        transport = FakeTransport(
            {
                self.POST_URL: og_page(caption=self.CAPTION, code=REEL_CODE),
                **walk(REEL_CODE, "image/jpeg", "video/mp4", "image/jpeg"),
                probe_url(REEL_CODE, 2): self.video(),
                **stills,
            }
        )
        caps = Capabilities(
            transcribers=(FakeTranscriber("whisper-local", text="Reel words.", model="medium"),),
            extractors=(),
        )
        ctx = make_ctx(
            instance,
            FakeDriver(),
            drivers=[
                InstagramDriver(
                    base_url=PROXY_BASE, transport=transport, pace=lambda _seconds: None
                )
            ],
            transport=transport,
            capabilities=caps,
            provider_available=caps.available,
        )
        run_mod.run(ctx)
        entries = ledger.load(instance.ledger_path)
        assert entries[work_hash(self.POST_URL)].status is Status.DONE
        landed = {
            url: entries[work_hash(url)].path for url in (image_url(REEL_CODE, i) for i in (1, 3))
        }
        assert landed == {
            image_url(REEL_CODE, 1): f"enrichment/{ITEM}/media-0.jpg",
            image_url(REEL_CODE, 3): f"enrichment/{ITEM}/media-1.jpg",
        }
        assert (instance.root / f"enrichment/{ITEM}/media-1.jpg").read_bytes() == b"still-3"
        _fields, body = read_enrichment(instance.root / str(entries[work_hash(self.POST_URL)].path))
        assert "Reel words." in body

    def test_a_park_with_no_provider_still_rests_across_the_run(self, instance):
        # The other side of the re-queue: the drain predicate is the next
        # run's, so a capability-missing park rests exactly as before.
        ctx = self.park_via_driver(instance)
        entry = entry_for(ctx, self.POST_URL)
        assert entry.status is Status.WAITING
        assert entry.needs is Need.TRANSCRIBE

    def test_drain_gets_the_video_appends_the_transcript_deletes_the_audio(self, instance):
        ctx = self.park_via_driver(instance)
        parked = entry_for(ctx, self.POST_URL)
        assert parked.status is Status.WAITING
        assert parked.needs is Need.TRANSCRIBE
        transcriber = FakeTranscriber("whisper-local", text="Reel words.", model="medium")
        drained = entry_for(self.drain(instance, transcriber=transcriber), self.POST_URL)

        assert drained.status is Status.DONE
        fields, body = read_enrichment(instance.root / str(drained.path))
        assert fields["via"] == "whisper-local"
        assert fields["model"] == "medium"
        assert fields["enclosure"] == self.ENCLOSURE  # the re-fetch pointer survives
        assert fields["author"] == "Ada Lovelace (@ada)"
        assert body == f"{self.PARKED_BODY}\n\n## Transcript\n\nReel words."
        # Priming: the author is the anchor and goes LAST, the caption is
        # the vocabulary in front of it.
        prompt = transcriber.calls[0][1]
        assert prompt.endswith(" — Ada Lovelace (@ada)")
        assert self.CAPTION in prompt
        # The proxy URL carries no extension of its own.
        assert transcriber.calls[0][0].name == f"{drained.hash}.mp4"
        assert audio_files(instance) == []  # deleted on success

    def test_cached_video_is_reused_never_downloaded_twice(self, instance):
        entry = entry_for(self.park_via_driver(instance), self.POST_URL)
        audio_dir = instance.cache_dir / "audio"
        audio_dir.mkdir(parents=True)
        (audio_dir / f"{entry.hash}.mp4").write_bytes(b"CACHED-VIDEO")
        transcriber = FakeTranscriber("whisper-local", text="Reel words.", model="medium")
        # An empty transport: re-downloading would be a loud unknown fetch.
        transport = FakeTransport({})
        ctx = self.drain(instance, transcriber=transcriber, transport=transport)
        assert entry_for(ctx, self.POST_URL).status is Status.DONE
        assert ("GET", self.ENCLOSURE) not in transport.calls
        # The pre-seeded file itself reached the provider, and left with it.
        assert transcriber.calls[0][0] == audio_dir / f"{entry.hash}.mp4"
        assert audio_files(instance) == []

    def test_missing_enrichment_record_is_manual(self, instance):
        write_item(instance, urls=[self.POST_URL])
        seed_waiting(instance, self.POST_URL, kind=Kind.INSTAGRAM)
        entry = entry_for(self.drain(instance), self.POST_URL)
        assert entry.status is Status.MANUAL
        assert "no enrichment record" in (entry.reason or "")
        assert "instagram driver re-resolves" in (entry.reason or "")

    def test_a_record_without_the_pointer_is_manual(self, instance):
        ctx = self.park_via_driver(instance)
        record = self.record(instance, entry_for(ctx, self.POST_URL))
        record.write_text(
            "\n".join(
                line
                for line in record.read_text(encoding="utf-8").split("\n")
                if not line.startswith("enclosure: ")
            ),
            encoding="utf-8",
        )
        entry = entry_for(self.drain(instance), self.POST_URL)
        assert entry.status is Status.MANUAL
        assert "no enclosure URL" in (entry.reason or "")
        assert "instagram driver re-resolves" in (entry.reason or "")

    def test_a_dead_proxy_url_is_manual_never_dead(self, instance):
        # The URL that 404s is the proxy's, and the proxy is unmaintained —
        # dying is its expected end and says nothing about the reel.
        self.park_via_driver(instance)
        gone = HttpResponse(status=404, content_type="text/html", body=b"")
        ctx = self.drain(instance, transport=FakeTransport({self.ENCLOSURE: gone}))
        entry = entry_for(ctx, self.POST_URL)
        assert entry.status is Status.MANUAL
        assert "media proxy stopped serving the video" in (entry.reason or "")
        assert "instagram_base_url" in (entry.reason or "")

    def test_a_proxy_error_page_is_blocked_not_manual(self, instance):
        # An unmaintained freebie serves error pages under a 200; nothing
        # about the reel was learned, so it is retried, not condemned.
        self.park_via_driver(instance)
        page = html_response("<!DOCTYPE html>\n<html><body>Rate limited</body></html>")
        ctx = self.drain(instance, transport=FakeTransport({self.ENCLOSURE: page}))
        entry = entry_for(ctx, self.POST_URL)
        assert entry.status is Status.BLOCKED
        assert entry.attempts == 1
        assert entry.needs is Need.TRANSCRIBE  # the typed routing signal
        assert "HTML page" in (entry.reason or "")
        assert audio_files(instance) == []  # the page never became cached "audio"

    def test_an_empty_proxy_answer_is_blocked(self, instance):
        self.park_via_driver(instance)
        empty = HttpResponse(status=200, content_type="video/mp4", body=b"")
        ctx = self.drain(instance, transport=FakeTransport({self.ENCLOSURE: empty}))
        entry = entry_for(ctx, self.POST_URL)
        assert entry.status is Status.BLOCKED
        assert "empty response body" in (entry.reason or "")
        assert audio_files(instance) == []

    def test_a_reel_past_the_ceiling_parks_with_the_posts_route_out(self, instance, monkeypatch):
        monkeypatch.setattr(transcribe_mod, "POST_VIDEO_MAX_BYTES", 64)
        self.park_via_driver(instance)
        large = HttpResponse(
            status=200, content_type="video/mp4", body=b"\x00" * 65, content_length=1024**3
        )
        ctx = self.drain(instance, transport=FakeTransport({self.ENCLOSURE: large}))
        entry = entry_for(ctx, self.POST_URL)
        assert entry.status is Status.MANUAL
        assert (entry.reason or "").endswith(
            "too large to transcribe here; mark done to keep the stored post as the record"
        )

    def test_no_speech_parks_manual_saying_the_caption_is_the_record(self, instance):
        # Silent and music-only reels are routine here, not an edge — the
        # park reason has to carry the disposition, because the caption on
        # disk is already a usable record of the post.
        ctx = self.park_via_driver(instance)
        silent = FakeTranscriber(
            raise_=ProviderInputError("whisper-local heard no speech in the audio")
        )
        entry = entry_for(self.drain(instance, transcriber=silent), self.POST_URL)
        assert entry.status is Status.MANUAL
        assert (entry.reason or "").startswith("whisper-local heard no speech in the audio")
        assert "the caption is already stored" in (entry.reason or "")
        assert "mark done to keep it as the record" in (entry.reason or "")
        # The record the reason offers is really there.
        assert self.CAPTION in self.record(instance, entry_for(ctx, self.POST_URL)).read_text(
            encoding="utf-8"
        )


class TestInstagramRerun:
    def test_a_silent_reel_rerun_still_parks_manual(self, instance):
        # Keeping a rerun's post is x's; a reel's caption park is the record
        # its silent disposition already names.
        drain = TestInstagramDrain()
        ctx = drain.park_via_driver(instance)
        parked = entry_for(ctx, drain.POST_URL)
        ledger.append(instance.ledger_path, dataclasses.replace(parked, rerun=True))
        silent = FakeTranscriber(
            raise_=ProviderInputError("whisper-local heard no speech in the audio")
        )
        entry = entry_for(drain.drain(instance, transcriber=silent), drain.POST_URL)
        assert entry.status is Status.MANUAL
        assert "the caption is already stored" in (entry.reason or "")


class TestXDrain:
    """An x post's video parks with the post's body and its URL, then transcribes."""

    POST_URL = "https://x.com/i/status/800"
    ENCLOSURE = "https://video.example.test/ext_tw_video/800/vid/1280x720/v800.mp4"
    PARKED_BODY = "@ines — Sat Aug 22 14:40:00 +0000 2026\n\n(video post)"

    def responses(self) -> dict[str, HttpResponse]:
        payload = json.loads(fixture_text("fxtwitter", "video-800.json"))
        return {"https://api.fxtwitter.com/status/800": json_response(payload)}

    def video(self) -> HttpResponse:
        return HttpResponse(
            status=200, content_type="video/mp4", body=b"\x00\x00\x00\x18ftypmp42VIDEO-BYTES"
        )

    def ctx(self, instance, transport, **capability) -> run_mod.RunContext:
        return make_ctx(
            instance,
            FakeDriver(),
            drivers=[XDriver(transport=transport, pace=lambda _seconds: None)],
            transport=transport,
            **capability,
        )

    def park_via_driver(self, instance) -> run_mod.RunContext:
        """Run the real x driver so the park writes its video pointer."""
        write_item(instance, urls=[self.POST_URL])
        ctx = self.ctx(instance, FakeTransport(self.responses()))
        run_mod.run(ctx)
        return ctx

    def drain(
        self, instance, *, transcriber=None, transport=None, hears=None
    ) -> run_mod.RunContext:
        if transport is None:
            transport = FakeTransport({self.ENCLOSURE: self.video()})
        ctx = transcribe_ctx(instance, transcriber=transcriber, transport=transport, hears=hears)
        run_mod.run_transcribe(ctx)
        return ctx

    def test_one_run_takes_a_video_post_from_fetch_to_transcript(self, instance):
        # The field defect: the video landed as a media file owing only a
        # description, and a talking-head clip was digested from sampled
        # frames while its substance, all of it in the audio, went unheard.
        write_item(instance, urls=[self.POST_URL])
        transport = FakeTransport({**self.responses(), self.ENCLOSURE: self.video()})
        transcriber = FakeTranscriber("whisper-local", text="Clip words.", model="medium")
        caps = Capabilities(transcribers=(transcriber,), extractors=())
        ctx = self.ctx(instance, transport, capabilities=caps, provider_available=caps.available)
        run_mod.run(ctx)

        entries = ledger.load(instance.ledger_path)
        post = entries[work_hash(self.POST_URL)]
        assert post.status is Status.DONE
        fields, body = read_enrichment(instance.root / str(post.path))
        assert body == f"{self.PARKED_BODY}\n\n## Transcript\n\nClip words."
        keys = [
            line.split(":")[0]
            for line in (instance.root / str(post.path)).read_text(encoding="utf-8").split("\n")
        ]
        assert keys.count("url") == keys.count("fetched") == 1  # never carried over twice
        assert fields["via"] == "whisper-local"
        assert fields["model"] == "medium"
        assert fields["enclosure"] == self.ENCLOSURE  # the re-fetch pointer survives
        assert fields["author"] == "Ines Duarte (@ines)"
        assert holds_transcript(fields, body)  # what a later rerun lands around
        # The author anchors the prompt, last; the post's text is the vocabulary.
        assert transcriber.calls[0][1].endswith(" — Ines Duarte (@ines)")
        assert transcriber.calls[0][0].name == f"{post.hash}.mp4"
        # Heard, never pooled: no media unit, no file owing a description.
        assert [entry for entry in entries.values() if entry.job is Job.MEDIA] == []
        assert audio_files(instance) == []  # the transcript superseded the video

    def one_run(self, instance, transcriber: FakeTranscriber) -> str:
        """Fetch a fresh video post and drain its park in one run."""
        write_item(instance, urls=[self.POST_URL])
        transport = FakeTransport({**self.responses(), self.ENCLOSURE: self.video()})
        caps = Capabilities(transcribers=(transcriber,), extractors=())
        ctx = self.ctx(instance, transport, capabilities=caps, provider_available=caps.available)
        return run_mod.run(ctx)

    def test_one_run_reports_a_fresh_video_post_as_one_new_unit(self, instance):
        # The field report: parked for its video and transcribed in the same
        # run, the post was tallied twice — done, and a waiting nothing was
        # left in — and its first enrichment file was called a rewrite.
        report = self.one_run(instance, FakeTranscriber(text="Clip words."))
        assert report.startswith("## Enrich run — 1 unit processed\n\n**done** 1\n")
        assert f"**{ITEM}**\n  ↳ 1 new enrichment file\n" in report

    def test_a_post_parked_twice_in_its_run_is_one_waiting_unit(self, instance):
        # Drained past its park, then parked again by a provider that failed
        # when called: one unit, one row, in the state the run left it.
        busy = FakeTranscriber(raise_=ProviderUnavailableError("the provider is busy"))
        report = self.one_run(instance, busy)
        assert report.startswith("## Enrich run — 1 unit processed\n\n**waiting** 1\n")
        assert report.count(self.POST_URL) == 1
        assert "the provider is busy" in report

    def test_a_post_transcribed_a_run_after_its_park_lands_its_first_file(self, instance):
        # The file on disk is the park's, and nothing ever landed for the post.
        self.park_via_driver(instance)
        ctx = transcribe_ctx(instance, transport=FakeTransport({self.ENCLOSURE: self.video()}))
        report = run_mod.run_transcribe(ctx)
        assert entry_for(ctx, self.POST_URL).status is Status.DONE
        assert f"**{ITEM}**\n  ↳ 1 new enrichment file\n" in report

    def test_a_rerun_keeps_the_transcript_it_landed(self, instance):
        # The real driver re-parks the post for its video; the stored
        # transcript stands rather than being parked over.
        self.test_one_run_takes_a_video_post_from_fetch_to_transcript(instance)
        landed = entry_for(make_ctx(instance, FakeDriver()), self.POST_URL)
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(landed, status=Status.QUEUED, path=None, rerun=True),
        )
        transport = FakeTransport(self.responses())  # no video: nothing is acquired
        report = " ".join(run_mod.run(self.ctx(instance, transport)).split())
        entry = entry_for(make_ctx(instance, FakeDriver()), self.POST_URL)
        assert (entry.status, entry.path) == (Status.DONE, landed.path)
        assert "Clip words." in read_enrichment(instance.root / str(landed.path))[1]
        assert f"kept the stored transcript of {self.POST_URL}" in report

    def test_the_park_carries_no_transcript_stamp(self, instance):
        # A park carrying `via` tells the drain its body already holds a
        # transcript, and the drain then reads the body by its heading.
        ctx = self.park_via_driver(instance)
        parked = entry_for(ctx, self.POST_URL)
        assert parked.status is Status.WAITING
        assert parked.needs is Need.TRANSCRIBE
        fields, body = read_enrichment(
            instance.root / "enrichment" / ITEM / f"x-{parked.hash[:6]}.md"
        )
        assert "via" not in fields
        assert fields["enclosure"] == self.ENCLOSURE
        assert body == self.PARKED_BODY

    def test_missing_enrichment_record_names_the_x_driver(self, instance):
        write_item(instance, urls=[self.POST_URL])
        seed_waiting(instance, self.POST_URL, kind=Kind.X)
        entry = entry_for(self.drain(instance), self.POST_URL)
        assert entry.status is Status.MANUAL
        assert "no enrichment record" in (entry.reason or "")
        assert "x driver re-resolves" in (entry.reason or "")

    def test_a_dead_video_url_is_manual_never_dead(self, instance):
        # The post was fetched and stored; its video going says nothing
        # about the post.
        self.park_via_driver(instance)
        gone = HttpResponse(status=404, content_type="text/html", body=b"")
        entry = entry_for(
            self.drain(instance, transport=FakeTransport({self.ENCLOSURE: gone})), self.POST_URL
        )
        assert entry.status is Status.MANUAL
        assert "the post's video stopped serving (HTTP 404" in (entry.reason or "")
        assert "x driver re-resolves" in (entry.reason or "")
        assert "mark done to keep the stored post as the record" in (entry.reason or "")

    def test_a_video_error_page_is_blocked_and_retried(self, instance):
        self.park_via_driver(instance)
        page = html_response("<!DOCTYPE html>\n<html><body>Rate limited</body></html>")
        entry = entry_for(
            self.drain(instance, transport=FakeTransport({self.ENCLOSURE: page})), self.POST_URL
        )
        assert entry.status is Status.BLOCKED
        assert entry.needs is Need.TRANSCRIBE

    CEILING = 5 * 1024 * 1024
    ROUTE = "too large to transcribe here; mark done to keep the stored post as the record"

    def large(self, declared: int | None) -> HttpResponse:
        return HttpResponse(
            status=200,
            content_type="video/mp4",
            body=b"\x00" * (self.CEILING + 1),
            content_length=declared,
        )

    def test_a_video_declared_past_the_ceiling_is_refused_unread(self, instance, monkeypatch):
        # Held whole in memory between download and transcriber, so a long
        # video is turned away on what it declares, before a byte is read.
        monkeypatch.setattr(transcribe_mod, "POST_VIDEO_MAX_BYTES", self.CEILING)
        self.park_via_driver(instance)
        transport = FakeTransport({self.ENCLOSURE: self.large(734003200)})
        entry = entry_for(self.drain(instance, transport=transport), self.POST_URL)
        assert entry.status is Status.MANUAL
        assert entry.reason == (
            f"the video is 700MB, past the 5MB a download to transcribe may hold — {self.ROUTE}"
        )
        assert transport.calls == [("HEAD", self.ENCLOSURE)]
        assert audio_files(instance) == []

    def test_an_undeclared_video_stops_at_the_ceiling_as_it_is_read(self, instance, monkeypatch):
        monkeypatch.setattr(transcribe_mod, "POST_VIDEO_MAX_BYTES", self.CEILING)
        self.park_via_driver(instance)
        transport = FakeTransport({self.ENCLOSURE: self.large(None)})
        entry = entry_for(self.drain(instance, transport=transport), self.POST_URL)
        assert (entry.reason or "").startswith("the video is over 5MB, past the 5MB")
        assert transport.calls == [("HEAD", self.ENCLOSURE), ("GET", self.ENCLOSURE)]
        assert transport.limits == [None, self.CEILING]  # the read itself stopped there
        assert audio_files(instance) == []

    def test_a_size_only_the_get_declares_is_still_named(self, instance, monkeypatch):
        # A HEAD that fails, or answers what it will not stand behind, settles
        # nothing; the GET's own declaration names the size.
        monkeypatch.setattr(transcribe_mod, "POST_VIDEO_MAX_BYTES", self.CEILING)
        self.park_via_driver(instance)
        large = self.large(734003200)

        def transport(url, *, method="GET", limit=None):
            if method == "HEAD":
                raise OSError("connection reset")
            return FakeTransport({self.ENCLOSURE: large})(url, limit=limit)

        entry = entry_for(self.drain(instance, transport=transport), self.POST_URL)
        assert (entry.reason or "").startswith("the video is 700MB, past the 5MB")

    def test_a_head_that_is_refused_settles_nothing(self, instance, monkeypatch):
        monkeypatch.setattr(transcribe_mod, "POST_VIDEO_MAX_BYTES", self.CEILING)
        self.park_via_driver(instance)
        video = TestXDrain().video()

        def transport(url, *, method="GET", limit=None):
            if method == "HEAD":
                return dataclasses.replace(self.large(734003200), status=403)
            return FakeTransport({self.ENCLOSURE: video})(url, limit=limit)

        ctx = self.drain(instance, transport=transport)
        assert entry_for(ctx, self.POST_URL).status is Status.DONE

    def test_a_video_at_the_ceiling_is_heard(self, instance, monkeypatch):
        monkeypatch.setattr(transcribe_mod, "POST_VIDEO_MAX_BYTES", 64)
        self.park_via_driver(instance)
        exact = HttpResponse(
            status=200, content_type="video/mp4", body=b"\x00" * 64, content_length=64
        )
        ctx = self.drain(instance, transport=FakeTransport({self.ENCLOSURE: exact}))
        assert entry_for(ctx, self.POST_URL).status is Status.DONE

    def test_no_speech_parks_manual_saying_the_post_is_the_record(self, instance):
        self.park_via_driver(instance)
        silent = FakeTranscriber(
            raise_=ProviderInputError("whisper-local heard no speech in the audio")
        )
        entry = entry_for(self.drain(instance, transcriber=silent), self.POST_URL)
        assert entry.status is Status.MANUAL
        assert (entry.reason or "").startswith("whisper-local heard no speech in the audio")
        assert "the post is already stored" in (entry.reason or "")
        assert "mark done to keep it as the record" in (entry.reason or "")


class TestVoiceDetection:
    """A post's video is asked for speech before any transcriber hears it.

    Given silence, a transcriber invents speech: a silent screen recording
    came back as sentences nobody said. A clip the detector finds silent
    takes the path a provider's own no-speech finding takes, and costs no
    provider call.
    """

    X = TestXDrain()
    REEL = TestInstagramDrain()

    def test_a_silent_post_video_never_reaches_a_transcriber(self, instance):
        self.X.park_via_driver(instance)
        transcriber = FakeTranscriber("whisper-api", text="Invented words.")
        detector = FakeDetector(answer=False)
        ctx = self.X.drain(instance, transcriber=transcriber, hears=detector)
        entry = entry_for(ctx, self.X.POST_URL)
        assert transcriber.calls == []
        assert entry.status is Status.MANUAL
        assert entry.reason == (
            f"{run_mod.NO_SPEECH_DETECTED} — the post is already stored; mark done to keep it "
            "as the record, or rescue by hand"
        )
        # Asked about the very clip the transcriber would have heard, which
        # then leaves the cache: a retry would only hear the same silence.
        assert [clip.name for clip in detector.asked] == [f"{work_hash(self.X.POST_URL)}.mp4"]
        assert audio_files(instance) == []

    def test_a_post_video_with_no_audio_stream_is_heard_as_silent(self, instance, tmp_path):
        # The real detector on a muted clip: let through, whisper-api's
        # segmenter failed on it and parked the raw ffmpeg error.
        self.X.park_via_driver(instance)
        muted = video_only(tmp_path / "muted.mp4").read_bytes()
        transport = FakeTransport(
            {self.X.ENCLOSURE: HttpResponse(status=200, content_type="video/mp4", body=muted)}
        )
        transcriber = FakeTranscriber("whisper-api", text="Invented words.")
        ctx = self.X.drain(
            instance, transcriber=transcriber, transport=transport, hears=hears_speech
        )
        entry = entry_for(ctx, self.X.POST_URL)
        assert transcriber.calls == []
        assert entry.status is Status.MANUAL
        assert (entry.reason or "").startswith(f"{run_mod.NO_SPEECH_DETECTED} — the post")

    @pytest.mark.parametrize("answer", [True, None])
    def test_speech_or_no_answer_reaches_the_transcriber(self, instance, answer):
        self.X.park_via_driver(instance)
        transcriber = FakeTranscriber("whisper-api", text="Clip words.")
        ctx = self.X.drain(instance, transcriber=transcriber, hears=FakeDetector(answer=answer))
        assert entry_for(ctx, self.X.POST_URL).status is Status.DONE
        assert len(transcriber.calls) == 1

    def test_a_silent_reel_names_its_caption_as_the_record(self, instance):
        self.REEL.park_via_driver(instance)
        ctx = self.REEL.drain(instance, hears=FakeDetector(answer=False))
        entry = entry_for(ctx, self.REEL.POST_URL)
        assert entry.status is Status.MANUAL
        assert (entry.reason or "").startswith(f"{run_mod.NO_SPEECH_DETECTED} — the caption")

    def test_silent_clips_spend_no_transcription_slot(self, instance):
        # Nothing reached a provider, so a run capped at one hears both.
        write_item(instance, urls=[self.X.POST_URL, self.REEL.POST_URL])
        pages = FakeTransport(
            {
                **self.X.responses(),
                self.REEL.POST_URL: og_page(caption=self.REEL.CAPTION, code=REEL_CODE),
                **walk(REEL_CODE, "video/mp4"),
            }
        )
        drivers = [
            XDriver(transport=pages, pace=lambda _seconds: None),
            InstagramDriver(base_url=PROXY_BASE, transport=pages, pace=lambda _seconds: None),
        ]
        run_mod.run(make_ctx(instance, FakeDriver(), drivers=drivers, transport=pages))
        videos = FakeTransport(
            {self.X.ENCLOSURE: self.X.video(), self.REEL.ENCLOSURE: self.REEL.video()}
        )
        ctx = transcribe_ctx(instance, transport=videos, hears=FakeDetector(answer=False))
        run_mod.run_transcribe(ctx, limit=1)
        assert entry_for(ctx, self.X.POST_URL).status is Status.MANUAL
        assert entry_for(ctx, self.REEL.POST_URL).status is Status.MANUAL

    def test_long_form_audio_is_never_asked(self, instance):
        # Speech by nature, and hours long: decoding it all to ask would
        # cost more memory than a silent clip costs.
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        detector = FakeDetector(answer=False)
        ctx = transcribe_ctx(instance, hears=detector)
        run_mod.run_transcribe(ctx)
        assert entry_for(ctx, VIDEO_URL).status is Status.DONE
        assert detector.asked == []


class TestTranscriptLandsBesideTheVideo:
    """A transcript landing on a post leaves the video it heard where it stands.

    The state under test is a post landed before x video transcribed: the
    post done with its body, its video a done media child with a file in
    the item's directory, perhaps described. A rerun of the post, whoever
    seeded it, parks for the video and lands the transcript.
    """

    POST_URL = TestXDrain.POST_URL
    VIDEO = TestXDrain.ENCLOSURE
    PHOTO = "https://pbs.example.test/media/p800.jpg"

    def post_hash(self) -> str:
        return work_hash(self.POST_URL)

    def line(self, url: str, **fields) -> LedgerEntry:
        return LedgerEntry(
            hash=work_hash(url),
            url=url,
            item=ITEM,
            kind=Kind.X,
            engine="0.2.0",
            date=TODAY,
            **fields,
        )

    def landed_before_the_fix(self, instance, *, video_status: Status = Status.DONE) -> Path:
        """The post and its downloaded video (and a photo beside it), as pre-fix x left them."""
        write_item(instance, urls=[self.POST_URL], kinds=["x"])
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True)
        post_file = f"x-{self.post_hash()[:6]}.md"
        (item_dir / post_file).write_text(
            "---\nurl: https://x.com/i/status/800\nvia: fxtwitter\n---\n\n"
            "@ines — Sat Aug 22 14:40:00 +0000 2026\n\n(video post)\n",
            encoding="utf-8",
        )
        child = {"job": Job.MEDIA, "parent": self.post_hash(), "depth": 1, "via": None}
        video_path = f"enrichment/{ITEM}/media-0.mp4" if video_status is Status.DONE else None
        if video_path is not None:
            (item_dir / "media-0.mp4").write_bytes(b"VIDEO-BYTES")
        (item_dir / "media-1.jpg").write_bytes(b"PHOTO-BYTES")
        (item_dir / "media-1.md").write_text("Describes `media-1.jpg`\n\nA chart.\n")
        reason = None if video_status is Status.DONE else "media exceeds 10MB ceiling"
        lines = [
            self.line(self.POST_URL, status=Status.DONE, path=f"enrichment/{ITEM}/{post_file}"),
            self.line(self.VIDEO, status=video_status, path=video_path, reason=reason, **child),
            self.line(
                self.PHOTO, status=Status.DONE, path=f"enrichment/{ITEM}/media-1.jpg", **child
            ),
            self.line(self.POST_URL, status=Status.QUEUED, rerun=True),
        ]
        for entry in lines:
            ledger.append(instance.ledger_path, entry)
        return item_dir

    def rerun(
        self,
        instance,
        *,
        video: HttpResponse | None = None,
        transcriber=None,
        day: datetime.date = TODAY,
        hears=None,
    ) -> tuple[str, dict]:
        responses = {
            **TestXDrain().responses(),
            self.VIDEO: video if video is not None else TestXDrain().video(),
        }
        transport = FakeTransport(responses)
        if transcriber is None:
            transcriber = FakeTranscriber("whisper-local", text="Clip words.", model="medium")
        caps = Capabilities(transcribers=(transcriber,), extractors=())
        ctx = TestXDrain().ctx(
            instance,
            transport,
            capabilities=caps,
            provider_available=caps.available,
            today=lambda: day,
            now=lambda: NOW + (day - TODAY),
            hears_speech=hears if hears is not None else cannot_tell,
        )
        report = " ".join(run_mod.run(ctx).split())  # the surface wraps
        return report, ledger.load(instance.ledger_path)

    def test_the_video_and_its_description_stay_when_the_transcript_lands(self, instance):
        # A transcript cannot stand for a video: a silent screen recording
        # was heard as hallucinated text, and deleting the file with its
        # description threw away the only record of what it showed.
        item_dir = self.landed_before_the_fix(instance)
        (item_dir / "media-0.md").write_text("Describes `media-0.mp4`\n\nFrames of a talk.\n")
        _report, entries = self.rerun(instance)

        post = entries[self.post_hash()]
        assert post.status is Status.DONE
        assert "Clip words." in read_enrichment(instance.root / str(post.path))[1]
        video = entries[work_hash(self.VIDEO)]
        assert (video.status, video.path) == (Status.DONE, f"enrichment/{ITEM}/media-0.mp4")
        assert (item_dir / "media-0.mp4").read_bytes() == b"VIDEO-BYTES"
        assert "Frames of a talk." in (item_dir / "media-0.md").read_text()
        assert run_mod.items_owing_descriptions(instance) == []

    def test_an_undescribed_video_still_owes_its_description(self, instance):
        self.landed_before_the_fix(instance)
        _report, entries = self.rerun(instance)
        assert entries[work_hash(self.VIDEO)].status is Status.DONE
        assert run_mod.items_owing_descriptions(instance) == [
            {"item": ITEM, "binaries": 2, "described": 1}
        ]

    def test_a_video_skipped_over_the_ceiling_is_left_as_it_closed(self, instance):
        self.landed_before_the_fix(instance, video_status=Status.SKIPPED)
        _report, entries = self.rerun(instance)
        video = entries[work_hash(self.VIDEO)]
        assert video.reason == "media exceeds 10MB ceiling"  # no second line written

    def test_a_rerun_whose_video_is_gone_keeps_its_post_done(self, instance):
        # The rerun stored the post again before reaching for the video; a
        # fresh share of the same post would park manual instead.
        item_dir = self.landed_before_the_fix(instance)
        gone = HttpResponse(status=404, content_type="text/html", body=b"")
        report, entries = self.rerun(instance, video=gone)
        post = entries[self.post_hash()]
        assert post.status is Status.DONE
        assert post.path == f"enrichment/{ITEM}/x-{self.post_hash()[:6]}.md"
        fields, body = read_enrichment(instance.root / post.path)
        assert fields["enclosure"] == self.VIDEO
        assert body.startswith("@ines — ")
        assert "ended without a transcript (its video stopped serving (HTTP 404" in report
        assert "the post stays done as it was re-fetched" in report
        # Only the frontmatter moved (the pointer where the fetch stamp
        # stood): the body a digest is drawn from is the one it was.
        assert "rewritten" not in report
        # Nothing was transcribed, so the video it has is kept.
        assert entries[work_hash(self.VIDEO)].status is Status.DONE
        assert (item_dir / "media-0.mp4").exists()

    def test_a_rerun_that_changed_nothing_owes_no_writing_up(self, instance):
        # The second rerun re-fetches exactly the post the first one stored.
        self.landed_before_the_fix(instance)
        gone = HttpResponse(status=404, content_type="text/html", body=b"")
        self.rerun(instance, video=gone)
        post = ledger.load(instance.ledger_path)[self.post_hash()]
        ledger.append(
            instance.ledger_path, dataclasses.replace(post, status=Status.QUEUED, path=None)
        )
        report, entries = self.rerun(instance, video=gone)
        assert entries[self.post_hash()].status is Status.DONE
        assert "ended without a transcript" in report
        assert "rewritten" not in report
        assert "Needs writing up" not in report

    def test_a_rerun_kept_runs_after_its_park_owes_its_writing_up(self, instance):
        # The park is written in one run; its video blocks until the attempts
        # run out, runs later. Whether that park changed the post is no longer
        # known, and a needless re-digest costs less than a lost one.
        self.landed_before_the_fix(instance)
        page = html_response("<!DOCTYPE html>\n<html><body>Rate limited</body></html>")
        _report, entries = self.rerun(instance, video=page)
        blocked = entries[self.post_hash()]
        assert (blocked.status, blocked.attempts) == (Status.BLOCKED, 1)
        last = run_mod.MAX_BLOCKED_ATTEMPTS - 1
        ledger.append(instance.ledger_path, dataclasses.replace(blocked, attempts=last))
        report, entries = self.drain_waiting(instance, page, now=retry_clock(last))
        assert entries[self.post_hash()].status is Status.DONE
        assert (
            "ended without a transcript "
            f"(still blocked after {run_mod.MAX_BLOCKED_ATTEMPTS} attempts"
        ) in report
        assert "1 rewritten" in report

    def test_a_rerun_past_the_ceiling_keeps_its_post(self, instance, monkeypatch):
        monkeypatch.setattr(transcribe_mod, "POST_VIDEO_MAX_BYTES", 5 * 1024 * 1024)
        self.landed_before_the_fix(instance)
        large = HttpResponse(
            status=200, content_type="video/mp4", body=b"\x00" * 65, content_length=1024**3
        )
        report, entries = self.rerun(instance, video=large)
        assert entries[self.post_hash()].status is Status.DONE
        assert "ended without a transcript (the video is 1024MB, past the 5MB" in report
        assert "mark done" not in report  # the route belongs to a park, not a landing

    def test_a_rerun_whose_video_holds_no_speech_keeps_its_post_and_its_video(self, instance):
        # Silent and music-only clips are a large share of x video: the
        # downloaded file and its description are then the only record of it.
        item_dir = self.landed_before_the_fix(instance)
        (item_dir / "media-0.md").write_text("Describes `media-0.mp4`\n\nA looping chart.\n")
        silent = FakeTranscriber(
            raise_=ProviderInputError("whisper-local heard no speech in the audio")
        )
        report, entries = self.rerun(instance, transcriber=silent)
        post = entries[self.post_hash()]
        assert post.status is Status.DONE
        assert post.path == f"enrichment/{ITEM}/x-{self.post_hash()[:6]}.md"
        assert "ended without a transcript (whisper-local heard no speech in the audio)" in report
        assert "mark done" not in report  # the disposition belongs to a park, not a landing
        assert entries[work_hash(self.VIDEO)].status is Status.DONE
        assert (item_dir / "media-0.mp4").exists()
        assert (item_dir / "media-0.md").exists()
        # The job ended with the post kept; nothing retries it to want the audio.
        assert audio_files(instance) == []

    def test_a_rerun_whose_video_the_detector_finds_silent_keeps_its_post(self, instance):
        item_dir = self.landed_before_the_fix(instance)
        transcriber = FakeTranscriber("whisper-api", text="Invented words.")
        report, entries = self.rerun(
            instance, transcriber=transcriber, hears=FakeDetector(answer=False)
        )
        assert transcriber.calls == []
        assert entries[self.post_hash()].status is Status.DONE
        assert f"ended without a transcript ({run_mod.NO_SPEECH_DETECTED})" in report
        assert (item_dir / "media-0.mp4").exists()

    def test_a_changed_park_is_owed_by_every_item_sharing_the_post(self, instance):
        item_dir = self.landed_before_the_fix(instance)
        other = "2026-08-19-another-share-9f8e7d"
        write_item(instance, other, urls=[self.POST_URL], kinds=["x"])
        stored = item_dir / f"x-{self.post_hash()[:6]}.md"
        stored.write_text(
            stored.read_text(encoding="utf-8").replace("(video post)", "An older reading."),
            encoding="utf-8",
        )
        gone = HttpResponse(status=404, content_type="text/html", body=b"")
        report, _entries = self.rerun(instance, video=gone)
        assert f"**{ITEM}** ↳ 1 rewritten" in report
        assert f"**{other}** ↳ 1 rewritten" in report

    def test_a_park_that_changed_the_body_owes_its_writing_up(self, instance):
        item_dir = self.landed_before_the_fix(instance)
        stored = item_dir / f"x-{self.post_hash()[:6]}.md"
        stored.write_text(
            stored.read_text(encoding="utf-8").replace("(video post)", "An older reading."),
            encoding="utf-8",
        )
        gone = HttpResponse(status=404, content_type="text/html", body=b"")
        report, entries = self.rerun(instance, video=gone)
        assert entries[self.post_hash()].status is Status.DONE
        assert "1 rewritten" in report

    @pytest.mark.parametrize(("stored", "listed"), [("(video post)", False), ("An older.", True)])
    def test_a_kept_post_is_newer_than_its_digest_only_when_its_body_moved(
        self, instance, stored, listed
    ):
        item_dir = self.landed_before_the_fix(instance)
        post = item_dir / f"x-{self.post_hash()[:6]}.md"
        post.write_text(
            post.read_text(encoding="utf-8").replace("(video post)", stored), encoding="utf-8"
        )
        digest_item(make_ctx(instance, FakeDriver()))
        gone = HttpResponse(status=404, content_type="text/html", body=b"")
        report, entries = self.rerun(instance, video=gone, day=LATER)
        assert "the post stays done as it was re-fetched" in report
        assert entries[self.post_hash()].date == (LATER if listed else TODAY)
        assert run_mod.digest_orphans(instance) == ([ITEM] if listed else [])

    def test_whitespace_around_the_body_is_no_change(self, instance):
        # A post's text can end in a newline; the file stores its body trimmed.
        item_dir = self.landed_before_the_fix(instance)
        stored = item_dir / f"x-{self.post_hash()[:6]}.md"
        stored.write_text(
            stored.read_text(encoding="utf-8").replace("(video post)", "Watch this."),
            encoding="utf-8",
        )
        payload = json.loads(fixture_text("fxtwitter", "video-800.json"))
        payload["tweet"]["text"] = "Watch this.\n"
        gone = HttpResponse(status=404, content_type="text/html", body=b"")
        transport = FakeTransport(
            {"https://api.fxtwitter.com/status/800": json_response(payload), self.VIDEO: gone}
        )
        caps = Capabilities(transcribers=(FakeTranscriber(),), extractors=())
        ctx = TestXDrain().ctx(
            instance, transport, capabilities=caps, provider_available=caps.available
        )
        report = " ".join(run_mod.run(ctx).split())
        assert "ended without a transcript" in report
        assert "rewritten" not in report

    def test_a_hand_named_landing_leaves_when_the_post_is_kept(self, instance):
        # Every route that lands a unit's output drops its earlier view; a
        # keep lands the re-fetched post, so the item lists one view of it.
        item_dir = self.landed_before_the_fix(instance)
        engine_named = item_dir / f"x-{self.post_hash()[:6]}.md"
        healed = item_dir / "healed-by-hand.md"
        engine_named.rename(healed)
        post = ledger.load(instance.ledger_path)[self.post_hash()]
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(
                post, status=Status.DONE, rerun=False, path=f"enrichment/{ITEM}/healed-by-hand.md"
            ),
        )
        ledger.append(instance.ledger_path, dataclasses.replace(post, rerun=True))
        gone = HttpResponse(status=404, content_type="text/html", body=b"")
        report, entries = self.rerun(instance, video=gone)
        kept = entries[self.post_hash()]
        assert (kept.status, kept.path) == (Status.DONE, f"enrichment/{ITEM}/{engine_named.name}")
        assert engine_named.exists()
        assert not healed.exists()
        # The hand-named file held another body, so the item owes its writing up.
        assert "1 rewritten" in report

    def waiting_rerun(self, instance, *, park: str | None, status=Status.WAITING, attempts=None):
        """The rerun parked for its video, as the re-fetch left it, with ``park`` on disk."""
        item_dir = self.landed_before_the_fix(instance)
        if park is None:
            (item_dir / f"x-{self.post_hash()[:6]}.md").unlink()
        else:
            (item_dir / f"x-{self.post_hash()[:6]}.md").write_text(park, encoding="utf-8")
        line = self.line(
            self.POST_URL,
            status=status,
            needs=Need.TRANSCRIBE,
            attempts=attempts,
            reason="post fetched — its video awaits transcription",
            rerun=True,
        )
        ledger.append(instance.ledger_path, line)
        return item_dir

    def drain_waiting(self, instance, video: HttpResponse, *, now=None) -> tuple[str, dict]:
        transcriber = FakeTranscriber("whisper-local", text="Clip words.", model="medium")
        ctx = transcribe_ctx(
            instance, transcriber=transcriber, transport=FakeTransport({self.VIDEO: video}), now=now
        )
        report = " ".join(run_mod.run_transcribe(ctx).split())
        return report, ledger.load(instance.ledger_path)

    PARK = (
        "---\nurl: https://x.com/i/status/800\nauthor: Ines Duarte (@ines)\n"
        "enclosure: https://video.example.test/ext_tw_video/800/vid/1280x720/v800.mp4\n---\n\n"
        "@ines — Sat Aug 22 14:40:00 +0000 2026\n\n(video post)\n"
    )

    def test_a_rerun_whose_park_names_no_video_keeps_its_post(self, instance):
        park = self.PARK.replace(f"enclosure: {self.VIDEO}\n", "")
        self.waiting_rerun(instance, park=park)
        report, entries = self.drain_waiting(instance, TestXDrain().video())
        post = entries[self.post_hash()]
        assert post.status is Status.DONE
        assert "ended without a transcript (enrichment record carries no enclosure URL" in report

    def test_a_rerun_with_no_post_on_disk_parks_as_before(self, instance):
        # Nothing stored to keep: the park is the honest end.
        self.waiting_rerun(instance, park=None)
        _report, entries = self.drain_waiting(instance, TestXDrain().video())
        post = entries[self.post_hash()]
        assert post.status is Status.MANUAL
        assert "no enrichment record" in (post.reason or "")


class TestBlockedEscalation:
    """The last blocked attempt: a page keeps its landing, an x transcribe rerun its post.

    Anything else escalates to manual.
    """

    PAGE = html_response("<!DOCTYPE html>\n<html><body>Rate limited</body></html>")

    LAST = run_mod.MAX_BLOCKED_ATTEMPTS - 1
    GAVE_UP = f"still blocked after {run_mod.MAX_BLOCKED_ATTEMPTS} attempts"

    def test_a_page_fetch_rerun_keeps_its_landing(self, instance):
        # Blocked to the last attempt on the post itself: a page outcome,
        # kept as a page's landing is, and never reported as a transcript's end.
        rerun = TestTranscriptLandsBesideTheVideo()
        rerun.landed_before_the_fix(instance)
        landed = f"enrichment/{ITEM}/x-{rerun.post_hash()[:6]}.md"
        post = ledger.load(instance.ledger_path)[rerun.post_hash()]
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(
                post, status=Status.BLOCKED, attempts=self.LAST, reason="rate limited"
            ),
        )
        refused = HttpResponse(status=429, content_type="text/html", body=b"")
        transport = FakeTransport({"https://api.fxtwitter.com/status/800": refused})
        report = " ".join(run_mod.run(TestXDrain().ctx(instance, transport)).split())
        entry = ledger.load(instance.ledger_path)[rerun.post_hash()]
        assert (entry.status, entry.path) == (Status.DONE, landed)
        assert f"kept the stored copy of {rerun.POST_URL}" in report
        assert "ended without a transcript" not in report

    def test_an_x_transcribe_rerun_keeps_its_post(self, instance):
        rerun = TestTranscriptLandsBesideTheVideo()
        rerun.waiting_rerun(instance, park=rerun.PARK, status=Status.BLOCKED, attempts=self.LAST)
        report, entries = rerun.drain_waiting(instance, self.PAGE)
        assert entries[rerun.post_hash()].status is Status.DONE
        assert f"ended without a transcript ({self.GAVE_UP}" in report

    def test_a_fresh_x_transcribe_escalates_to_manual(self, instance):
        rerun = TestTranscriptLandsBesideTheVideo()
        rerun.waiting_rerun(instance, park=rerun.PARK, status=Status.BLOCKED, attempts=self.LAST)
        fresh = ledger.load(instance.ledger_path)[rerun.post_hash()]
        ledger.append(instance.ledger_path, dataclasses.replace(fresh, rerun=False))
        _report, entries = rerun.drain_waiting(instance, self.PAGE)
        post = entries[rerun.post_hash()]
        assert post.status is Status.MANUAL
        assert (post.reason or "").startswith(self.GAVE_UP)

    def test_a_reel_transcribe_rerun_escalates_to_manual(self, instance):
        drain = TestInstagramDrain()
        ctx = drain.park_via_driver(instance)
        parked = entry_for(ctx, drain.POST_URL)
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(parked, status=Status.BLOCKED, attempts=self.LAST, rerun=True),
        )
        refused = FakeTransport({drain.ENCLOSURE: self.PAGE})
        entry = entry_for(
            drain.drain(instance, transport=refused, now=retry_clock(self.LAST)), drain.POST_URL
        )
        assert entry.status is Status.MANUAL
        assert (entry.reason or "").startswith(self.GAVE_UP)

    def test_an_x_media_rerun_escalates_to_manual(self, instance):
        # A post's own media download: no transcript's end, and no landing
        # the fetch path would keep — even with a file standing at the name
        # a unit of its kind would land under.
        rerun = TestTranscriptLandsBesideTheVideo()
        item_dir = rerun.landed_before_the_fix(instance)
        (item_dir / f"x-{work_hash(rerun.PHOTO)[:6]}.md").write_text("stray\n")
        photo = ledger.load(instance.ledger_path)[work_hash(rerun.PHOTO)]
        ledger.append(
            instance.ledger_path,
            dataclasses.replace(
                photo,
                status=Status.BLOCKED,
                attempts=self.LAST,
                reason="HTTP 503",
                path=None,
                rerun=True,
            ),
        )
        unavailable = HttpResponse(status=503, content_type="text/html", body=b"")
        transport = FakeTransport(
            {
                "https://api.fxtwitter.com/status/800": json_response({}, status=404),
                rerun.PHOTO: unavailable,
            }
        )
        report = " ".join(run_mod.run(TestXDrain().ctx(instance, transport)).split())
        entry = ledger.load(instance.ledger_path)[work_hash(rerun.PHOTO)]
        assert entry.status is Status.MANUAL
        assert (entry.reason or "").startswith(self.GAVE_UP)
        assert "ended without a transcript" not in report


class TestCorrectedUnitLandsItsTranscript:
    """A web → podcast correction whose transcript lands drops the web view."""

    EPISODE_URL = "https://engineering-distilled.test/episodes/ledgers-as-work-queues"
    FEED_URL = "https://feeds.pods.test/engineering-distilled.rss"
    ENCLOSURE = "https://cdn.pods.test/ed/ep42.mp3?sig=abc123"

    def _requeue(self, ctx, url):
        entry = entry_for(ctx, url)
        ledger.append(
            ctx.instance.ledger_path,
            dataclasses.replace(
                entry, status=Status.QUEUED, path=None, title=None, via="migration-2", rerun=True
            ),
        )

    def test_three_runs_leave_one_enrichment_file(self, instance):
        # Run 1 extracts the episode page as an ordinary article; the world
        # then serves the page's audio and a rerun corrects the kind, which
        # parks waiting (the web output rightly stands through a park). The
        # transcript lands through run_transcribe — the OTHER landing site —
        # and the stale web view of the same unit must leave with it, or the
        # item lists two files for one work unit forever.
        responses = {
            self.EPISODE_URL: html_response(fixture_text("web", "article.html")),
            self.FEED_URL: html_response(fixture_text("podcast", "feed.xml")),
        }
        transport = FakeTransport(responses)
        item_path = write_item(instance, urls=[self.EPISODE_URL])
        quiet = Config(media_fetch=MediaFetch.NONE)  # the article's og:image is not under test

        def fetch_ctx():
            return make_ctx(
                instance,
                FakeDriver(),
                drivers=[PodcastDriver(transport=transport), WebDriver(transport=transport)],
                transport=transport,
                config=quiet,
            )

        ctx = fetch_ctx()
        run_mod.run(ctx)
        first = entry_for(ctx, self.EPISODE_URL)
        assert first.kind is Kind.WEB
        assert first.status is Status.DONE
        web_out = instance.enrichment_dir / ITEM / f"web-{first.hash[:6]}.md"
        assert corpus.read_item(item_path).enrichment == [web_out.name]

        responses[self.EPISODE_URL] = html_response(
            fixture_text("podcast", "indie-episode-page.html")
        )
        self._requeue(ctx, self.EPISODE_URL)
        run_mod.run(fetch_ctx())
        parked = entry_for(ctx, self.EPISODE_URL)
        assert parked.kind is Kind.PODCAST
        assert parked.status is Status.WAITING
        podcast_out = instance.enrichment_dir / ITEM / f"podcast-{parked.hash[:6]}.md"
        assert web_out.exists()  # the park leaves the item as enriched as it found it
        assert corpus.read_item(item_path).enrichment == [podcast_out.name, web_out.name]

        transcriber = FakeTranscriber("whisper-local", text="Episode words.", model="medium")
        drained_ctx = transcribe_ctx(
            instance,
            transcriber=transcriber,
            transport=FakeTransport({self.ENCLOSURE: html_response("AUDIO-BYTES")}),
        )
        run_mod.run_transcribe(drained_ctx)
        done = entry_for(ctx, self.EPISODE_URL)
        assert done.status is Status.DONE
        assert done.path == f"enrichment/{ITEM}/{podcast_out.name}"
        assert "Episode words." in podcast_out.read_text()
        assert not web_out.exists()  # the transcript superseded the pre-correction view
        assert corpus.read_item(item_path).enrichment == [podcast_out.name]


class TestMalformedModelName:
    """A model name HuggingFace rejects must cost one provider, not the verb."""

    MODEL = "Systran/faster-whisper/large-v3"  # the real repo id has no third slash

    @pytest.fixture(autouse=True)
    def _no_api_key(self, monkeypatch):
        # Both transcribers must be unavailable for the drain to park —
        # a developer's exported key would otherwise reach a real endpoint.
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    def ctx(self, instance, *, from_config: bool):
        # The config shape and the `--model` shape reach the same provider.
        caps = (
            Capabilities.build(Config(transcribe_model=self.MODEL))
            if from_config
            else Capabilities.build(Config(), model=self.MODEL)
        )
        return make_ctx(
            instance, FakeDriver(), capabilities=caps, provider_available=caps.available
        )

    @pytest.mark.parametrize("from_config", [True, False])
    def test_status_reports_the_provider_unavailable(self, instance, from_config):
        ctx = self.ctx(instance, from_config=from_config)
        report = " ".join(run_mod.status_report(ctx).split())  # the surface wraps
        assert "unknown whisper model" in report

    @pytest.mark.parametrize("from_config", [True, False])
    def test_run_and_transcribe_park_the_job_instead_of_crashing(self, instance, from_config):
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        ctx = self.ctx(instance, from_config=from_config)
        run_mod.run(ctx)
        assert entry_for(ctx, VIDEO_URL).status is Status.WAITING
        report = " ".join(run_mod.run_transcribe(ctx).split())  # the surface wraps
        assert "no transcription provider available" in report
        assert "unknown whisper model" in report
        entry = entry_for(ctx, VIDEO_URL)
        assert entry.status is Status.WAITING  # no clock — it waits for a provider
        assert entry.needs is Need.TRANSCRIBE


class TestRunAutoDrain:
    def test_enrich_run_drains_waiting_transcribe_mechanically(self, instance):
        # Waiting means no mechanical provider — the moment one exists,
        # the ordinary run drains the cohort through the capability.
        write_item(instance, urls=[VIDEO_URL])
        seed_waiting(instance)
        ctx = transcribe_ctx(instance)
        run_mod.run(ctx)
        assert entry_for(ctx, VIDEO_URL).status is Status.DONE

    def test_full_run_caps_transcription_and_notes_the_deferral(self, instance):
        urls = [f"https://youtube.com/watch?v=v{n:02d}" for n in range(TRANSCRIBE_RUN_CAP + 2)]
        write_item(instance, urls=urls)
        for url in urls:
            seed_waiting(instance, url)
        ctx = transcribe_ctx(instance)
        report = run_mod.run(ctx)
        entries = ledger.load(instance.ledger_path)
        done = [e for e in entries.values() if e.status is Status.DONE]
        assert len(done) == TRANSCRIBE_RUN_CAP  # never monopolize a machine
        assert f"transcription capped at {TRANSCRIBE_RUN_CAP}" in report

    def test_cap_deferrals_do_not_burn_the_run_limit(self, instance):
        # A waiting-transcribe backlog ahead of fresh captures: units the
        # cap defers are no-ops and must not spend `--limit`, or the fresh
        # work behind them never gets fetched.
        waiting = [f"https://youtube.com/watch?v=v{n:02d}" for n in range(TRANSCRIBE_RUN_CAP + 4)]
        fresh = [f"https://example.test/post-{n}" for n in range(3)]
        write_item(instance, urls=waiting)
        write_item(instance, "2026-08-19-fresh-99aa00", urls=fresh)
        for url in waiting:
            seed_waiting(instance, url)
        ctx = transcribe_ctx(instance)
        run_mod.run(ctx, limit=TRANSCRIBE_RUN_CAP + 5)
        entries = ledger.load(instance.ledger_path)
        transcribed = [
            e for e in entries.values() if e.kind is Kind.YOUTUBE and e.status is Status.DONE
        ]
        assert len(transcribed) == TRANSCRIBE_RUN_CAP
        fetched = [e for e in entries.values() if e.kind is Kind.WEB and e.status is Status.DONE]
        assert len(fetched) == len(fresh)  # deferrals spent none of the limit

    def test_unknown_kind_body_dispatch_is_loud_never_the_podcast_body(self, instance, monkeypatch):
        # The body pick must be total over the same kinds _acquire_audio
        # admits — a kind added to acquisition alone fails loudly instead of
        # silently taking the podcast body.
        url = "https://example.test/audio-page"
        write_item(instance, urls=[url])
        seed_waiting(instance, url, kind=Kind.WEB)
        audio = instance.cache_dir / "audio" / "a.mp3"
        audio.parent.mkdir(parents=True)
        audio.write_bytes(b"fake-audio")
        monkeypatch.setattr(
            _Drain,
            "_acquire_audio",
            lambda _self, _entry: Acquired(audio=audio, meta={}, prompt="", prefix=""),
        )
        ctx = transcribe_ctx(instance)
        run_mod.run_transcribe(ctx)
        entry = ledger.load(instance.ledger_path)[work_hash(url)]
        assert entry.status is Status.ERROR
        assert "no transcript body for kind" in (entry.error or "")

    def test_cognitive_jobs_surface_on_the_report_never_drain(self, instance):
        # Jobs resolving to the cognitive floor are listed for the
        # session; the run never drains them. Transcribe waits silently —
        # it has no floor.
        write_item(instance)
        ocr_url = "https://example.test/scan.pdf"
        ocr_entry = LedgerEntry(
            hash=work_hash(ocr_url),
            url=ocr_url,
            item=ITEM,
            kind=Kind.FILE,
            format=Format.PDF,
            status=Status.WAITING,
            needs=Need.OCR,
            reason="scanned document",
            engine="0.2.0",
            date=TODAY,
        )
        ledger.append(instance.ledger_path, ocr_entry)
        seed_waiting(instance, VIDEO_URL)
        caps = Capabilities(
            transcribers=(FakeTranscriber(ok=False, reason="no key"),), extractors=()
        )
        ctx = make_ctx(instance, FakeDriver(), capabilities=caps, provider_available=caps.available)
        report = run_mod.run(ctx)
        assert "### Read these yourself — 1 job the engine cannot do" in report
        assert ocr_url in report
        assert ledger.load(instance.ledger_path)[work_hash(ocr_url)].status is Status.WAITING
        # The transcribe job is parked, not listed as cognitive:
        lines = report.split("Read these yourself")[1]
        assert VIDEO_URL not in lines


class TestMediaFileSeeding:
    def test_materialized_document_seeds_and_extracts(self, instance):
        # Materialized files feed the pipeline — format detect →
        # extract queue → real anydoc extraction, end to end.
        media_dir = instance.root / "media" / "abc123"
        media_dir.mkdir(parents=True)
        (media_dir / "report.docx").write_bytes(fixture_bytes("report.docx"))
        write_item(instance, urls=[], media=["media/abc123/report.docx"])
        caps = Capabilities.build(Config())
        ctx = make_ctx(
            instance,
            FakeDriver(),
            drivers=build_drivers(capabilities=caps, root=instance.root),
            capabilities=caps,
            provider_available=caps.available,
        )
        run_mod.run(ctx)
        entry = ledger.load(instance.ledger_path)[work_hash("file:media/abc123/report.docx")]
        assert entry.kind is Kind.FILE
        assert str(entry.format) == "docx"
        assert entry.status is Status.DONE
        content = (instance.root / str(entry.path)).read_text()
        assert "Intro text before the figure." in content
        # The embedded image landed as an extract-asset under the media caps.
        assets = [e for e in ledger.load(instance.ledger_path).values() if e.job is Job.ASSET]
        assert len(assets) == 1
        assert assets[0].status is Status.DONE
        assert (instance.root / str(assets[0].path)).read_bytes().startswith(b"\x89PNG")

    def test_images_never_become_file_work(self, instance):
        media_dir = instance.root / "media" / "def456"
        media_dir.mkdir(parents=True)
        (media_dir / "photo.jpg").write_bytes(b"\xff\xd8\xff\xe0 jpeg")
        write_item(instance, urls=[], media=["media/def456/photo.jpg"])
        ctx = make_ctx(instance, FakeDriver())
        run_mod.run(ctx)
        assert work_hash("file:media/def456/photo.jpg") not in ledger.load(instance.ledger_path)


class TestStatusIncludesCapabilities:
    def test_status_report_appends_the_capability_report(self, instance):
        caps = Capabilities(
            transcribers=(FakeTranscriber("whisper-local"),),
            extractors=(),
        )
        ctx = make_ctx(instance, FakeDriver(), capabilities=caps)
        report = run_mod.status_report(ctx)
        assert "## Ledger — 0 entries" in report
        assert "## Capabilities" in report
        assert "- **whisper-local** · `active`" in report

    def test_without_a_registry_the_status_stands_alone(self, instance):
        ctx = make_ctx(instance, FakeDriver())
        report = run_mod.status_report(ctx)
        assert "capabilities" not in report


class TestEnclosureDownloadAtomicity:
    ENCLOSURE = "https://cdn.pods.test/ed/ep42.mp3?sig=abc123"

    def test_crashed_download_leaves_nothing_under_the_final_name(self, tmp_path, monkeypatch):
        # A truncated <hash>.mp3 has no `.part` marker — the next run would
        # transcribe truncated audio and ledger it done. The write must be
        # atomic: temp in the cache dir, replace only when complete.
        real = os.fdopen

        def failing(fd, *args, **kwargs):
            real(fd, *args, **kwargs).close()
            raise OSError(28, "No space left on device")

        monkeypatch.setattr("dex_engine.atomic.os.fdopen", failing)
        transport = FakeTransport({self.ENCLOSURE: html_response("AUDIO-BYTES")})
        with pytest.raises(OSError, match="No space left"):
            _download_enclosure(self.ENCLOSURE, tmp_path, "abc", transport, default_ext="mp3")
        assert cached_audio(tmp_path, "abc") is None
        assert list(tmp_path.iterdir()) == []

    def test_completed_download_lands_under_the_final_name(self, tmp_path):
        transport = FakeTransport({self.ENCLOSURE: html_response("AUDIO-BYTES")})
        path = _download_enclosure(self.ENCLOSURE, tmp_path, "abc", transport, default_ext="mp3")
        assert isinstance(path, Path)
        assert path == tmp_path / "abc.mp3"
        assert b"AUDIO-BYTES" in path.read_bytes()
        assert [p.name for p in tmp_path.iterdir()] == ["abc.mp3"]


class TestEnclosureBodyGuards:
    """A 200 that isn't audio is the CDN's failure, not the episode's."""

    ENCLOSURE = "https://cdn.pods.test/ed/ep42.mp3?sig=abc123"

    def download(self, tmp_path, response) -> object:
        transport = FakeTransport({self.ENCLOSURE: response})
        return _download_enclosure(self.ENCLOSURE, tmp_path, "abc", transport, default_ext="mp3")

    def audio(self, body: bytes, **kwargs) -> HttpResponse:
        return HttpResponse(status=200, content_type="audio/mpeg", body=body, **kwargs)

    def test_an_empty_body_is_blocked(self, tmp_path):
        outcome = self.download(tmp_path, self.audio(b""))
        assert isinstance(outcome, Classification)
        assert outcome.status is Status.BLOCKED
        assert "empty response body" in outcome.reason
        assert list(tmp_path.iterdir()) == []  # nothing cached to poison the retry

    def test_a_body_short_of_its_declared_length_is_blocked(self, tmp_path):
        outcome = self.download(tmp_path, self.audio(b"ID3" + b"x" * 17, content_length=5_000_000))
        assert isinstance(outcome, Classification)
        assert outcome.status is Status.BLOCKED
        assert "truncated" in outcome.reason
        assert list(tmp_path.iterdir()) == []

    def test_an_html_error_page_is_blocked_not_manual(self, tmp_path):
        # Cached as <hash>.mp3 this decodes as garbage and parks the
        # episode manual forever; blocked is the honest reading.
        page = HttpResponse(
            status=200,
            content_type="text/html",
            body=b"<!DOCTYPE html>\n<html><body>Access denied</body></html>",
        )
        outcome = self.download(tmp_path, page)
        assert isinstance(outcome, Classification)
        assert outcome.status is Status.BLOCKED
        assert "HTML page" in outcome.reason
        assert list(tmp_path.iterdir()) == []

    def test_a_complete_body_still_downloads(self, tmp_path):
        body = b"ID3\x04\x00\x00audio bytes"
        outcome = self.download(tmp_path, self.audio(body, content_length=len(body)))
        assert isinstance(outcome, Path)
        assert outcome.read_bytes() == body


class TestCachedAudio:
    def test_hard_crash_atomic_temp_is_a_partial_never_audio(self, tmp_path):
        # A kill mid-atomic-write can orphan the temp file itself; it must
        # be cleared like any partial, never picked up as completed audio.
        (tmp_path / "abc.mp3.k3j2f9.tmp").write_bytes(b"TRUNCATED")
        assert cached_audio(tmp_path, "abc") is None
        assert list(tmp_path.iterdir()) == []

    def test_partials_are_deleted_and_never_reused(self, tmp_path):
        (tmp_path / "abc.m4a.part").write_bytes(b"half")
        (tmp_path / "abc.ytdl").write_bytes(b"state")
        assert cached_audio(tmp_path, "abc") is None
        assert list(tmp_path.iterdir()) == []  # crash leftovers cleared for the re-download

    def test_complete_file_wins_and_partial_leftovers_are_cleared(self, tmp_path):
        (tmp_path / "abc.m4a").write_bytes(b"full")
        (tmp_path / "abc.m4a.part").write_bytes(b"half")
        path = cached_audio(tmp_path, "abc")
        assert path is not None
        assert path.name == "abc.m4a"
        assert [p.name for p in tmp_path.iterdir()] == ["abc.m4a"]

    def test_fragment_partials_count_as_partials(self, tmp_path):
        (tmp_path / "abc.mp4.part-Frag001").write_bytes(b"frag")
        assert cached_audio(tmp_path, "abc") is None

    def test_missing_cache_dir_is_simply_empty(self, tmp_path):
        assert cached_audio(tmp_path / "audio", "abc") is None


# Whisper's real prompt window: `previous_tokens[-(448 // 2 - 1):]` in
# faster_whisper/transcribe.py, and the same model server-side. A literal,
# deliberately — the budget is only honest if it is checked against the
# window rather than against itself.
WHISPER_WINDOW_TOKENS = 223

# Enough of each script to blow any budget, so the trim is always exercised.
CJK_NOTES = "这是一个关于软件工程的播客节目，今天我们讨论账本与工作队列的设计。" * 40
CYRILLIC_NOTES = "Это подкаст о разработке программного обеспечения и практиках. " * 40


class TestPromptBudget:
    """Whisper reads a prompt from its END, and counts the window in TOKENS."""

    TITLE = "Ledgers as Work Queues"
    SHOW = "Engineering Distilled"
    HEAD = f"{TITLE} — {SHOW}"

    def test_the_names_are_the_last_thing_in_the_prompt(self):
        # Not merely present: LAST. Whatever whisper drops for being over
        # the window, it drops from the front, so the front is where the
        # expendable vocabulary belongs.
        prompt = _prompt(self.TITLE, self.SHOW, "jargon " * 400)
        assert prompt.endswith(self.HEAD)
        assert prompt.startswith("jargon")

    def test_the_vocabulary_is_trimmed_from_its_tail(self):
        prompt = _prompt(self.TITLE, self.SHOW, "anydoc CTranslate2 " + "x" * 2000)
        assert prompt.startswith("anydoc CTranslate2 ")
        assert prompt.endswith(self.HEAD)
        assert "x" * 2000 not in prompt

    def test_a_short_prompt_is_untouched(self):
        assert _prompt(self.TITLE, self.SHOW, "notes") == f"notes — {self.HEAD}"
        assert _prompt(self.TITLE, None, "") == self.TITLE

    def test_a_latin_prompt_fits_whispers_window(self):
        prompt = _prompt(self.TITLE, self.SHOW, "jargon " * 400)
        assert estimated_tokens(prompt) <= WHISPER_WINDOW_TOKENS
        # And uses most of it: a budget that fits by being tiny is no budget.
        assert estimated_tokens(prompt) > WHISPER_WINDOW_TOKENS * 0.7

    def test_a_non_latin_prompt_fits_whispers_window_too(self):
        # The character cap this replaced was ~180 tokens of Cyrillic but
        # ~690 of Chinese — three windows' worth, and whisper takes the
        # overflow off the FRONT, where the title used to sit.
        for notes in (CJK_NOTES, CYRILLIC_NOTES):
            prompt = _prompt(self.TITLE, self.SHOW, notes)
            assert estimated_tokens(prompt) <= WHISPER_WINDOW_TOKENS
            assert prompt.endswith(self.HEAD)

    def test_the_budget_is_tokens_not_characters(self):
        latin = _prompt(self.TITLE, self.SHOW, "jargon " * 400).removesuffix(self.HEAD)
        cjk = _prompt(self.TITLE, self.SHOW, CJK_NOTES).removesuffix(self.HEAD)
        # Same token allowance spends very different numbers of characters —
        # a character cap would make these two lengths equal.
        assert len(latin) > 3 * len(cjk)
        assert abs(estimated_tokens(latin) - estimated_tokens(cjk)) < 5

    def test_emoji_dense_notes_are_charged_for_what_they_cost(self):
        # A show-notes header of emoji tokenizes at ~2 tokens per character.
        prompt = _prompt(self.TITLE, self.SHOW, "🚀🎧📚✨🔥" * 200)
        assert estimated_tokens(prompt) <= WHISPER_WINDOW_TOKENS
        assert prompt.endswith(self.HEAD)

    def test_vocabulary_alone_is_still_bounded(self):
        assert estimated_tokens(_prompt(None, None, "y " * 1000)) <= WHISPER_WINDOW_TOKENS
        assert estimated_tokens(_prompt(None, None, CJK_NOTES)) <= WHISPER_WINDOW_TOKENS

    def test_an_overlong_head_is_capped_rather_than_eating_the_prompt(self):
        prompt = _prompt("T" * 900, self.SHOW, "notes")
        assert estimated_tokens(prompt) <= WHISPER_WINDOW_TOKENS
        assert prompt.startswith("notes — ")
        assert estimated_tokens(prompt.removeprefix("notes — ")) <= HEAD_MAX_TOKENS

    def test_the_acquisition_path_composes_within_the_budget(self, instance, tmp_path):
        # The real composition site, not just the helper: a talkative
        # video description must not cost the title and channel.
        entry = seed_waiting(instance)

        def download(_url, cache_dir, stem) -> YoutubeAudio:
            cache_dir.mkdir(parents=True, exist_ok=True)
            path = cache_dir / f"{stem}.m4a"
            path.write_bytes(b"fake-audio")
            return YoutubeAudio(
                path=path,
                title="Ledgers at Scale",
                channel="Engineering Distilled",
                description="sponsors and links " * 200,
            )

        acquired = acquire_youtube_audio(entry, tmp_path / "park.md", tmp_path, download)
        assert isinstance(acquired, Acquired)
        assert acquired.prompt.endswith("Ledgers at Scale — Engineering Distilled")
        assert estimated_tokens(acquired.prompt) <= WHISPER_WINDOW_TOKENS


class TestTokenEstimate:
    def test_keeping_the_tail_keeps_the_end(self):
        assert keep_last_tokens("abcdefghij", 1) == "ij"
        assert keep_last_tokens("abc", 100) == "abc"
        assert keep_last_tokens("", 10) == ""

    def test_non_latin_characters_cost_more_than_ascii(self):
        assert estimated_tokens("这是一个") > estimated_tokens("abcd")
        assert estimated_tokens("абвг") > estimated_tokens("abcd")

    @pytest.mark.live
    @pytest.mark.ci_hostile  # a cold runner pulls whisper-tiny's ~2.4MB
    # tokenizer.json from HuggingFace, which throttles anonymous datacenter
    # traffic; a red morning reports HF's mood, not a drifted cost table.
    def test_the_estimate_covers_what_whispers_tokenizer_actually_does(self):
        # Opt-in: needs openai/whisper-tiny's tokenizer.json from HuggingFace.
        # Drift check on the cost table — a prompt this estimator passes must
        # really fit whisper's window, in every script, or the head it puts
        # last is the only thing that survives the overflow.
        from huggingface_hub import hf_hub_download  # noqa: PLC0415 — live-only dep
        from tokenizers import Tokenizer  # noqa: PLC0415 — live-only dep

        tokenizer = Tokenizer.from_file(hf_hub_download("openai/whisper-tiny", "tokenizer.json"))
        samples = {
            "english": "anydoc CTranslate2 ledger idempotent frontmatter yt-dlp " * 40,
            "chinese": CJK_NOTES,
            "cyrillic": CYRILLIC_NOTES,
            "japanese": "これはソフトウェアエンジニアリングに関するポッドキャストです。" * 40,
            "korean": "이것은 소프트웨어 엔지니어링에 관한 팟캐스트입니다 그리고 " * 40,
            "hindi": "यह सॉफ्टवेयर इंजीनियरिंग के बारे में एक पॉडकास्ट है। " * 40,
            "thai": "นี่คือพอดแคสต์เกี่ยวกับวิศวกรรมซอฟต์แวร์และแนวปฏิบัติ " * 40,
            "arabic": "هذه حلقة بودكاست عن هندسة البرمجيات وممارسات الهندسة اليومية. " * 40,
            "emoji": "🚀🎧📚✨🔥" * 200,
        }
        for script, notes in samples.items():
            prompt = _prompt("Ledgers as Work Queues", "Engineering Distilled", notes)
            real = len(tokenizer.encode(prompt, add_special_tokens=False).ids)
            assert real <= WHISPER_WINDOW_TOKENS, f"{script}: {real} tokens"
