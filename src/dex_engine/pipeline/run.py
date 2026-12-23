"""The orchestrator: seed, drain, write, re-enter — and report verbatim.

The ledger is the work queue. A run seeds queued entries for new corpus
URLs, drains everything :func:`is_drainable`, hands units to drivers, writes
deterministically named outputs (reruns overwrite, never duplicate),
downloads media, and renders its report through the ``enrich-report``
surface. Everything enters the queue through one door
(:meth:`_Drain.admit`) — a capture at depth 0, or a promotion the session
named with ``enrich fetch``, bounded there by the re-entry caps.

TWO ``except Exception`` handle failures in the whole pipeline, and both are
named where they sit: the per-unit loop here, and the canonicalization seam
in ``detect``, which types whatever a driver's ``canonical`` raises as the
one refusal every caller already handles. A third, the transport's opener
thread, handles nothing: it re-raises in the caller's thread. Every ledger
write goes through ``ledger.stamp`` with the injected clocks and engine
version.
"""

import contextlib
import dataclasses
import datetime
import itertools
import json
import re
import time
import urllib.parse
from collections import Counter, deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import NamedTuple, assert_never

from dex_engine import atomic, corpus
from dex_engine.capabilities import Capabilities
from dex_engine.capabilities.transcribe.speech import HearsSpeech, cannot_tell
from dex_engine.drivers.fetch import FetchFailure, fetch_classified
from dex_engine.drivers.transport import Transport, urllib_transport
from dex_engine.drivers.ytdlp import DownloadAudio, cached_audio, yt_dlp_audio
from dex_engine.render import surfaces

from . import issues, ledger
from .classify import (
    Classification,
    ProviderInputError,
    ProviderUnavailableError,
    classify_connection,
    scrub,
)
from .detect import (
    Sniff,
    canonical_url,
    detect,
    detect_kind,
    sniff_document,
    sniff_format,
    sniff_media_ext,
)
from .enrichment import (
    TRANSCRIPT_PROVENANCE,
    description_text,
    mask_fetched,
    podcast_body,
    post_body,
    read_enrichment,
    render_enrichment,
    split_transcript,
    transcript_provenance,
    youtube_body,
)
from .ownership import renamed_to, unit_owners, work_identity
from .registry import default_drivers, driver_for
from .results import (
    BrokenFile,
    CognitiveJob,
    IncompleteItem,
    OutstandingUnits,
    ParkedUnit,
    RunPayload,
    RunResult,
    StatusPayload,
    StatusResult,
    UnchangedItem,
    UndescribedItem,
    WriteupItem,
)
from .transcribe import (
    TRANSCRIBE_RUN_CAP,
    Acquired,
    acquire_podcast_audio,
    acquire_post_audio,
    acquire_youtube_audio,
)
from .types import (
    OUTSTANDING,
    PARKED,
    Availability,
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
    SourceDriver,
    Status,
    Transcriber,
    Unusable,
    WorkUnit,
    version_newer,
)
from .urls import ext_of, resolve_repo_path, work_hash

__all__ = [
    "BLOCKED_BACKOFF",
    "CAP_BOUNDS",
    "HARVEST_RULES_VERSION",
    "MAX_BLOCKED_ATTEMPTS",
    "MAX_DEPTH",
    "MAX_URLS_PER_ITEM",
    "MEDIA_MAX_BYTES",
    "MEDIA_MAX_FILES",
    "MEDIA_MAX_FILES_POOLED",
    "NO_SPEECH_DETECTED",
    "POOLED_MEDIA_KINDS",
    "RERUN_DRAIN_CAP",
    "RunContext",
    "digest_orphans",
    "digested_items",
    "duplicate_media_reason",
    "fetch_urls",
    "head_sniffer",
    "is_cognitive_park",
    "is_drainable",
    "is_media_file",
    "is_resting",
    "items_owing_descriptions",
    "items_owing_work",
    "live_item",
    "mark",
    "media_cap",
    "never_harvested",
    "no_providers",
    "passes_recorded",
    "record_pass",
    "refresh_item_frontmatter",
    "run",
    "run_result",
    "run_transcribe",
    "status_report",
    "status_result",
    "transcribe_result",
    "undescribed_media",
    "units_owed",
    "with_something_to_read",
]

# Re-entry caps: mechanical backstops, not targets. Fires are recorded in
# the ledger — a skipped entry naming the bound in `cap` — answered on the
# run report to the session that asked, and read as a tuning signal by the
# health check unless `--force` waived them.
MAX_DEPTH = 4
MAX_URLS_PER_ITEM = 12

# What each bound is called wherever a fire is counted or read. Every
# reader takes its wording from here, so one bound can never read as two.
CAP_BOUNDS: dict[Cap, str] = {
    Cap.DEPTH: f"depth cap ({MAX_DEPTH})",
    Cap.URL_REQUESTED: f"url cap ({MAX_URLS_PER_ITEM} per item)",
}

# A blocked unit gets this many attempts, the last failure escalating to
# manual, and waits out a backoff after each failure before it is tried
# again: an hour, doubling, capped at a day (1, 2, 4, 8, 16, 24, 24 hours),
# so the last try lands about three days after the first failure. Scheduled
# runs can be hourly: without the wait, a rate limit met again mid-throttle
# spends every attempt within hours of the first refusal.
MAX_BLOCKED_ATTEMPTS = 8
BLOCKED_BACKOFF: tuple[datetime.timedelta, ...] = tuple(
    datetime.timedelta(hours=min(2**failed, 24)) for failed in range(MAX_BLOCKED_ATTEMPTS - 1)
)

# `at` is stamped as a failure is recorded, partway through the run that
# failed — up to half an hour in, on a long run — so a wait run out to the
# instant would end just after the scheduled run it was sized for, and the
# unit would slip a whole interval: an hourly schedule's hour becoming two,
# a daily schedule's day becoming two. Each wait falls due early by a
# grace: a tenth of it, never less than this floor.
_BLOCKED_GRACE_FLOOR = datetime.timedelta(minutes=30)


def _blocked_grace(wait: datetime.timedelta) -> datetime.timedelta:
    """How long before ``wait`` has run out a blocked unit falls due."""
    return max(_BLOCKED_GRACE_FLOOR, wait / 10)


def _attempts_left(entry: LedgerEntry) -> bool:
    """Whether a ``blocked`` entry has a try left before the cap escalates it."""
    return (entry.attempts or 0) < MAX_BLOCKED_ATTEMPTS


def _blocked_next_try(entry: LedgerEntry, now: datetime.datetime) -> datetime.datetime | None:
    """When a ``blocked`` entry's backoff lets it go, or None when none holds it at ``now``.

    The wait, less its grace, runs from the line's ``at``, the instant its
    last attempt failed. No backoff holds a unit whose wait has run out;
    nor one out of tries, which the cap holds instead; nor a line without
    ``at`` (written before ``at`` existed), which has nothing to wait
    from; nor one stamped further ahead of ``now`` than the ledger's
    future-skew allowance: it came from a clock set forward, and waiting
    on it would hold the unit for as far as that clock ran ahead.
    """
    if entry.status is not Status.BLOCKED or not _attempts_left(entry):
        return None
    at = entry.at
    if at is None or at > now + ledger.FUTURE_SKEW_ALLOWANCE:
        return None
    wait = BLOCKED_BACKOFF[(entry.attempts or 1) - 1]
    due = at + wait - _blocked_grace(wait)
    return due if due > now else None


def is_resting(entry: LedgerEntry, config: Config) -> bool:
    """Whether ``media_fetch: none`` holds ``entry`` where it is, whatever its retries say."""
    return (
        entry.job is Job.MEDIA
        and config.media_fetch is MediaFetch.NONE
        and entry.status is not Status.MANUAL
    )


def _held_until(
    entry: LedgerEntry, config: Config, now: datetime.datetime
) -> datetime.datetime | None:
    """When the drain next takes a unit its backoff holds at ``now``, or None when none does.

    The one answer to "held or drainable" for a blocked unit with tries
    left. A resting unit's backoff holds nothing: the engine fetches it
    only once media is turned back on, and until then every run defers it
    and says why, whatever its wait.
    """
    return None if is_resting(entry, config) else _blocked_next_try(entry, now)


# Rerun entries (migration reseeds and other rerun:true requeues) drain at
# most this many per full run, AFTER all fresh work — automated pacing so a
# thousand-item reseed never starves new captures or monopolizes a machine.
# The remainder stays queued and drains across subsequent runs.
RERUN_DRAIN_CAP = 50

# Media stage. Two file caps: MEDIA_MAX_FILES bounds media an item merely
# points at (embedded images, extraction assets), while the kinds whose
# media IS the artefact — an Instagram carousel's slides, an X thread's
# pooled photos, one post split across files — get the pooled cap, a
# safety backstop only: truncating a carousel at four slides loses content
# no later stage can see.
MEDIA_MAX_FILES = 4
MEDIA_MAX_FILES_POOLED = 100
POOLED_MEDIA_KINDS = frozenset({Kind.INSTAGRAM, Kind.X})
MEDIA_MAX_BYTES = 10 * 1024 * 1024

# Bumped when the harvest rules change; recorded in passes.jsonl.
HARVEST_RULES_VERSION = 1

_PASS_STAGES = frozenset({"harvest", "digest", "wiki"})

# How much of a rejected pass id the error repeats: enough to recognize a
# typo, bounded so a whole pasted list reads as one line, not 23.
_SHOWN_ID_MAX = 60

# Whitespace and control characters anywhere in a URL make the HTTP client
# refuse the request outright (as a ValueError, outside the
# connection-failure lifecycle every other fetch failure travels).
_UNFETCHABLE_CHARS = re.compile(r"[\s\x00-\x1f\x7f]")


def _unfetchable_media(url: str) -> str | None:
    """Why the transport could never fetch ``url``, or None when it can.

    Media URLs are fetched verbatim — they are checked before they are
    ledgered, so a URL that cannot be a request never enters the queue.
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "the URL cannot be parsed"
    if parts.scheme not in ("http", "https"):
        return "the scheme is not http(s)"
    if not parts.netloc:
        return "the URL names no host"
    if _UNFETCHABLE_CHARS.search(url):
        return "the URL contains whitespace or control characters"
    return None


def media_cap(kind: Kind) -> int:
    """The media-family file bound for a unit of ``kind``."""
    return MEDIA_MAX_FILES_POOLED if kind in POOLED_MEDIA_KINDS else MEDIA_MAX_FILES


def is_media_file(path: Path) -> bool:
    """Whether ``path`` is one of the item's media-family files.

    Downloads (``media-<n>.<ext>``) and extraction assets
    (``<hash6>-asset-<n>.<ext>``) — the files the media caps count,
    the digest lists, and the health check compares that listing against.
    Two shapes wear a media name and are not one:

    Markdown — ``media-<n>.md`` is the session's written description of a
    media capture, and reading it as a file the cap counts (or as a slot
    already taken) let a download land beyond the cap, beside a
    description of something else entirely.

    An atomic write's temp (``media-<n>.<ext>.<random>.tmp``), which a
    process killed mid-download leaves standing: half a file, embeddable
    by nothing, and counted against the cap while it sat there. The slot
    sweep clears one it finds (:meth:`_Drain._clear_media_slot`) — it is
    the only thing that may still look at them.
    """
    return (
        path.is_file()
        and path.suffix not in (".md", atomic.TEMP_SUFFIX)
        and (path.name.startswith("media-") or "-asset-" in path.name)
    )


_DOWNLOAD_NAME = re.compile(r"media-(\d+)\.")


def _download_slot(path: str | None) -> int | None:
    """The slot a recorded ``media-<n>.<ext>`` path names; None for any other output."""
    if path is None:
        return None
    named = _DOWNLOAD_NAME.match(PurePosixPath(path).name)
    return None if named is None else int(named.group(1))


def _another_kinds_output(path: str, entry: LedgerEntry) -> bool:
    """Whether ``path`` names the unit's own output as a kind it no longer is.

    The file name is the record of the kind that wrote it: a redetected
    unit's corrected fetch meets the earlier kind's landing here, and a keep
    records that landing under the kind that wrote it
    (:meth:`_Drain._keep_stored`), so the name and the line agree.
    """
    name = PurePosixPath(path).name
    return any(
        name == f"{kind.value}-{entry.hash[:6]}.md" for kind in Kind if kind is not entry.kind
    )


def _names_unit(
    url: str | None, entry: LedgerEntry, drivers: Sequence[SourceDriver]
) -> bool | None:
    """Whether a URL a file records is the unit's; None where the file records none.

    Asked of the URL's identity, not its spelling: a file landed before a
    re-key records the URL as it was spelled then, and two URLs of one
    identity are one unit.
    """
    if url is None:
        return None
    return url == entry.url or work_identity(url, drivers) == entry.hash


def _page_output(instance: Instance, file: Path) -> bool:
    """Whether ``file`` can be a page unit's output: markdown in an item's enrichment directory.

    The media family is not: a download and the ``media-<n>.md`` description
    of it are named by slots the describe verb fills and the describe row
    counts by name, so a description a unit was closed on stays among them.
    """
    resolved = file.resolve()
    return (
        resolved.suffix == ".md"
        and not resolved.name.startswith("media-")
        and resolved.parent.parent == instance.enrichment_dir.resolve()
    )


def _slot_held(item_dir: Path, slot: int) -> bool:
    """Whether a media file stands in ``slot`` — a description or a temp is not one."""
    return any(is_media_file(path) for path in item_dir.glob(f"media-{slot}.*"))


def _is_transcribe_job(entry: LedgerEntry) -> bool:
    """Transcribe-drain work: a waiting park, or a blocked acquisition retry."""
    return entry.status in (Status.WAITING, Status.BLOCKED) and entry.needs is Need.TRANSCRIBE


# What a post's transcribe park stored beside its video, as the manual park
# a silent video meets names it.
_STORED_WITH_THE_VIDEO = {Kind.INSTAGRAM: "the caption", Kind.X: "the post"}

# What a post's park says when voice detection found no speech in its video.
NO_SPEECH_DETECTED = "voice detection found no speech in the video"

# The work list's reason for an item a rerun took a page from.
_PAGE_LOST = "a page it held is gone since its digest — awaiting a digest without it"


def _provider_input_reason(entry: LedgerEntry, error: ProviderInputError) -> str:
    """The manual-park reason for input a provider could not use.

    The provider's own words lead, always. A post's video then carries the
    disposition it usually needs: silent and music-only video is a large
    share of what Instagram and X hold, so "heard no speech" is a standing
    outcome there rather than a fault to chase — and the text the park
    already stored is a record of the post on its own.
    """
    reason = scrub(str(error))
    stored = _STORED_WITH_THE_VIDEO.get(entry.kind)
    if stored is not None:
        reason += (
            f" — {stored} is already stored; mark done to keep it as the record, or rescue by hand"
        )
    return reason


def _spends_url_budget(entry: LedgerEntry) -> bool:
    """Whether this line spends its item's 12-URL budget.

    Fetched pages only: media downloads and extraction-asset byte-writes
    (the ``job`` field) are not pages, and a skipped line — the cap's own
    markers included — holds no unit.
    """
    return entry.job is None and entry.status is not Status.SKIPPED


def no_providers(need: Need, fmt: Format | None = None) -> Availability:  # noqa: ARG001 — the null seam ignores its inputs
    """The null provider seam: nothing mechanical is wired (tests, bare contexts).

    The real seam is ``Capabilities.available`` — the CLI wires it.
    """
    return Availability(ok=False, reason=f"no mechanical '{need}' provider wired")


@dataclass(frozen=True, slots=True, kw_only=True)
class RunContext:
    """Everything a run needs, constructor-injected — no ambient state.

    ``provider_available`` is the drain predicate's seam and
    ``capabilities`` the registry the transcribe path calls; the CLI wires
    both to the same :class:`~dex_engine.capabilities.Capabilities` so they
    cannot disagree, and tests may fake either independently.
    """

    instance: Instance
    config: Config
    drivers: Sequence[SourceDriver]
    today: Callable[[], datetime.date]
    # the UTC write-instant clock — ledger lines carry it so two machines'
    # writes for one hash order by write time, not by union-merge order
    now: Callable[[], datetime.datetime]
    engine_version: str
    transport: Transport = urllib_transport
    provider_available: Callable[[Need, Format | None], Availability] = no_providers
    capabilities: Capabilities | None = None
    download_audio: DownloadAudio = yt_dlp_audio
    # Voice detection before a post's video is transcribed; the CLI wires
    # the real detector, and the null seam lets every clip through.
    hears_speech: HearsSpeech = cannot_tell
    sleep: Callable[[float], None] = time.sleep
    # The issue filer's seams: the gh runner and the CLI command the
    # issue body names. Injected so filing tests are hermetic.
    gh: issues.GhRunner = issues.gh_runner
    command: str = "enrich"


def head_sniffer(transport: Transport) -> Sniff:
    """A detection sniff seam over ``transport``: one HEAD, content type or None."""

    def sniff(url: str) -> str | None:
        try:
            response = transport(url, method="HEAD")
        except OSError:
            return None  # inconclusive — the GET that follows will classify
        if not response.ok:
            return None
        return response.content_type or None

    return sniff


# Leading bytes cover every signature ``sniff_format`` checks (its longest
# magic number is 5 bytes; anydoc reads container signatures from the
# head). The one exception is a ZIP container, whose package identity
# lives in the central directory at the END of the file — only that magic
# warrants reading the whole file. Everything else (images, video, audio —
# most of media/, and LFS-scale) sniffs from the prefix alone.
_SNIFF_PREFIX_BYTES = 4096
_ZIP_MAGIC = b"PK\x03\x04"


def _sniff_bytes(path: Path) -> bytes:
    """The bytes format detection needs from ``path`` — bounded, not the file."""
    if not path.is_file():
        return b""
    with path.open("rb") as f:
        prefix = f.read(_SNIFF_PREFIX_BYTES)
    if prefix.startswith(_ZIP_MAGIC) and len(prefix) == _SNIFF_PREFIX_BYTES:
        return path.read_bytes()
    return prefix


def is_drainable(
    entry: LedgerEntry, ctx: RunContext, *, now: datetime.datetime | None = None
) -> bool:
    """Whether a run picks ``entry`` up — the drain predicate, total.

    queued always; blocked while attempts remain and no backoff holds it
    (:func:`_held_until`); waiting when a mechanical provider is available;
    error once per newer engine; every terminal status never.

    ``now`` is the instant a blocked entry's backoff is judged at, for a
    caller deciding many entries on one reading of the clock; unset, the
    context's clock is read.
    """
    match entry.status:
        case Status.QUEUED:
            return True
        case Status.BLOCKED:
            instant = ctx.now() if now is None else now
            return _attempts_left(entry) and _held_until(entry, ctx.config, instant) is None
        case Status.WAITING:
            return entry.needs is not None and ctx.provider_available(entry.needs, entry.format).ok
        case Status.ERROR:
            try:
                return version_newer(ctx.engine_version, entry.engine)
            except ValueError:
                # An unparseable stored engine (hand-healed line, ancient
                # relic) must not crash queue-building. Drainable once: the
                # retry re-stamps a valid engine, healing the field.
                return True
        case Status.DONE | Status.DEAD | Status.SKIPPED | Status.MANUAL:
            return False
        case _:
            assert_never(entry.status)


def is_cognitive_park(entry: LedgerEntry, ctx: RunContext) -> bool:
    """Whether ``entry`` waits on a capability that resolves to the cognitive floor.

    The complement of :func:`is_drainable` for a waiting unit, and the one
    place the question is asked: no mechanical provider will ever appear
    for it, so the reader is the provider. Asked per format, because a
    format no mechanical extractor supports falls to the floor while
    another format's provider is active — the capability report is an
    inventory and cannot make that distinction.
    """
    if ctx.capabilities is None or entry.needs is None:
        return False
    return ctx.capabilities.is_cognitive(entry.needs, entry.format)


# ---------------------------------------------------------------------------
# The drain.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class _CapRefusal:
    """A re-entry bound turning a unit away: which bound, and what it says.

    It carries the re-entry it refused (``parent``, ``depth``) because only
    a re-entry can have one — the caps do not read a capture at all —
    and because the marker line records exactly that provenance.

    ``waived`` is ``enrich fetch --force`` on a bound that HAS an override:
    the fire is recorded either way and the unit still enters, so the
    refusal survives as the audit trail behind the line that supersedes it.
    """

    cap: Cap
    reason: str
    waived: bool
    parent: str
    depth: int


@dataclass(frozen=True, slots=True, kw_only=True)
class _Admission:
    """What admitting one URL settled — its identity, and what became of it.

    ``hash``/``url`` are the unit's canonical identity either way, because
    both refusals answer about a named unit. Exactly one of the rest holds:
    ``entry`` is the queued line when the URL was admitted, ``held`` is the
    unit the ledger already had under that hash, and ``cap``/``reason`` name
    the bound that turned it away.
    """

    hash: str
    url: str
    entry: LedgerEntry | None = None
    held: LedgerEntry | None = None
    cap: Cap | None = None
    reason: str | None = None


@dataclass(slots=True)
class _ItemOutcome:
    """What a run did for one item — feeds the report's cognitive work list."""

    new: int = 0
    changed: int = 0
    media: int = 0
    # Units re-fetched to exactly what was already stored. Deliberately NOT
    # part of reason(): an unchanged re-fetch is not new material and must
    # not join the writing-up queue. It is counted because the report has
    # to account for every unit it says it processed — see `unchanged` in
    # the enrich-report payload.
    unchanged: int = 0

    def reason(self) -> str:
        """What landed, named — "3 new" never said new *what*."""
        parts = [
            f"{self.new} new enrichment {'file' if self.new == 1 else 'files'}" if self.new else "",
            f"{self.changed} rewritten" if self.changed else "",
            f"{self.media} media {'file' if self.media == 1 else 'files'}" if self.media else "",
        ]
        return ", ".join(part for part in parts if part)


@dataclass(frozen=True, slots=True, kw_only=True)
class _StoredOutput:
    """A unit's own output as it stands on disk — what a keep records done.

    ``path`` is relative to the instance root, as the ledger records it.
    """

    path: str
    title: str | None
    fields: dict[str, str]
    body: str


@dataclass(slots=True)
class _Drain:
    """One run's mutable state. Internal to this module."""

    ctx: RunContext
    entries: dict[str, LedgerEntry] = field(default_factory=dict)
    # The last line this run appended per hash — what the ledger must
    # resolve those hashes to when the run reports its outcomes
    # (:func:`_writes_that_did_not_land`).
    written: dict[str, LedgerEntry] = field(default_factory=dict)
    item_paths: dict[str, Path] = field(default_factory=dict)
    item_status: dict[str, str] = field(default_factory=dict)
    # What each item's frontmatter states under `media:`, kept from the
    # seeding walk — the describe queue needs it per item, and the walk is
    # the run's one full corpus read.
    stated_media: dict[str, list[str]] = field(default_factory=dict)
    # Unit hashes whose URL some live item's frontmatter shares as http.
    # Canonicalization forces https (identity and hashing are unchanged),
    # so this records that the owner actually shared the source over http
    # — one of the TLS-failure fallback's two licenses, covering captured
    # lines however old. The other is the entry's own typed `http_shared`
    # flag, stamped at the admission door: the only record a PROMOTED
    # http URL has (promotions never live in frontmatter), and the one
    # that keeps a redrain licensed.
    http_shared: set[str] = field(default_factory=set)
    # Which live corpus items own each unit — the corpus's answer, never the
    # ledger line's stored string. Rebuilt after the drain, when this run's
    # children exist to be attributed.
    owners: dict[str, tuple[str, ...]] = field(default_factory=dict)
    no_source_items: list[str] = field(default_factory=list)
    # Live items whose every ledger unit closed without content (dead or
    # skipped) and whose digest is not yet recorded — like the no-source
    # items, owed description + digest from the owner's note, and derived
    # on demand for the report.
    closed_unenriched_items: list[str] = field(default_factory=list)
    # Live items a rerun took a page from since their digest pass that still
    # hold other content, so the listing above does not name them: their
    # digest states what is gone. Derived on demand like it.
    page_lost_items: list[str] = field(default_factory=list)
    # Items carrying media no session has described — derived on demand
    # like the two listings above, and owed by any item however finished
    # its units are (:func:`undescribed_media`).
    undescribed_items: list[UndescribedItem] = field(default_factory=list)
    # Items this run wrote an outcome for — the report's incompleteness
    # section covers exactly these (an item nothing happened to this run has
    # nothing new to say; `enrich status` holds the standing view).
    touched: set[str] = field(default_factory=set)
    # Rerun-cohort pacing bookkeeping (full drains only). The counted set
    # exists because a redetected unit re-enters the live queue and pops
    # twice — one logical unit must spend one slot of the cohort, not two.
    rerun_total: int = 0
    rerun_drained: int = 0
    rerun_counted: set[str] = field(default_factory=set)
    # Hashes kind-corrected THIS run: the once-only guard is per-run state,
    # not ledger history — within a run, a second correction is a ping-pong
    # loop; across runs the world genuinely changes, and a unit may be
    # legitimately re-corrected months later.
    redetected_hashes: set[str] = field(default_factory=set)
    # The units this run parked, each with whether the park changed what
    # was stored — how a rerun that keeps its post counts the item.
    park_writes: dict[str, bool] = field(default_factory=dict)
    queue: deque[str] = field(default_factory=deque)
    # The status each unit's last counted write left it in. A unit parked
    # and then drained past the park in the same run (a post's video
    # transcribed under an active provider) is one unit, counted as it
    # ended the run: tallying every write had the header count it twice,
    # once as the waiting nothing was left in.
    counted: dict[str, Status] = field(default_factory=dict)
    parked: list[ParkedUnit] = field(default_factory=list)
    outcomes: dict[str, _ItemOutcome] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    # Which of the notes say something other than what went wrong
    # (:meth:`_note_pacing`, :meth:`_note_did`, :meth:`_note_broken`).
    pacing: list[str] = field(default_factory=list)
    did: list[str] = field(default_factory=list)
    broken: list[BrokenFile] = field(default_factory=list)
    broken_notes: list[str] = field(default_factory=list)
    # Error outcomes captured at the catch site for the issue filer —
    # the ledger keeps only the scrubbed message; the fingerprint needs the
    # traceback while the exception object is still in hand.
    error_events: list[issues.ErrorEvent] = field(default_factory=list)
    sniff: Sniff | None = None
    # Transcription is capped per run so a resurrected backlog never
    # monopolizes a machine (the dedicated verb sets this from --limit).
    # Only attempts that REACH a provider spend it.
    transcribe_budget: int | None = TRANSCRIBE_RUN_CAP
    transcribed: int = 0
    deferred_transcriptions: int = 0
    # Ledgered media units left resting because `media_fetch` is `none` —
    # noted once, like the transcription deferral.
    deferred_media: int = 0
    # Per-item fetched-page counts, maintained beside the entries so the
    # URL-cap check is not a full recount per admission (quadratic in the
    # item's ledger). Built lazily from the entries, updated in `record` —
    # the one door entries change through — and dropped whenever ownership
    # re-resolves, because the counts attribute exactly as `owner_of` does.
    _fetched_counts: dict[str, int] | None = None
    # Each unit's latest line that recorded an output, superseded or not —
    # what a media slot is owned through. Read off the file the first time a
    # slot is asked for, and kept current in `record` from then on.
    _outputs: dict[str, LedgerEntry] | None = None
    # One append handle for the run's many ledger writes (open-per-line
    # cost the drain per unit). Every line is flushed as written, so the
    # read-backs (mark's, the report's) and any concurrent reader see it
    # exactly as they did under open-per-line; the verbs close it when
    # they finish.
    _appender: ledger.Appender = field(init=False)

    def __post_init__(self) -> None:
        self.entries = ledger.load(self.ctx.instance.ledger_path)
        self.sniff = head_sniffer(self.ctx.transport)
        self._appender = ledger.Appender(self.ctx.instance.ledger_path)

    def close_ledger(self) -> None:
        """Release the run's append handle (every line is already flushed)."""
        self._appender.close()

    # -- seeding ---------------------------------------------------------

    def seed_from_corpus(self) -> None:
        """Every captured URL and media file becomes a ledger entry from birth."""
        for path in sorted(self.ctx.instance.corpus_dir.glob("*/*.md")):
            try:
                item = corpus.read_item(path)
            except (OSError, UnicodeDecodeError, corpus.CorpusSchemaError) as e:
                # An unreadable item — nonconforming frontmatter, non-UTF-8
                # bytes, a directory or broken symlink the glob matched — is
                # judgment work: named on the report, skipped this run,
                # never fatal to seeding.
                rel = str(path.relative_to(self.ctx.instance.root))
                detail = " ".join(str(e).removeprefix(f"{path}: ").split())
                self._note_broken(
                    {"path": rel, "why": detail},
                    f"corpus item {rel} is unreadable — {detail} — "
                    "skipped this run; repair the file by hand",
                )
                continue
            self.item_paths[item.id] = path
            self.item_status[item.id] = item.status
            self.stated_media[item.id] = list(item.media)
            for url in item.urls:
                try:
                    admission = self.admit(item.id, url)
                except ValueError as e:
                    # One malformed capture URL parks THAT URL; it never
                    # aborts the run (frontmatter is immutable provenance —
                    # garbage in it is judgment work, hence manual).
                    self.park_bad_seed(item.id, url, e)
                    continue
                if url.startswith("http://"):
                    # The owner shared this source as http; canonicalization
                    # forces https anyway, so remember the fact here — it is
                    # what licenses the TLS-failure http fallback.
                    self.http_shared.add(admission.hash)
            for repo_path in item.media:
                self._seed_media_file(item.id, repo_path)
        self.resolve_owners()

    def resolve_owners(self) -> None:
        """Re-read which live corpus item owns each unit (one corpus pass)."""
        self.owners = _unit_owners(self.ctx.instance, self.entries, self.ctx.drivers)
        # The counts attribute by owner, so a new answer to "whose unit is
        # this" (a rename mid-run) invalidates them wholesale — they
        # rebuild from the entries on the next cap check.
        self._fetched_counts = None

    def owner_of(self, entry: LedgerEntry) -> str:
        """Which live item owns this unit's work — the corpus's answer.

        The single-name form of :func:`_unit_owners`, for the write path.
        A line's ``item`` is the attribution as of the day it was written,
        and migration 1 carries a stated item verbatim, so a unit of an
        item RENAMED since names an id no corpus file answers to — and the
        drain carries that string into the next line it records and into
        the ``enrichment/<item>/`` path it writes, filing live work under a
        dead id. Every reader resolves ownership off the corpus; so does
        every write, which is the same question asked once more at the
        moment the answer is committed.

        The stored string wins wherever it is still one of the owners: a
        unit two live items share must not migrate between them run to run.
        It is also the fallback where nothing live claims the work at all,
        exactly as the read side falls back — an unclaimed unit belongs to
        whoever the line says, which is lint's ghost-item finding to
        report, never this to silently reassign. So a stale ``item`` on an
        old line stays what it is, historical attribution, and no persisted
        line is ever rewritten to heal it.
        """
        return _owner(entry, self.owners)

    def owners_of(self, entry: LedgerEntry) -> tuple[str, ...]:
        """Every item the corpus resolves this unit to — never empty.

        The multi-claimant face of :meth:`owner_of`, for membership
        questions: a URL two items list is owed by BOTH, so "is this item
        among the unit's claimants" must be asked of the whole tuple —
        compared against the single-name form it always answered for the
        first claimant alone, and the second claimant of every shared
        unit read as owning nothing.
        """
        return self.owners.get(entry.hash) or (entry.item,)

    def claimants(self, entry: LedgerEntry, holder: str) -> tuple[str, ...]:
        """Who owes writing up a unit's new material: the item holding its file, then the rest.

        A URL two items list is one unit, whose file stands under one of
        them, but its new material is new to both: naming the holder alone
        left the other to surface later on the digest backstop.
        """
        return (holder, *(owner for owner in self.owners_of(entry) if owner != holder))

    def _owed(self, entry: LedgerEntry, holder: str) -> Iterator[_ItemOutcome]:
        """Each claimant's outcome to credit new material to, each marked touched.

        Touched, because the report holds back an item still owing a unit:
        a co-owner credited without it went on the writing-up list while it
        was still ``raw``.
        """
        for claimant in self.claimants(entry, holder):
            self.touched.add(claimant)
            yield self.outcomes.setdefault(claimant, _ItemOutcome())

    def _seed_media_file(self, item_id: str, repo_path: str) -> None:
        """Materialized files feed the pipeline: format detect → extract queue.

        Only document formats become work units — images and unknowns are
        described cognitively at ingest, never queued. A file on disk that
        cannot be read for what it is (an un-pulled LFS pointer) still
        seeds by its extension so the file driver can park it with the pull
        hint rather than it vanishing.
        """
        work_key = f"file:{repo_path}"
        unit_hash = work_hash(work_key)
        if unit_hash in self.entries:
            return
        file_path = resolve_repo_path(self.ctx.instance.root, repo_path)
        if file_path is None:
            # An escaping media path is a bad seed, parked before any read —
            # frontmatter is owner-editable data, never a path to trust.
            self.record(
                LedgerEntry(
                    hash=unit_hash,
                    url=work_key,
                    item=item_id,
                    kind=Kind.FILE,
                    status=Status.MANUAL,
                    engine="seed",  # stamped in record
                    date=datetime.date.min,
                    reason="media path points outside the instance root — heal the capture",
                ),
                count=True,
            )
            return
        if not file_path.is_file():
            # A stated path naming no file is a bad seed too. Nothing
            # downstream counts it — the describe queue skips it, the
            # sniff below reads no bytes — so this line is the only place
            # the gap is ever said out loud.
            self.record(
                LedgerEntry(
                    hash=unit_hash,
                    url=work_key,
                    item=item_id,
                    kind=Kind.FILE,
                    status=Status.MANUAL,
                    engine="seed",  # stamped in record
                    date=datetime.date.min,
                    reason="stated media file is not on disk — heal the capture",
                ),
                count=True,
            )
            return
        try:
            data = _sniff_bytes(file_path)
        except OSError as e:
            # Seeding's one file read: an unreadable media file (permissions,
            # a vanished LFS object) is named on the report, never fatal.
            detail = " ".join(str(e).split())
            self._note_broken(
                {"path": repo_path, "why": detail},
                f"media file {repo_path} could not be read — {detail} — skipped this run",
            )
            return
        fmt = sniff_format(data, name=repo_path.rsplit("/", 1)[-1])
        if fmt is None:
            return
        self.record(
            LedgerEntry(
                hash=unit_hash,
                url=work_key,
                item=item_id,
                kind=Kind.FILE,
                format=fmt,
                status=Status.QUEUED,
                engine="seed",  # stamped in record
                date=datetime.date.min,
            )
        )

    def park_bad_seed(
        self, item_id: str, url: str, exc: ValueError, *, what: str = "capture URL"
    ) -> None:
        """Park one unfetchable URL manual — the bad-seed containment."""
        unit_hash = work_hash(url)  # canonicalization may have failed — key on the raw URL
        if unit_hash in self.entries:
            return
        self.record(
            LedgerEntry(
                hash=unit_hash,
                url=url,
                item=item_id,
                kind=Kind.WEB,  # pattern-undetectable; the catch-all's kind
                status=Status.MANUAL,
                engine="seed",  # stamped in record
                date=datetime.date.min,
                reason=f"unfetchable {what}: {scrub(str(exc))}",
            ),
            count=True,
        )

    def identify(self, url: str) -> tuple[str, str]:
        """Canonical form and work hash — delegation lives in detect."""
        canonical = canonical_url(url, self.ctx.drivers)
        return canonical, work_hash(canonical)

    # -- admission -------------------------------------------------------

    def admit(
        self,
        item_id: str,
        url: str,
        *,
        via: str | None = None,
        parent: LedgerEntry | None = None,
        force: bool = False,
    ) -> _Admission:
        """The one road into the queue — every unit this engine works enters here.

        Canonical form keys the ledger; a hash the ledger already holds as a
        unit is never re-admitted; provenance is assigned from the spawning
        entry, never by a caller; the re-entry caps bound anything spawned;
        and what survives is recorded ``queued``, which is what puts it in
        front of the drain — every admission happens before :meth:`drain`
        builds its queue, and the queue is built from the entries.

        What a refusal MEANS is the caller's, because the two callers answer
        to different people: a corpus batch has nobody to answer and seeds
        around it, while ``enrich fetch`` answers the owner who asked, with
        the ``--force`` route where the bound has one.

        Args:
            item_id: The owning corpus item id.
            url: The URL as captured or as named on the command line.
            via: Provenance for a spawned unit; None for a capture.
            parent: The spawning entry — what makes this a re-entry.
            force: Waive a bound that has an override.

        Returns:
            The identity, and what became of it (:class:`_Admission`).

        Raises:
            ValueError: The URL canonicalizes or detects to nothing — the
                bad-seed class both callers park.
        """
        canonical, unit_hash = self.identify(url)
        held = self.entries.get(unit_hash)
        if held is not None and not _is_cap_refusal(held):
            # One URL is one unit: a hash the ledger already holds is never
            # re-admitted (which is also the two-items dedupe edge — the
            # first item won). A cap-fire marker holds no unit, though — it
            # records refused work — so it stands in the way of nothing.
            return _Admission(hash=unit_hash, url=canonical, held=held)
        refusal = self._cap_refusal(item_id, parent, force=force)
        if refusal is not None:
            self._record_cap_fire(
                refusal, unit_hash=unit_hash, url=canonical, item_id=item_id, via=via, held=held
            )
            if not refusal.waived:
                return _Admission(
                    hash=unit_hash, url=canonical, cap=refusal.cap, reason=refusal.reason
                )
        detection = detect(url, self.ctx.drivers, sniff=self.sniff)
        entry = self.record(
            LedgerEntry(
                hash=unit_hash,
                url=canonical,
                item=item_id,
                kind=detection.kind,
                format=detection.format,
                status=Status.QUEUED,
                # The admission door is the ONE place the pre-canonical
                # spelling is in hand, so the http-share fact is recorded
                # here — captured or promoted alike. It licenses the
                # TLS-failure http fallback, and riding the line it
                # survives redrains, which frontmatter cannot cover for a
                # promotion (promoted URLs live in the ledger only).
                http_shared=url.startswith("http://"),
                engine="seed",  # stamped in record
                date=datetime.date.min,
                via=via,
                parent=None if parent is None else parent.hash,
                depth=None if parent is None else (parent.depth or 0) + 1,
            )
        )
        return _Admission(hash=unit_hash, url=canonical, entry=entry)

    def _cap_refusal(
        self, item_id: str, parent: LedgerEntry | None, *, force: bool
    ) -> _CapRefusal | None:
        """Which re-entry bound refuses a unit spawned here, and what it says.

        **The caps bound re-entry and nothing else**, so a capture is
        never asked: it has no parent, comes in at depth 0 through the
        queue's own front door, and what the owner shared is not a
        promotion for a bound to turn away. Making that the first question
        is what keeps an owner's twelve-URL capture out of the health
        check's harvest-drift reading.

        Depth is asked before the budget: a unit past the depth bound is
        out of the queue's reach whatever the item's URL count looks like.

        The two bounds differ in what may be done about them, so their
        refusals do too. The URL bound is a budget on how much of the web
        one item drags in and answers whoever asked, so ``--force`` exceeds
        it deliberately. Depth is a hard bound on how far the queue
        may walk from a shared URL; the design gives it no override, so the
        refusal names no route rather than offering one that does nothing.
        """
        if parent is None:
            return None
        depth = (parent.depth or 0) + 1
        if depth > MAX_DEPTH:
            return _CapRefusal(
                cap=Cap.DEPTH,
                reason=f"{CAP_BOUNDS[Cap.DEPTH]} reached — a hard bound, with no --force route",
                waived=False,
                parent=parent.hash,
                depth=depth,
            )
        if self.fetched_count(item_id) >= MAX_URLS_PER_ITEM:
            bound = CAP_BOUNDS[Cap.URL_REQUESTED]
            return _CapRefusal(
                cap=Cap.URL_REQUESTED,
                reason=(
                    f"{bound} exceeded by --force"
                    if force
                    else f"{bound} reached — rerun with --force to exceed"
                ),
                waived=force,
                parent=parent.hash,
                depth=depth,
            )
        return None

    def _record_cap_fire(  # noqa: PLR0913 — the refused unit's identity, entire
        self,
        refusal: _CapRefusal,
        *,
        unit_hash: str,
        url: str,
        item_id: str,
        via: str | None,
        held: LedgerEntry | None,
    ) -> None:
        """Record the marker line: refused work, named by the bound.

        The kind is pattern-detected — refused work never spends a request
        on the network it was refused from.
        """
        if held is not None and held.reason == refusal.reason:
            # A refusal that says byte-for-byte what the last one said adds
            # nothing to the audit trail.
            return
        self.record(
            LedgerEntry(
                hash=unit_hash,
                url=url,
                item=item_id,
                kind=detect_kind(url, self.ctx.drivers),
                status=Status.SKIPPED,
                cap=refusal.cap,
                forced=refusal.waived,
                engine="seed",  # stamped in record
                date=datetime.date.min,
                via=via,
                parent=refusal.parent,
                depth=refusal.depth,
                reason=refusal.reason,
            ),
            # A waived fire is the audit trail behind the queued line that
            # supersedes it in the same breath, never an outcome to count.
            count=not refusal.waived,
        )

    # -- the loop --------------------------------------------------------

    def drain(self, *, limit: int | None = None, only: set[str] | None = None) -> None:
        """Process every drainable entry (or the ``only`` subset), FIFO.

        The full drain (no ``only`` subset) runs in priority order: all
        fresh (non-rerun) work first, uncapped, then rerun entries up to
        :data:`RERUN_DRAIN_CAP` — the remainder stays queued for the next
        run and the report names the cohort position. An explicit ``limit``
        binds the whole run; the rerun cap binds the rerun slice within it.
        Targeted drains (``only``) are owner-directed — no rerun pacing.
        Blocked units in scope that a backoff still holds are passed over,
        and named in a note (:func:`_backoff_note`).
        """
        scope = [
            entry for unit_hash, entry in self.entries.items() if only is None or unit_hash in only
        ]
        drainable, held = _triage(scope, self.ctx, self.ctx.now())
        note = _backoff_note(held)
        if note is not None:
            self._note_pacing(note)
        if only is None:
            fresh = [entry.hash for entry in drainable if not entry.rerun]
            reruns = [entry.hash for entry in drainable if entry.rerun]
            self.rerun_total = len(reruns)
            self.queue = deque(fresh + reruns[:RERUN_DRAIN_CAP])
        else:
            self.queue = deque(entry.hash for entry in drainable)
        processed = 0
        while self.queue and (limit is None or processed < limit):
            entry = self.entries[self.queue.popleft()]
            # The live clock, not the triage's reading: a unit blocked again
            # earlier in this run is stamped after that reading, and judged
            # at it, its `at` would look set forward and the unit due.
            if not is_drainable(entry, self.ctx):
                continue  # superseded while queued
            if not self._process(entry):
                continue  # cap-deferred, untouched — a no-op must not spend the limit
            processed += 1
            if only is None and entry.rerun and entry.hash not in self.rerun_counted:
                self.rerun_counted.add(entry.hash)
                self.rerun_drained += 1
        self._note_rerun_cohort()
        self._refresh_items()

    def _note_rerun_cohort(self) -> None:
        if not self.rerun_total:
            return
        note = f"rerun cohort: {self.rerun_drained} of {self.rerun_total} drained"
        remainder = self.rerun_total - self.rerun_drained
        if remainder:
            note += f"; {remainder} queue for the next run"
        self._note_pacing(note)

    def _note_pacing(self, note: str) -> None:
        """Note what the engine takes up by itself later, or the owner's config holds back."""
        self.notes.append(note)
        self.pacing.append(note)

    def _note_did(self, note: str) -> None:
        """Note how the run dealt with something that is settled by it."""
        self.notes.append(note)
        self.did.append(note)

    def _note_broken(self, file: BrokenFile, note: str) -> None:
        """Note a file no run gets past until a session mends it."""
        self.notes.append(note)
        self.broken_notes.append(note)
        self.broken.append(file)

    def _process(self, entry: LedgerEntry) -> bool:
        """Process one unit; False means a deferred no-op (nothing spent)."""
        # The media stage gives blocked downloads normal retry rules, and
        # the typed job field is what routes them back to the redrain.
        media_job = entry.job is Job.MEDIA
        if media_job and self.ctx.config.media_fetch is MediaFetch.NONE:
            # `none` gates the download, and THIS is the one gate: every
            # media unit is ledgered at emit, so a freshly emitted child
            # and a redrained one rest identically — same status, no
            # attempts burned, like a waiting unit under an absent
            # provider — and drain again when the owner turns media on.
            if not self.deferred_media:
                self._note_pacing(
                    "media_fetch is `none` — media downloads rest where they are "
                    "until it is turned back on"
                )
            self.deferred_media += 1
            return False
        transcribe_job = not media_job and _is_transcribe_job(entry)
        if transcribe_job and not self._transcribe_slot():
            return False  # stays waiting untouched; the deferral is noted once
        try:
            # The try spans ALL per-unit processing:
            # fetch/transcribe/download, output write, media stage, asset
            # writes. An engine bug anywhere in it ledgers `error` — the
            # outcome line supersedes any partial one — never aborts the run.
            if media_job:
                self._download_media(entry)
            elif transcribe_job:
                self._transcribe_unit(entry)
            else:
                self._drive_unit(entry)
        except ProviderInputError as e:
            self._close_unheard(entry, reason=_provider_input_reason(entry, e), cause=scrub(str(e)))
        except Exception as e:  # noqa: BLE001 — the per-unit broad catch, one of two
            self.record_outcome(entry, status=Status.ERROR, error=scrub(f"{type(e).__name__}: {e}"))
            self.error_events.append(
                issues.error_event(
                    unit_hash=entry.hash, kind=entry.kind, unit_format=entry.format, exc=e
                )
            )
        return True

    def _drive_unit(self, entry: LedgerEntry) -> None:
        driver = driver_for(entry.kind, self.ctx.drivers)
        if driver is None:
            # Every work-unit kind has a driver in the shipped registry;
            # a partial registry (tests, exotic wiring) parks honestly.
            self.record_outcome(
                entry,
                status=Status.MANUAL,
                reason=f"no driver for kind '{entry.kind}' in this registry",
            )
            return
        unit = WorkUnit(
            hash=entry.hash,
            url=entry.url,
            kind=entry.kind,
            format=entry.format,
            item=self.owner_of(entry),
            depth=entry.depth or 0,
            parent=entry.parent,
        )
        try:
            fetched = driver.fetch(unit)
            retry = self._http_retry_unit(entry, unit, fetched)
            if retry is not None:
                self._note_did(
                    f"{unit.url}: https refused at the TLS layer — refetched over "
                    "http, which is how the owner shared this source"
                )
                self.ctx.sleep(driver.sleep)  # two requests, politeness between them
                fetched = driver.fetch(retry)
            self._apply(entry, fetched)
        finally:
            # Politeness holds even when the fetch failed.
            self.ctx.sleep(driver.sleep)

    def _http_retry_unit(
        self, entry: LedgerEntry, unit: WorkUnit, fetched: Outcome
    ) -> WorkUnit | None:
        """The http-variant retry for a TLS-refused fetch, or None.

        Canonicalization forces https, so an http-only source is asked for
        over a TLS it does not speak and parks blocked forever. When the
        https fetch failed at the TLS layer (the typed ``Refused.tls``
        marker, never the evidence prose) AND the source was actually
        shared as http, the same unit is refetched over http — identity,
        hashing and the ledger URL all unchanged; only the wire request
        downgrades. A TLS failure on a genuinely https-shared URL never
        downgrades: it stays blocked, exactly as before. The check lives
        here, at the run/fetch seam, so drivers stay ignorant of it.

        Two licenses, either one enough: a live frontmatter listing the
        http variant (:attr:`http_shared`, read at seeding — it covers
        every captured line, however old), or the entry's own typed
        ``http_shared`` flag, stamped at the admission door — the only
        record a PROMOTED http URL has, since promoted URLs never live in
        frontmatter, and the record that keeps a redrain licensed.
        """
        if not (isinstance(fetched, Refused) and fetched.tls):
            return None
        licensed = unit.hash in self.http_shared or entry.http_shared
        if not licensed or not unit.url.startswith("https://"):
            return None
        return dataclasses.replace(unit, url="http://" + unit.url.removeprefix("https://"))

    # -- the transcribe drain ----------------------------------------

    def _transcribe_slot(self) -> bool:
        """Whether the per-run transcription cap has room for one more."""
        if self.transcribe_budget is not None and self.transcribed >= self.transcribe_budget:
            if self.deferred_transcriptions == 0:
                self._note_pacing(
                    f"transcription capped at {self.transcribe_budget} this run — "
                    "the rest of the waiting cohort drains next run "
                    "(or now: `dex enrich transcribe --limit N`)"
                )
            self.deferred_transcriptions += 1
            return False
        return True

    def _transcribe_unit(self, entry: LedgerEntry) -> None:
        """Drain one transcribe job through the capability.

        Call-time capability failures keep the entry ``waiting`` with the
        stated reason (retried next run — no clock); acquisition failures
        take the blocked lifecycle (backoff and attempts, manual at the last);
        confirmed-gone sources and judgment cases park honestly;
        ``ProviderInputError`` propagates for the manual mapping.
        """
        transcriber = self.ctx.capabilities.transcriber() if self.ctx.capabilities else None
        if transcriber is None:
            availability = self.ctx.provider_available(Need.TRANSCRIBE, None)
            self.record_outcome(
                entry, status=Status.WAITING, needs=Need.TRANSCRIBE, reason=availability.reason
            )
            return
        self._note_first_run(transcriber)
        acquired = self._acquire_audio(entry)
        if isinstance(acquired, Classification):
            self._apply_acquisition_failure(entry, acquired)
            return
        if entry.kind in _STORED_WITH_THE_VIDEO and self.ctx.hears_speech(acquired.audio) is False:
            # A post's video is asked before any transcriber hears it, since
            # silence comes back from one as invented speech. Nothing reached
            # a provider, so the per-run cap stays unspent, and the download
            # goes: a retry would fetch the same silence and hear it again.
            acquired.audio.unlink(missing_ok=True)
            raise ProviderInputError(NO_SPEECH_DETECTED)
        # The budget is spent HERE — only an attempt that reaches a
        # provider burns the per-run cap: failed acquisitions and
        # provider-missing passes must not starve the drainable cohort.
        self.transcribed += 1
        try:
            transcript = transcriber.transcribe(acquired.audio, acquired.prompt)
        except ProviderUnavailableError as e:
            # An available() failure discovered at call time — the
            # mechanical provider is, in truth, not available. Audio stays
            # cached (retries don't re-download).
            self.record_outcome(
                entry, status=Status.WAITING, needs=Need.TRANSCRIBE, reason=scrub(str(e))
            )
            return
        except OSError as e:
            self.record_outcome(
                entry,
                status=Status.WAITING,
                needs=Need.TRANSCRIBE,
                reason=f"transcription failed: {classify_connection(e).reason}",
            )
            return
        meta = dict(acquired.meta)
        meta["via"] = transcriber.name  # raw transcript, stamped via/model
        meta["model"] = transcriber.model
        body = _transcript_body(entry.kind, acquired.prefix, transcript)
        self._land(entry, meta, body)
        # Audio lifecycle: the transcript supersedes the audio — delete on
        # success only; pending/failed audio stays cached for the retry.
        acquired.audio.unlink(missing_ok=True)

    def _note_first_run(self, transcriber: Transcriber) -> None:
        """Surface an ok-with-caveat availability (the slow first run, explained)."""
        availability = transcriber.available()
        if availability.ok and availability.reason:
            note = f"{transcriber.name}: {availability.reason}"
            if note not in self.notes:
                self._note_did(note)

    def _acquire_audio(self, entry: LedgerEntry) -> Acquired | Classification:
        """Audio acquisition belongs to the drain, per kind."""
        audio_dir = self.ctx.instance.cache_dir / "audio"
        # Every transcribable kind parks with content already in hand (a
        # description, show notes, a caption) and composes the transcript
        # onto what that park wrote, so each acquisition reads the unit's
        # own output file.
        enrichment = self._output_file(entry)
        match entry.kind:
            case Kind.YOUTUBE:
                return acquire_youtube_audio(entry, enrichment, audio_dir, self.ctx.download_audio)
            case Kind.PODCAST:
                return acquire_podcast_audio(entry, enrichment, audio_dir, self.ctx.transport)
            case Kind.INSTAGRAM | Kind.X:
                return acquire_post_audio(entry, enrichment, audio_dir, self.ctx.transport)
            case _:
                return Classification(
                    status=Status.MANUAL,
                    reason=(
                        f"no audio-acquisition path for kind '{entry.kind}' — "
                        "transcription covers youtube, podcast, instagram and x work"
                    ),
                )

    def _apply_acquisition_failure(self, entry: LedgerEntry, failure: Classification) -> None:
        match failure.status:
            case Status.BLOCKED:
                # Acquisition failures are not provider failures — the
                # normal blocked lifecycle applies, backoff and attempts
                # and all, escalating to manual at the last. `needs` keeps
                # the retry routed back through the transcribe drain, never
                # the driver.
                self._apply_blocked(
                    entry,
                    f"audio acquisition failed: {failure.reason}",
                    needs=Need.TRANSCRIBE,
                )
            case Status.DEAD if entry.kind is Kind.PODCAST:
                # A 404ing enclosure is often just an expired signed URL —
                # the EPISODE is not confirmed gone. Manual, with the
                # re-resolve route stated.
                self.record_outcome(
                    entry,
                    status=Status.MANUAL,
                    reason=(
                        f"audio enclosure gone ({failure.reason}) — requeue the unit so "
                        "the podcast driver re-resolves it, or rescue by hand"
                    ),
                )
            case Status.DEAD if entry.kind is Kind.INSTAGRAM:
                # The URL that died is the media proxy's, not Instagram's —
                # an unmaintained host going dark is its expected end, and
                # says nothing about the reel.
                self.record_outcome(
                    entry,
                    status=Status.MANUAL,
                    reason=(
                        f"the media proxy stopped serving the video ({failure.reason}) — "
                        "requeue the unit so the instagram driver re-resolves it, or point "
                        "instagram_base_url at another host"
                    ),
                )
            case Status.DEAD if entry.kind is Kind.X:
                # A post's video can go while the post stands, and the post
                # the park already stored is a record of it either way.
                self._close_unheard(
                    entry,
                    reason=(
                        f"the post's video stopped serving ({failure.reason}) — requeue the "
                        "unit so the x driver re-resolves it, or mark done to keep the stored "
                        "post as the record"
                    ),
                    cause=f"its video stopped serving ({failure.reason})",
                )
            case Status.SKIPPED:
                self._close_unheard(
                    entry,
                    reason=(
                        f"{failure.reason} — too large to transcribe here; mark done to keep "
                        "the stored post as the record"
                    ),
                    cause=failure.reason,
                )
            case Status.DEAD | Status.MANUAL:
                self._close_unheard(entry, reason=failure.reason, status=failure.status)
            case _:
                raise RuntimeError(f"unclassifiable acquisition failure {failure.status!r}")

    def _close_unheard(
        self,
        entry: LedgerEntry,
        *,
        reason: str,
        status: Status = Status.MANUAL,
        cause: str | None = None,
    ) -> None:
        """Close a transcribe job that ended without a transcript.

        A rerun of an x post re-fetched and stored the post before reaching
        for its video, so the post stays done rather than turning into a
        park, whatever ended the transcription: a silent video, a dead or
        unreachable one, a park that cannot be read back. A rerun reaches
        here only without a stored transcript — one that held a transcript
        landed its re-fetch around it instead of parking
        (:meth:`_kept_transcript`) — so the file kept is the park itself.
        The video file an earlier fetch downloaded is left as it is, because
        for a silent video that file and its description are the only record
        of it. Everything else parks as ``status`` with ``reason``, a fresh
        share of the same post included, since nothing has landed for it.
        """
        stored = self._output_file(entry)
        if (
            entry.rerun
            and entry.kind is Kind.X
            and entry.needs is Need.TRANSCRIBE
            and stored.is_file()
        ):
            path = str(stored.relative_to(self.ctx.instance.root))
            _drop_superseded_outputs(self.ctx.instance, entry, path, drivers=self.ctx.drivers)
            # Parked in an earlier run, the park's effect is unknown here:
            # taken as a rewrite, since a needless re-digest costs less than
            # a lost one.
            changed = self.park_writes.get(entry.hash, True)
            self.record_outcome(
                entry,
                status=Status.DONE,
                path=path,
                landed=None if changed else self._landed_on(entry, path),
            )
            # The job ends here, and nothing retries it to want the video.
            audio = cached_audio(self.ctx.instance.cache_dir / "audio", entry.hash)
            if audio is not None:
                audio.unlink()
            if changed:
                for outcome in self._owed(entry, self.owner_of(entry)):
                    outcome.changed += 1
            else:
                self.outcomes.setdefault(self.owner_of(entry), _ItemOutcome()).unchanged += 1
            self._note_did(
                f"item {self.owner_of(entry)}: the rerun of {entry.url} ended without a "
                f"transcript ({cause or reason}) — the post stays done as it was re-fetched"
            )
            return
        self.record_outcome(entry, status=status, reason=reason)

    def _apply(self, entry: LedgerEntry, fetched: Outcome) -> None:
        """Map what the driver FOUND onto the unit's lifecycle — the one total match.

        The driver states its finding as a typed outcome; what that means
        for the unit's status is decided here and nowhere else. ``Missing``
        is the only road to ``dead``. The match is total over the union —
        a new outcome variant is a type error at this site until an arm
        says what it means. Every arm that would leave the unit holding
        nothing records through :meth:`_apply_failure`.
        """
        match fetched:
            case Content():
                self._apply_content(entry, fetched)
            case Missing(evidence=evidence):
                self._apply_failure(entry, Status.DEAD, evidence)
            case Refused(evidence=evidence, permanent=True):
                # Retrying can never change the answer, so the blocked
                # lifecycle's attempts would teach nothing: the engine
                # gives the unit up for judgment now.
                self._apply_failure(entry, Status.MANUAL, evidence)
            case Refused(evidence=evidence):
                self._apply_blocked(entry, evidence, give_up=self._apply_failure)
            case Unusable(evidence=evidence, rescuable=True):
                self._apply_failure(entry, Status.MANUAL, evidence)
            case Unusable(evidence=evidence):
                # Nothing there for judgment either: closed out, owing
                # nothing, holding nothing hostage.
                self._apply_failure(entry, Status.SKIPPED, evidence)
            case NeedsCapability():
                self._apply_needs(entry, fetched)
            case Redetected():
                self._apply_redetection(entry, fetched)
            case _:
                assert_never(fetched)

    def _apply_content(self, entry: LedgerEntry, content: Content) -> None:
        if content.body is None:
            self.record_outcome(entry, status=Status.DONE)
        elif self._kept_larger_stored(entry, content.body):
            return
        else:
            self._land(entry, content.meta, content.body)
        if content.assets:
            self._write_assets(self.entries[entry.hash], content.assets)
        if content.media:
            # ALWAYS ledgered at emit, whatever `media_fetch` says: the
            # config gates the download alone (`_process`), so under
            # `none` the child rests queued — the one mechanism the
            # redrain's resting path already is — and drains the moment
            # the owner turns media back on. Gating the emit dropped the
            # URLs outright: no line, no note, no recovery.
            self._media_stage(self.entries[entry.hash], content.media)

    def _apply_needs(self, entry: LedgerEntry, needs: NeedsCapability) -> None:
        if not self._kept_transcript(entry, needs):
            self._park(entry, needs)
        if needs.media:
            # Ledgered at emit whatever `media_fetch` says, exactly as a
            # Content emit is: the config gates the download alone
            # (`_process`), so under `none` the child rests queued rather
            # than being dropped with no line, no note and no recovery.
            self._media_stage(self.entries[entry.hash], needs.media)
        # A park the run itself can drain re-queues at once — the drain
        # predicate is the next run's, asked now. A transcribe park under an
        # active provider is the case: fetch and transcription are separate
        # stages by design, but "separate" meant a reel cost a second run
        # (or a hand-run drain verb) with the capability sitting active. A
        # capability-missing park fails the predicate and rests as before;
        # a failed transcription re-parks through its own path, never this
        # one, so the re-queue cannot loop.
        if is_drainable(self.entries[entry.hash], self.ctx):
            self.queue.append(entry.hash)

    def _park(self, entry: LedgerEntry, needs: NeedsCapability) -> None:
        if needs.body is not None or needs.meta.get("enclosure") is not None:
            # A parking driver may still have real content (a podcast's
            # show notes, the enclosure pointer in meta) — written now,
            # completed by the drain; the item is not yet cognitive work,
            # so the write is not an outcome. A waiting-transcribe park
            # carrying an enclosure ALWAYS writes its park file: the drain
            # re-fetches the audio from that frontmatter pointer, show
            # notes or not — a no-notes episode without it would loop
            # manual.
            self._write_output(entry, needs.meta, needs.body, count=False)
        self.record_outcome(entry, status=Status.WAITING, needs=needs.need, reason=needs.reason)

    def _kept_transcript(self, entry: LedgerEntry, needs: NeedsCapability) -> bool:
        """Land a rerun's re-fetch over its stored transcript rather than park.

        A transcribable unit's fetch parks for its transcription, and the
        park was written over the unit's file before the transcription was
        redone: a rerun traded the transcript for the notes around it, and
        a transcription that then failed — the video or the episode gone,
        the provider down, the audio silent — lost it for good. So the
        re-fetch lands what a fresh share would hold: its own notes and
        meta, composed with the stored transcript and that transcript's
        provenance, counted rewritten or unchanged like any landing. A
        stored file that holds no transcript (a park, or a landing from
        before the unit transcribed) parks as ever.
        """
        if needs.need is not Need.TRANSCRIBE or not entry.rerun:
            return False
        stored = self._stored_output(entry)
        split = None if stored is None else split_transcript(stored.fields, stored.body)
        if stored is None or split is None:
            return False
        # The provenance lands last, where the drain appends it: a park's
        # meta may already hold the key (an empty `via`), and filling it in
        # place renders the frontmatter in another order, so an unchanged
        # re-fetch would count rewritten.
        refetched = {k: v for k, v in needs.meta.items() if k not in TRANSCRIPT_PROVENANCE}
        meta = {**refetched, **transcript_provenance(stored.fields)}
        notes = _park_notes(entry.kind, needs.body)
        path = self._land(entry, meta, _transcript_body(entry.kind, notes, split[1]))
        self._note_did(
            f"kept the stored transcript of {entry.url} under its re-fetched notes "
            f"({needs.reason}) — delete {path} first to transcribe it afresh"
        )
        return True

    def _apply_redetection(self, entry: LedgerEntry, redetect: Redetected) -> None:
        """Re-route a mid-fetch kind discovery through the queue, once per run.

        The corrected unit has the SAME URL and therefore the same hash — a
        child emission would dedupe against the existing entry and vanish.
        The mechanics are a superseding ledger line instead: same hash,
        corrected kind (+format, or the ``media`` job for a page URL whose
        body turned out to be a picture), ``status: queued``,
        ``via: "sniff"`` — last-per-hash means the unit simply BECOMES the
        corrected work and drains through its driver, or the media stage,
        in this same run. Once per run: a second correction of the same
        hash within one run is two drivers re-detecting each other's
        content — park for judgment, never ping-pong. Across runs a unit
        may correct again: the world genuinely changes, and ``via`` is
        provenance history, not a lock.

        The previous kind's output stays on disk until the corrected unit
        lands one of its own (:func:`_drop_superseded_outputs`). Unlinking
        it here would strip an item of the enrichment it already had the
        moment a corrected fetch parked — status back to raw, digest
        orphaned, nothing left to re-derive from.
        """
        if entry.hash in self.redetected_hashes:
            self.record_outcome(
                entry,
                status=Status.MANUAL,
                reason=(
                    f"re-detection loop — {entry.kind.value} and {redetect.kind.value} "
                    "keep re-detecting each other's content; inspect by hand"
                ),
            )
            return
        self.redetected_hashes.add(entry.hash)
        self.record(
            LedgerEntry(
                hash=entry.hash,
                url=entry.url,
                item=self.owner_of(entry),
                kind=redetect.kind,
                format=redetect.format,
                status=Status.QUEUED,
                http_shared=entry.http_shared,
                engine="seed",  # stamped in record
                date=datetime.date.min,
                job=redetect.job,
                via="sniff",
                parent=entry.parent,
                depth=entry.depth,
                rerun=entry.rerun,
            )
        )
        self.queue.append(entry.hash)
        # A stage correction leaves the kind alone, so the stage is what
        # the note has to name — `web → media`, not `web → web`.
        corrected = (
            redetect.job.value
            if redetect.job is not None
            else redetect.kind.value + (f"/{redetect.format.value}" if redetect.format else "")
        )
        self._note_did(f"re-detected: {entry.url} — {entry.kind.value} → {corrected}")

    def _apply_failure(self, entry: LedgerEntry, status: Status, reason: str) -> None:
        """Record a fetch that landed nothing — unless it re-fetched a landing.

        A rerun re-fetches work already done, often months later, and link
        rot is how a page ends: a source gone dead, walled or thin since
        says nothing against the copy on disk, and recording the failure
        would unseat it — the live line no longer naming the file, the item
        reporting a lost source. So a rerun whose own output is stored keeps
        it, and the report says what the re-fetch met. A transient refusal
        still takes its retries first; only giving up comes here. A fresh
        capture holds nothing to keep: its failure is its failure.
        """
        stored = self._stored_output(entry) if entry.rerun else None
        if stored is None:
            self.record_outcome(entry, status=status, reason=reason)
            return
        self._keep_stored(
            entry,
            stored,
            note=lambda path: (
                f"kept the stored copy of {entry.url}: the re-fetch came back "
                f"{status.value} ({reason}) — delete {path} first to let "
                "the failure land if the source is really gone"
            ),
        )

    def _apply_blocked(
        self,
        entry: LedgerEntry,
        reason: str,
        *,
        needs: Need | None = None,
        give_up: Callable[[LedgerEntry, Status, str], None] | None = None,
    ) -> None:
        """One more blocked attempt, or — the last one spent — the unit given up.

        ``give_up`` records the escalation where a manual park is not the
        whole answer: the fetch path hands :meth:`_apply_failure`, where a
        rerun keeps its landing. The acquisition and media stages leave it
        unset, and the escalation closes through :meth:`_close_unheard`: a
        transcribe job's stored file is the park its fetch wrote, a landing
        to keep only for the post an X rerun re-fetched.
        """
        attempts = (entry.attempts or 0) + 1
        if attempts >= MAX_BLOCKED_ATTEMPTS:
            # Escalation appends attempt context to what was found —
            # it never invents a reason.
            escalated = f"still blocked after {attempts} attempts — {reason}"
            if give_up is None:
                self._close_unheard(entry, reason=escalated)
            else:
                give_up(entry, Status.MANUAL, escalated)
            return
        self.record_outcome(
            entry, status=Status.BLOCKED, needs=needs, attempts=attempts, reason=reason
        )

    # -- outputs ---------------------------------------------------------

    def _stored_output(self, entry: LedgerEntry) -> _StoredOutput | None:
        """The unit's own output on disk, as its landing left it, or None.

        The ledger's word first: the unit's latest landing, superseded or
        not, since a requeue leaves the live line without a path. A landing
        can stand under a name other than the unit's own — the earlier
        kind's, while a redetected unit's corrected fetch is under way; a
        description the unit was closed on; one whose own name another
        file holds (:meth:`own_output`) — so no name the engine
        would choose today finds every landing, and the line's own title
        comes with it, which a hand-written file may never state. The path
        is resolved by file name under the owning item's directory: a
        rename moves the directory, and a path recorded before it names the
        dead id.

        With no recorded landing on disk, the deterministic
        ``<kind>-<hash6>.md`` stands in only once it proves itself by the
        unit's URL recorded inside — a neighbour squatting at this name is
        not content any keep protects — and the title comes off the file.
        """
        root = self.ctx.instance.root
        owner = self.owner_of(entry)
        landing = self._recorded_output(entry.hash)
        if landing is not None and landing.path is not None:
            landed = _landed_file(self.ctx.instance, owner, landing.path)
            if landed is not None:
                fields, body = read_enrichment(landed)
                return _StoredOutput(
                    path=str(landed.relative_to(root)),
                    title=landing.title,
                    fields=fields,
                    body=body,
                )
        named = self._output_file(entry)
        if not named.is_file():
            return None
        fields, body = read_enrichment(named)
        if fields.get("url") != entry.url:
            return None
        return _StoredOutput(
            path=str(named.relative_to(root)), title=fields.get("title"), fields=fields, body=body
        )

    def _keep_stored(
        self, entry: LedgerEntry, stored: _StoredOutput, *, note: Callable[[str], str]
    ) -> None:
        """Record the unit done on its stored output — accounted, never new material.

        A line's recorded path is the standard name for that line's kind.
        A copy another kind landed is kept under that kind: a redetected
        rerun whose corrected fetch failed never became the corrected
        kind's landing, so the line records the copy as it landed — kind
        and format restored, path unchanged — and the next rerun
        re-detects afresh. Recorded under the corrected kind instead, the
        copy would need that kind's name, and the name is what tells the
        stub guard which kind wrote it (:meth:`_kept_larger_stored`). Any
        other copy is kept at the unit's own name, moved there first where
        it stands under another (:meth:`own_output`). ``note`` is written
        for the path the copy is kept at.
        """
        root = self.ctx.instance.root
        earlier = self._earlier_kinds_landing(entry, stored)
        if earlier is None:
            stands = root / stored.path
            kept = self.own_output(entry, stands)
            if kept != stands:
                stands.replace(kept)
            path = str(kept.relative_to(root))
        else:
            entry = dataclasses.replace(entry, kind=earlier.kind, format=earlier.format)
            path = stored.path
        self.outcomes.setdefault(self.owner_of(entry), _ItemOutcome()).unchanged += 1
        self._note_did(note(path))
        self.record_outcome(
            entry,
            status=Status.DONE,
            path=path,
            title=stored.title,
            # Dated by the copy's name as it stood: a move to the unit's own
            # name changes no content, so the line keeps its landing's day.
            landed=self._landed_on(entry, stored.path),
        )

    def _earlier_kinds_landing(
        self, entry: LedgerEntry, stored: _StoredOutput
    ) -> LedgerEntry | None:
        """The landing ``stored`` is where another kind than the unit's landed it, else None.

        The line and the name must agree on the kind: the ledger's word
        that the copy is that kind's landing, standing at that kind's name.
        """
        landing = self._recorded_output(entry.hash)
        if landing is None or landing.kind is entry.kind:
            return None
        named = f"{landing.kind.value}-{entry.hash[:6]}.md"
        return landing if PurePosixPath(stored.path).name == named else None

    def own_output(self, entry: LedgerEntry, current: Path) -> Path:
        """Where the unit's output ``current`` belongs: its own name, or where it stands.

        A page unit's output belongs at ``<kind>-<hash6>.md`` under its
        owning item (:meth:`_output_file`), the one name every reader and
        every healing migration looks for. It stays where it stands when it
        is no page output (:func:`_page_output`), when it records another
        unit's URL — that unit's output is not this one's to move — or when
        its own name holds a file not proven the unit's: one recording
        another URL, none, or unreadable is not the engine's to overwrite.
        A copy proven the unit's, by the URL it records or as its recorded
        landing, is superseded by ``current`` and gives way to it.
        """
        target = self._output_file(entry)
        if (
            entry.job is not None
            or current.resolve() == target.resolve()
            or not _page_output(self.ctx.instance, current)
            or self._records_unit(current, entry) is False
        ):
            return current
        if target.exists() and not self._superseded_copy(entry, target):
            return current
        return target

    def _superseded_copy(self, entry: LedgerEntry, file: Path) -> bool:
        """Whether ``file`` is the unit's own copy: its recorded landing, or recording its URL."""
        landing = self._recorded_output(entry.hash)
        if landing is not None and landing.path is not None:
            landed = _landed_file(self.ctx.instance, self.owner_of(entry), landing.path)
            if landed is not None and landed.resolve() == file.resolve():
                return True
        return self._records_unit(file, entry) is True

    def _records_unit(self, file: Path, entry: LedgerEntry) -> bool | None:
        """Whether ``file`` records the unit's URL (:func:`_names_unit`); None where unreadable."""
        try:
            fields, _body = read_enrichment(file)
        except (OSError, UnicodeDecodeError):
            return None
        return _names_unit(fields.get("url"), entry, self.ctx.drivers)

    def _kept_larger_stored(self, entry: LedgerEntry, body: str) -> bool:
        """Keep the stored output when it dwarfs a re-fetched body.

        A live page shrinks a little when it is edited; it does not lose
        half of itself. A re-fetched body under half the stored one is a
        stub standing where the content used to be — a paywall preview, a
        login interstitial, an archive snapshot of either — and writing it
        would trade the article for the stub, reported as new material,
        its title standing in for the article's. If the smaller page really
        is the truth, deleting the stored file first lets the re-fetch land.

        A copy another kind wrote says nothing about size: a URL that now
        serves a PDF where it served a page is re-read, not shrunk, and its
        extraction replaces the page's view however short it is.
        """
        stored = self._stored_output(entry)
        if (
            stored is None
            or _another_kinds_output(stored.path, entry)
            or len(body) * 2 >= len(stored.body)
        ):
            return False
        self._keep_stored(
            entry,
            stored,
            note=lambda path: (
                f"kept the stored body for {entry.url}: the re-fetch returned "
                f"{len(body)} chars against {len(stored.body)} stored — "
                f"delete {path} first if the smaller page is the truth"
            ),
        )
        return True

    def _output_file(self, entry: LedgerEntry) -> Path:
        """The unit's own output, ``enrichment/<owner>/<kind>-<hash6>.md``."""
        return (
            self.ctx.instance.enrichment_dir
            / self.owner_of(entry)
            / f"{entry.kind.value}-{entry.hash[:6]}.md"
        )

    def _land(self, entry: LedgerEntry, meta: dict[str, str | int | None], body: str) -> str:
        """Write the unit's output and record the unit done on it.

        The fetch, a rerun's kept transcript and the transcribe drain all
        land here. Each drops the unit's earlier-kind output on the success
        that replaces it (:func:`_drop_superseded_outputs`) — a unit
        corrected to a transcribable kind lands through the drain, and
        without the drop its item carries two views of one unit forever. A
        write that found its content already stored lands nothing new, and
        its line keeps the day the stored output landed.

        Returns:
            The output's path relative to the instance root.
        """
        path, wrote = self._write_output(entry, meta, body)
        _drop_superseded_outputs(self.ctx.instance, entry, path, drivers=self.ctx.drivers)
        title = meta.get("title")
        self.record_outcome(
            entry,
            status=Status.DONE,
            path=path,
            title=title if isinstance(title, str) else None,
            landed=None if wrote else self._landed_on(entry, path),
        )
        return path

    def _write_output(
        self,
        entry: LedgerEntry,
        meta: dict[str, str | int | None],
        body: str | None,
        *,
        count: bool = True,
    ) -> tuple[str, bool]:
        """Write ``<kind>-<hash6>.md`` deterministically; byte-compare reruns.

        The ``fetched:`` stamp is masked out of the comparison — it changes
        every run by definition, and an unchanged rerun must not rewrite the
        file (nor report the item as changed). ``count=False`` is a park's
        write: it registers no item outcome (a waiting park's partial
        content is not cognitive work yet), only whether it changed what was
        stored in its body, in :attr:`park_writes`.

        Atomic, like every other state write: an interrupted run must not
        leave a half-file behind. A truncated enrichment file is the worst
        of them to lose — its frontmatter carries the thread-completeness
        markers and the re-fetch pointer, and lint's marker scan is the
        only thing that ever opens one.

        The directory is the item the corpus says owns the unit
        (:meth:`owner_of`), never the line's stored string: a renamed
        item's waiting unit drained on the string writes its enrichment
        into ``enrichment/<dead-id>/``, where the item that owes the work
        cannot list it.

        Returns:
            The output's path relative to the instance root, and whether
            this call wrote it — False where the file already held this
            content.
        """
        out = self._output_file(entry)
        owner = out.parent.name
        content = render_enrichment(entry.url, self.ctx.today(), meta, body or "")
        existed = out.exists()
        if not count:
            # A digest is drawn from the body: frontmatter moving under an
            # unchanged body — a park's pointer where a landing's stamp
            # stood — is no new material.
            self.park_writes[entry.hash] = (
                not existed or read_enrichment(out)[1] != (body or "").strip()
            )
        if existed and mask_fetched(out.read_text(encoding="utf-8")) == mask_fetched(content):
            # Nothing to write, but something to account for. Reporting this
            # as no outcome at all had a fetch print "2 units processed,
            # done 2" above "Nothing to report from this run: no new
            # material" — the run contradicting itself over content that
            # was sitting on disk the whole time.
            if count:
                self.outcomes.setdefault(owner, _ItemOutcome()).unchanged += 1
            return str(out.relative_to(self.ctx.instance.root)), False
        out.parent.mkdir(parents=True, exist_ok=True)
        atomic.write_text(out, content)
        # Counted AFTER the write lands: the mkdir and the write can both
        # raise (a file squatting where the directory belongs), the unit
        # then ledgers `error` — and an outcome registered first had the
        # report claiming a new enrichment file while listing the same
        # item under Needs writing up, with nothing on disk to write up.
        if count:
            # Rewritten only over an output the unit landed: the file a
            # park wrote holds the notes a transcript was still owed, so a
            # post parked for its video and transcribed — in this run or a
            # later one — lands its first enrichment file, not a rewrite.
            rewrote = existed and self._recorded_output(entry.hash) is not None
            for outcome in self._owed(entry, owner):
                if rewrote:
                    outcome.changed += 1
                else:
                    outcome.new += 1
        return str(out.relative_to(self.ctx.instance.root)), True

    # -- extraction assets ----------------------------------------

    def _write_assets(self, entry: LedgerEntry, assets: list) -> None:
        """Write embedded assets under the media caps, ledgered ``job: asset``.

        Deterministic names (``<hash6>-asset-<n>.<ext>``) make reruns
        overwrite, never duplicate; the tight caps (4 files per item, 10MB
        per file) count the same on-disk files as the media stage's
        downloads — which for the pooled kinds run under the pooled bound
        instead. Assets themselves are never pooled: they are bytes a
        document embeds, not the post itself.

        ``entry`` is the ``done`` line :meth:`_apply_done` just recorded,
        so its ``item`` is already the owning one — as it is for every
        other write this success fans out to.
        """
        owner = entry.item
        for index, asset in enumerate(assets):
            name = f"{entry.hash[:6]}-asset-{index}.{asset.suggested_ext}"
            out = self.ctx.instance.enrichment_dir / owner / name
            rel = f"enrichment/{owner}/{name}"
            if len(asset.data) > MEDIA_MAX_BYTES:
                self._asset_outcome(
                    entry, rel, status=Status.SKIPPED, reason="asset exceeds 10MB ceiling"
                )
                continue
            if not out.exists() and self._media_file_count(owner) >= MEDIA_MAX_FILES:
                self._asset_outcome(
                    entry,
                    rel,
                    status=Status.SKIPPED,
                    reason=f"media cap ({MEDIA_MAX_FILES} files) reached",
                )
                continue
            changed = not out.exists() or out.read_bytes() != asset.data
            out.parent.mkdir(parents=True, exist_ok=True)
            atomic.write_bytes(out, asset.data)
            if changed:
                self.outcomes.setdefault(owner, _ItemOutcome()).media += 1
            self._asset_outcome(entry, rel, status=Status.DONE, path=rel)

    def _asset_outcome(
        self,
        parent: LedgerEntry,
        rel: str,
        *,
        status: Status,
        path: str | None = None,
        reason: str | None = None,
    ) -> None:
        unit_hash = work_hash(rel)
        existing = self.entries.get(unit_hash)
        if existing is not None and existing.status is status and existing.path == path:
            return  # a rerun's unchanged asset line adds nothing to the audit trail
        self.record(
            LedgerEntry(
                hash=unit_hash,
                url=rel,  # embedded assets have no URL — the repo path is the identity
                item=parent.item,
                kind=parent.kind,
                status=status,
                engine="seed",  # stamped in record
                date=datetime.date.min,
                job=Job.ASSET,
                parent=parent.hash,
                depth=(parent.depth or 0) + 1,
                path=path,
                reason=reason,
            ),
            count=True,
        )

    def _media_file_count(self, item_id: str) -> int:
        """Media-family files for the item — downloads and extraction assets."""
        item_dir = self.ctx.instance.enrichment_dir / item_id
        if not item_dir.is_dir():
            return 0
        return sum(1 for path in item_dir.iterdir() if is_media_file(path))

    # -- media stage ------------------------------------------------

    def _media_stage(self, parent: LedgerEntry, urls: list[str]) -> None:
        for url in urls:
            refusal = _unfetchable_media(url)
            if refusal is not None:
                self._park_unfetchable_media(parent, url, refusal)
                continue
            unit_hash = work_hash(url)
            existing = self.entries.get(unit_hash)
            if existing is not None:
                continue  # done/parked already, or queued for a later pass
            child = LedgerEntry(
                hash=unit_hash,
                url=url,  # media URLs are fetched verbatim — no canonicalization,
                # signed query params ARE the resource
                item=parent.item,
                kind=parent.kind,
                status=Status.QUEUED,
                engine="seed",
                date=datetime.date.min,
                job=Job.MEDIA,
                parent=parent.hash,
                depth=(parent.depth or 0) + 1,
            )
            # The birth line lands BEFORE the download (entries exist from
            # birth) — a crash mid-download leaves a queued media entry
            # the next run's redrain path picks up. The download itself goes
            # through _process, so a failure of any class is charged to the
            # media unit rather than to the page that pointed at it.
            self.record(child)
            self._process(self.entries[unit_hash])

    def _park_unfetchable_media(self, parent: LedgerEntry, url: str, why: str) -> None:
        """Park a media URL nothing could fetch — as its own unit, manual.

        The bad-seed pattern, one layer in: garbage never enters the queue,
        and the refusal is charged to the media unit, never to the page
        whose markup merely named it. Keyed on the raw URL like every other
        media line, so ``enrich mark`` can heal it.
        """
        if not url or "\n" in url or "\r" in url:
            # A multi-line value cannot be a ledger identity at all (the
            # schema is single-line) — the report is the only place it fits.
            self.notes.append(
                f"item {parent.item}: a media URL found on {parent.url} spans "
                "multiple lines and was dropped — it cannot become a work unit"
            )
            return
        unit_hash = work_hash(url)
        if unit_hash in self.entries:
            return
        self.record(
            LedgerEntry(
                hash=unit_hash,
                url=url,
                item=parent.item,
                kind=parent.kind,
                status=Status.MANUAL,
                engine="seed",  # stamped in record
                date=datetime.date.min,
                job=Job.MEDIA,
                parent=parent.hash,
                depth=(parent.depth or 0) + 1,
                reason=f"unfetchable media URL — {why}",
            ),
            count=True,
        )

    def _download_media(self, entry: LedgerEntry) -> None:
        # Cap and oversize skips below land in the report's unit counts —
        # deliberately: they are unit outcomes, unlike the re-entry cap
        # fires, which never surface.
        owner = self.owner_of(entry)
        # One ledger walk serves the slot and the duplicate check alike:
        # nothing between the two records a line.
        siblings = self._sibling_downloads(entry, owner)
        slot = self._media_slot(entry, owner, siblings)
        if slot is None:
            # Capacity checked BEFORE any fetch — no bandwidth spent on a
            # file the cap would refuse. Downloads are synchronous, so
            # the slot stays free until the write below.
            self.record_outcome(
                entry,
                status=Status.SKIPPED,
                reason=f"media cap ({media_cap(entry.kind)} files) reached",
            )
            return
        if self._media_oversize_by_head(entry.url):
            self.record_outcome(
                entry,
                status=Status.SKIPPED,
                reason="media exceeds 10MB ceiling (declared Content-Length)",
            )
            return
        outcome = fetch_classified(self.ctx.transport, entry.url, limit=MEDIA_MAX_BYTES)
        if isinstance(outcome, FetchFailure):
            failure = outcome.classification
            self._media_failure(entry, failure.status, failure.reason)
            return
        response = outcome
        if len(response.body) > MEDIA_MAX_BYTES:
            # Backstop for servers that lie about (or omit) Content-Length.
            # The ceiling rides the fetch, so the transport stopped reading
            # one byte past it — the over-ceiling body was never held whole.
            self.record_outcome(entry, status=Status.SKIPPED, reason="media exceeds 10MB ceiling")
            return
        if not response.body:
            # No image or video is zero bytes, and a 200 carrying nothing
            # says nothing about the MEDIA — the Instagram embed proxies
            # answer an out-of-range index with exactly this shape — so it
            # earns the retries a flaky server gets, never a done ledger
            # line over an empty file.
            self._media_failure(entry, Status.BLOCKED, "media URL returned an empty response body")
            return
        ext = sniff_media_ext(response.body)
        if ext is None:
            document = sniff_document(response.body)
            if document is not None:
                # A page under a media URL is a 200 that answered the wrong
                # question — a site's catch-all route serving its own shell,
                # or an API error body. Blocked, not manual: a bot wall
                # clears by a later try, and a permanent catch-all escalates
                # to manual after the attempts run out.
                self._media_failure(
                    entry, Status.BLOCKED, f"media URL answered with {document}, not media bytes"
                )
                return
            ext = ext_of(entry.url, default="jpg")
        duplicate = self._held_by_a_sibling(owner, siblings, response.body)
        if duplicate is None:
            self._land_download(entry, owner, f"media-{slot}.{ext}", response.body)
        else:
            self._close_duplicate(
                entry, self._own_download(entry, owner, slot), duplicate, response.body
            )

    def _land_download(self, entry: LedgerEntry, owner: str, name: str, body: bytes) -> None:
        out = self.ctx.instance.enrichment_dir / owner / name
        out.parent.mkdir(parents=True, exist_ok=True)
        atomic.write_bytes(out, body)
        self._clear_media_slot(out)
        path = str(out.relative_to(self.ctx.instance.root))
        # A page unit corrected to media work lands here, not through the
        # page write, and its earlier view — a page enrichment, or a hand
        # heal of the URL under its old kind — leaves on the same rule.
        _drop_superseded_outputs(self.ctx.instance, entry, path, drivers=self.ctx.drivers)
        for outcome in self._owed(entry, owner):
            outcome.media += 1
        self.record_outcome(entry, status=Status.DONE, path=path)

    def _held_by_a_sibling(
        self, owner: str, siblings: Mapping[str, int], body: bytes
    ) -> str | None:
        """The name of a download another unit of the item landed holding exactly ``body``.

        A media URL is its identity, verbatim, so a page re-read after its
        CDN re-signed or moved an image emits a URL no line has seen, and
        the same bytes would land again in the next slot, owing a second
        description of one picture. Only the item's other units' downloads
        are compared (:meth:`_sibling_downloads`): the unit's own file is
        its own slot's to settle (:meth:`_close_duplicate`), and a file no
        path names is nobody's. A sibling is read only where its size
        already matches.
        """
        item_dir = self.ctx.instance.enrichment_dir / owner
        for name in siblings:
            held = item_dir / name
            if (
                is_media_file(held)
                and held.stat().st_size == len(body)
                and held.read_bytes() == body
            ):
                return name
        return None

    def _close_duplicate(
        self, entry: LedgerEntry, own: Path | None, duplicate: str, body: bytes
    ) -> None:
        """Store nothing: the item already holds ``body`` as ``duplicate``.

        A unit with no file of its own closes ``skipped``, taking no slot and
        owing no description. A unit re-downloaded into its own slot keeps
        the file it landed there before (``own``), whatever its bytes.
        """
        # A landed file stays, with every description written of it. Given up
        # for the sibling holding the same bytes, the first-landed original
        # left and its reading with it, a reading in the pre-verb format was
        # orphaned naming a deleted file, and a sibling re-downloaded in the
        # same run could overwrite the one file left holding the picture.
        # Duplicates already stored are the owner's to settle.
        if own is not None:
            self._keep_own_download(entry, own, duplicate, same=own.read_bytes() == body)
            return
        self.record_outcome(entry, status=Status.SKIPPED, reason=duplicate_media_reason(duplicate))

    def _own_download(self, entry: LedgerEntry, owner: str, slot: int) -> Path | None:
        """The file the unit landed in the slot it downloads into, where it still stands."""
        recorded = self._output_path(entry.hash)
        if recorded is None or _download_slot(recorded) != slot:
            return None
        held = self.ctx.instance.enrichment_dir / owner / PurePosixPath(recorded).name
        return held if is_media_file(held) else None

    def _keep_own_download(
        self, entry: LedgerEntry, own: Path, duplicate: str, *, same: bool
    ) -> None:
        path = str(own.relative_to(self.ctx.instance.root))
        self.outcomes.setdefault(own.parent.name, _ItemOutcome()).unchanged += 1
        if same:
            self._note_did(
                f"kept {path} for {entry.url}: it holds the same bytes as {duplicate}, so the "
                "item stores one picture twice"
            )
        else:
            self._note_did(
                f"kept {path} for {entry.url}: the URL now serves the bytes of {duplicate}, "
                f"which the item already holds — delete {path} first if the new picture is "
                "the truth"
            )
        # Nothing landed: the file stands as it did, so the line keeps its
        # landing's day and the item reads no newer than its digest.
        self.record_outcome(
            entry, status=Status.DONE, path=path, landed=self._landed_on(entry, path)
        )

    def _clear_media_slot(self, out: Path) -> None:
        """Drop whatever else stands in this slot beside the file just written.

        The slot names the file and the bytes name its extension, so a
        re-download whose format changed (a CDN that answered JPEG last run
        and PNG this one) writes ``media-0.png`` where ``media-0.jpg``
        stands. Reruns overwrite, never duplicate — and two files in one
        slot would spend the item's media cap twice over. Nothing swept can
        be another unit's file: the slot is one no other unit's recorded
        path names (:meth:`_slot_for`).

        Swept AFTER the write, so a failed replacement leaves the standing
        file whole; the unit is then unfinished and the next run's redrain
        sweeps what it left. ``media-<n>.md`` is never touched: it is the
        session's description of the capture, not a file in the slot.

        An interrupted download's temp is named explicitly, not through
        :func:`is_media_file`: every other reader has to skip a temp — half
        a file is not media — and this sweep is the one place they are
        cleared instead.
        """
        for path in out.parent.glob(f"{out.stem}.*"):
            if path == out or not path.is_file():
                continue
            if is_media_file(path) or path.suffix == atomic.TEMP_SUFFIX:
                path.unlink()

    def _media_oversize_by_head(self, url: str) -> bool:
        """One HEAD before the GET: refuse a declared-oversize body unfetched."""
        try:
            probe = self.ctx.transport(url, method="HEAD")
        except OSError:
            return False  # inconclusive — the GET will surface the truth
        return probe.ok and (probe.content_length or 0) > MEDIA_MAX_BYTES

    def _media_failure(self, entry: LedgerEntry, status: Status, reason: str) -> None:
        match status:
            case Status.BLOCKED:
                # The entry IS the prior line — a birth line carries no
                # attempts, a redrained one carries what it has earned.
                self._apply_blocked(entry, reason)
            case Status.MANUAL | Status.DEAD:
                self.record_outcome(entry, status=status, reason=reason)
            case _:
                # The classifier returns blocked/manual/dead only — anything
                # else is an engine bug, not a quiet default.
                raise RuntimeError(f"classifier returned unexpected status {status!r}")

    def _media_slot(
        self, entry: LedgerEntry, owner: str, siblings: Mapping[str, int]
    ) -> int | None:
        """This unit's media slot — the index its file is named by — or None at the cap.

        A slot belongs to the unit whose recorded output names it
        (:meth:`_slot_for`), never to a position in the ledger: a bare image
        URL re-detected into the media stage kept the position it was
        admitted at, ahead of a page's media emitted after it, so both
        counted to one slot and the second download swept the first one's
        landed file away as its own.

        The slot NAMES the file; it never decides the cap. The cap counts
        media-family files that exist — the kind's bound (:func:`media_cap`),
        over files shared with extraction assets, whichever route wrote
        them — so a unit's parked, dead or skipped siblings spend nothing.
        Counting positions instead recorded a terminal "media cap reached"
        on units no file had displaced, losing them permanently under a
        false reason. The unit's own slot, where a file already stands, is
        overwritten in place and likewise spends nothing new.
        """
        item_dir = self.ctx.instance.enrichment_dir / owner
        slot = self._slot_for(entry, item_dir, set(siblings.values()))
        if _slot_held(item_dir, slot):
            return slot
        if self._media_file_count(owner) >= media_cap(entry.kind):
            return None
        return slot

    def _slot_for(self, entry: LedgerEntry, item_dir: Path, claimed: set[int]) -> int:
        """The slot the unit's own recorded path names, else the lowest nobody holds.

        ``claimed`` is the slots the item's other units name through their
        recorded paths (:meth:`_sibling_downloads`).

        Its own is read off its latest line that recorded an output,
        superseded or not, so a unit re-queued since it landed re-downloads
        over its file rather than beside it. It gives that slot up only
        where a sibling's path names it too, which only damage leaves.

        A unit with no slot of its own passes over every slot a sibling's
        path names and every slot a media file stands in: a file no path
        names is nobody's to take over, because nothing says whose it is —
        so a download a crash kept from its outcome line lands beside the
        orphan it left, never over it.
        """
        own = _download_slot(self._output_path(entry.hash))
        if own is not None and own not in claimed:
            return own
        return next(
            slot
            for slot in itertools.count()
            if slot not in claimed and not _slot_held(item_dir, slot)
        )

    def _sibling_downloads(self, entry: LedgerEntry, owner: str) -> dict[str, int]:
        """The downloads the item's other units hold, by file name, each with its slot.

        The item is the owning one on both sides (:meth:`owner_of`): the slot
        names a file in ``enrichment/<owner>/``, and a unit that landed
        before a rename recorded its path under the dead id, while the file
        moved with the directory under the same name.

        A unit closed without content — dead, or skipped — holds nothing,
        whatever landing an earlier line of it recorded: ``compact`` drops
        that line for such a unit, so counting it would make a slot's owner
        depend on when the ledger was last compacted. A file of one that
        still stands is a file no path names: no download lands over it, and
        none is compared with it.
        """
        downloads: dict[str, int] = {}
        for other in self.entries.values():
            if other.hash == entry.hash or other.status in _TERMINAL_NO_CONTENT:
                continue
            recorded = self._output_path(other.hash)
            slot = _download_slot(recorded)
            if recorded is not None and slot is not None and self.owner_of(other) == owner:
                downloads[PurePosixPath(recorded).name] = slot
        return downloads

    def _output_path(self, unit_hash: str) -> str | None:
        """The unit's latest recorded output path, superseded or not."""
        output = self._recorded_output(unit_hash)
        return None if output is None else output.path

    def _recorded_output(self, unit_hash: str) -> LedgerEntry | None:
        """The unit's latest line that recorded an output, superseded or not."""
        return self._landings().get(unit_hash)

    def _landed_on(self, entry: LedgerEntry, path: str) -> datetime.date | None:
        """The day the unit's output at ``path`` landed, where its landing line says.

        The unit's recorded landing dates only the file it names, matched
        by name as :func:`_landed_file` resolves one across a rename. A
        landing naming another file — a heal's, an earlier kind's — dates
        nothing here, and neither does no landing at all: the line then
        takes today, since a needless re-digest costs less than a lost one.
        """
        landing = self._recorded_output(entry.hash)
        if landing is None or landing.path is None:
            return None
        same_file = PurePosixPath(landing.path).name == PurePosixPath(path).name
        return landing.date if same_file else None

    def _landings(self) -> dict[str, LedgerEntry]:
        """Every unit's latest line that recorded an output, superseded or not."""
        if self._outputs is None:
            self._outputs = ledger.latest_outputs(self.ctx.instance.ledger_path)
        return self._outputs

    def owed(self) -> set[str]:
        """The units still owed work (:func:`_owed_units`), off this run's maps."""
        return _owed_units(self.ctx.instance, self.entries, self.owners, self._landings())

    def fetched_count(self, item_id: str) -> int:
        """Fetched-page entries the item owns — what the 12-URL cap bounds.

        Media downloads, extraction-asset byte-writes, and cap-skip marker
        lines don't count: none of them is a fetched page, and a document
        rich in embedded images must not spend the item's URL budget.

        Which entries are the item's is the corpus's answer
        (:meth:`owner_of`, off the owner map the drain already holds) —
        counting the stored string finds nothing under a renamed item's
        live id, ever, so its budget restarted from zero at every rename
        and the cap never fired, which also silences the drift reading a
        cap fire feeds the health check.

        The answer is a maintained count, not a recount: one pass over the
        entries builds the per-item table, `record` — the one door entries
        change through — keeps it current per write, and re-resolving
        ownership drops it (the attribution the counts key on has a new
        answer). At every read it equals the full recount by the rule
        above.
        """
        if self._fetched_counts is None:
            counts: dict[str, int] = {}
            for entry in self.entries.values():
                if _spends_url_budget(entry):
                    owner = self.owner_of(entry)
                    counts[owner] = counts.get(owner, 0) + 1
            self._fetched_counts = counts
        return self._fetched_counts.get(item_id, 0)

    # -- recording -------------------------------------------------------

    def record(
        self, entry: LedgerEntry, *, count: bool = False, landed: datetime.date | None = None
    ) -> LedgerEntry:
        stamped = ledger.stamp(
            entry,
            today=self.ctx.today,
            now=self.ctx.now,
            engine_version=self.ctx.engine_version,
            landed=landed,
        )
        self._appender.append(stamped)
        self._count_write(stamped)
        self.entries[stamped.hash] = stamped
        self.written[stamped.hash] = stamped
        if stamped.path is not None and self._outputs is not None:
            self._outputs[stamped.hash] = stamped
        if count:
            self.counted[stamped.hash] = stamped.status
            self.touched.add(stamped.item)
            # The parked section claims what survives the session: a unit
            # parked earlier in THIS run and then drained past it (a
            # transcribe park re-queued under an active provider) must
            # leave the section with the state it no longer has, and one
            # parked again takes a single row, the latest.
            self.parked = [row for row in self.parked if row["url"] != stamped.url]
        if count and stamped.status in PARKED:
            self.parked.append(_parked_row(stamped, stamped.item, self.ctx))
        return stamped

    def _count_write(self, stamped: LedgerEntry) -> None:
        """Keep the fetched counts equal to a recount across one write.

        Called before ``self.entries`` takes the new line, while the line it
        supersedes is still readable: the superseded line leaves the count
        it was in, the new one enters the count its owner and status say —
        which is how a skip landing on a queued unit gives the budget back,
        exactly as a recount would.
        """
        if self._fetched_counts is None:
            return
        previous = self.entries.get(stamped.hash)
        if previous is not None and _spends_url_budget(previous):
            self._fetched_counts[self.owner_of(previous)] -= 1
        if _spends_url_budget(stamped):
            owner = self.owner_of(stamped)
            self._fetched_counts[owner] = self._fetched_counts.get(owner, 0) + 1

    def record_outcome(  # noqa: PLR0913 — one keyword per ledger schema slot, all optional
        self,
        entry: LedgerEntry,
        *,
        status: Status,
        needs: Need | None = None,
        attempts: int | None = None,
        path: str | None = None,
        title: str | None = None,
        error: str | None = None,
        reason: str | None = None,
        landed: datetime.date | None = None,
    ) -> None:
        """Write the outcome for a drained entry, provenance carried forward.

        Everything but the attribution is carried from the drained line;
        the attribution is asked of the corpus (:meth:`owner_of`), so a
        renamed item's work is recorded against the item that owes it
        rather than against the id the line was written under. ``landed``
        dates a line that re-records a stored output (:func:`ledger.stamp`).
        """
        self.record(
            LedgerEntry(
                hash=entry.hash,
                url=entry.url,
                item=self.owner_of(entry),
                kind=entry.kind,
                format=entry.format,
                status=status,
                needs=needs,
                attempts=attempts,
                http_shared=entry.http_shared,
                engine="seed",  # stamped in _record
                date=datetime.date.min,
                job=entry.job,
                via=entry.via,
                parent=entry.parent,
                depth=entry.depth,
                rerun=entry.rerun,
                path=path,
                title=title,
                error=error,
                reason=reason,
            ),
            count=True,
            landed=landed,
        )

    # -- item frontmatter (derived from disk, written by corpus.py) ------

    def _refresh_items(self) -> None:
        """Reconcile EVERY item — enrichment also lands outside the drain.

        Media descriptions and cognitive heals are session-written files the
        drain never touched; a full sweep converges them all, and the
        write-only-on-change rule keeps untouched items untouched.
        """
        self.resolve_owners()  # this run's children exist now, and want owners
        owed = self.owed()
        for item_id, path in self.item_paths.items():
            detail = refresh_item_frontmatter(
                self.ctx.instance,
                item_id,
                path,
                entries=self.entries,
                owners=self.owners,
                owed=owed,
            )
            if detail is not None:
                self._note_broken(
                    {
                        "path": f"enrichment/{item_id}",
                        "why": f"a file here cannot be listed in the item's frontmatter ({detail})"
                        " — rename it",
                    },
                    f"item {item_id}: an enrichment file cannot be listed in "
                    f"frontmatter ({detail}) — rename it, then any verb refreshes "
                    "the listing",
                )

    # -- report ----------------------------------------------------------

    def derive_no_source_items(self) -> None:
        """List the items the unit-driven report cannot see, or misstates.

        Two families, one owed job. A no-source capture seeded nothing, so
        it never appears among the drained units; an item whose every unit
        closed without content has units that all appear, but only as a
        count that says nothing about what the item still owes. Both owe
        description + digest from the owner's note, and both are named on
        the report until the digest lands.

        A capture with no URLs and no document media seeds nothing, so it
        never appears among the drained units — yet its description and
        digest are exactly the session's work. Derived on demand, never
        seeded (a fact that shows, not work to queue): a raw item with zero
        ledger units and no digest is cognitive work until digested.

        "Has no units" is the corpus's question too: an item sharing its
        one URL with another lost the seeding dedupe, so the only line for
        its work names the other item — and calling it source-less says
        the opposite of what its frontmatter says.
        """
        sourced = {item_id for items in self.owners.values() for item_id in items}
        live = set(self.item_status)
        # Digest coverage is filename-resolved (:func:`digested_items`): a
        # renamed item's digest sits under the old id, and asking for the
        # live id's file re-listed the item as owing work it recorded.
        digested = digested_items(self.ctx.instance, live)
        self.no_source_items = [
            item_id
            for item_id, status in sorted(self.item_status.items())
            if status == "raw" and item_id not in sourced and item_id not in digested
        ]
        # The closed-without-content sibling: every unit landed `dead` or
        # was deliberately ruled out, so the engine owes nothing further
        # and no enrichment exists — the owed work is the same description
        # + digest, from the owner's note. Same shared readings as the
        # digest backstop (:func:`_terminal_no_content_items`,
        # :func:`_page_lost_since_digest`): it drops off once its digest is
        # recorded, or, where a rerun took its page away, once a digest
        # pass is recorded on or after that day.
        page_lost = _page_lost_since_digest(
            self.ctx.instance, self.entries, self.owners, _digested_on(self.ctx.instance, live)
        )
        self.closed_unenriched_items = [
            item_id
            for item_id in _terminal_no_content_items(self.entries, self.owners, live)
            if item_id not in digested or item_id in page_lost
        ]
        # An item that lost a page and still holds another is owed the same
        # new digest, which only the backstop named: the report named a
        # co-owner the shared page closed out and never the item it left.
        # One still owing a unit is raw, which the ingest procedure forbids
        # digesting, so like the backstop it waits for that unit.
        owed = self.owed()
        owing = {
            item_id
            for entry in self.entries.values()
            if entry.hash in owed
            for item_id in self.owners.get(entry.hash, (entry.item,))
        }
        closed = set(self.closed_unenriched_items)
        self.page_lost_items = sorted((page_lost & live) - closed - owing)

    def derive_undescribed_items(self) -> None:
        """List the items carrying media no session has described.

        Derived every run and never seeded, like the listings above, but
        owed by every item rather than by an unfinished one: a description
        is a file only a reader writes, so the item is named run after run
        until it lands — enriched, digested and long past the unit-driven
        report included. That state is exactly where undescribed media
        was invisible, since an item whose units have all landed leaves
        the report entirely.
        """
        self.undescribed_items = []
        for item_id, media in sorted(self.stated_media.items()):
            row = undescribed_media(self.ctx.instance, item_id, media)
            if row is not None:
                self.undescribed_items.append(row)

    def report_payload(self) -> RunPayload:
        reasons = {
            item_id: outcome.reason()
            for item_id, outcome in self.outcomes.items()
            if outcome.reason()
        }
        for item_id in self.page_lost_items:
            reasons[item_id] = "; ".join(filter(None, (reasons.get(item_id), _PAGE_LOST)))
        items: list[WriteupItem] = [
            {"id": item_id, "reason": reason} for item_id, reason in sorted(reasons.items())
        ]
        items += [
            {"id": item_id, "reason": "no-source item — awaiting description + digest"}
            for item_id in self.no_source_items
        ]
        items += [
            {
                "id": item_id,
                "reason": (
                    "every source dead or ruled out — awaiting description + digest from the note"
                ),
            }
            for item_id in self.closed_unenriched_items
        ]
        payload: RunPayload = {
            "counts": dict(Counter(self.counted.values())),
            "items": items,
            "parked": self.parked,
        }
        unchanged: list[UnchangedItem] = [
            {"id": item_id, "count": outcome.unchanged}
            for item_id, outcome in sorted(self.outcomes.items())
            if outcome.unchanged
        ]
        if unchanged:
            payload["unchanged"] = unchanged
        incomplete = self._incomplete_items()
        if incomplete:
            payload["incomplete"] = incomplete
        cognitive = self._cognitive_jobs()
        if cognitive:
            payload["cognitive"] = cognitive
        if self.undescribed_items:
            payload["undescribed_media"] = list(self.undescribed_items)
        if self.notes:
            payload["notes"] = list(self.notes)
        return payload

    def _incomplete_items(self) -> list[IncompleteItem]:
        """Why each touched item is still raw — the shape of what is missing.

        An item is one unit of knowledge, and none of it advances to digest
        or wiki until every part has landed. The report states that shape
        per item so a session never has to infer completeness by reading a
        list of units.

        Cap-fire markers are not units: a fetch batch that overran a bound
        recorded refused work, and refused work never landed. Counted as
        landed they inflate both halves of the shape — "15 of 16 units
        landed" for an item that admitted twelve.

        Which units are the item's is the corpus's answer, not the stored
        string's, and which of them are still owed is :func:`_owed_units`'s,
        so the shape here and the ``raw`` its frontmatter derives are read
        off the same two answers.
        """
        rows: list[IncompleteItem] = []
        owed = self.owed()
        for item_id in sorted(self.touched):
            units = [
                entry
                for entry in self.entries.values()
                if item_id in self.owners.get(entry.hash, ()) and not _is_cap_refusal(entry)
            ]
            outstanding = [entry for entry in units if entry.hash in owed]
            if not outstanding:
                continue
            groups = Counter((entry.status, entry.needs) for entry in outstanding)
            rows.append(
                {
                    "item": item_id,
                    "landed": len(units) - len(outstanding),
                    "total": len(units),
                    "outstanding": [
                        _outstanding_units(status, needs, count)
                        for (status, needs), count in groups.items()
                    ],
                }
            )
        return rows

    def _cognitive_jobs(self) -> list[CognitiveJob]:
        """Waiting jobs that resolve to the cognitive floor.

        Listed on the report for the session — never drained by the run.
        A waiting transcribe job is NOT one of these: transcription has no
        cognitive floor, it waits for a mechanical provider.

        The item named is the corpus's owner (:meth:`owner_of`), like every
        other surface: the row is the manual-work pointer, and a renamed
        item's stored string sends the session into ``enrichment/<dead-id>/``
        while ``enrich status`` names the live one.
        """
        return [
            {"item": self.owner_of(entry), "url": entry.url, "need": entry.needs}
            for entry in self.entries.values()
            if entry.status is Status.WAITING
            and entry.needs is not None
            and is_cognitive_park(entry, self.ctx)
        ]


def _outstanding_units(status: Status, needs: Need | None, count: int) -> OutstandingUnits:
    if needs is None:
        return {"status": status, "count": count}
    return {"status": status, "needs": needs, "count": count}


def _utc_minute(instant: datetime.datetime) -> str:
    """``instant`` as a report names it: UTC, rounded up to the minute.

    Up, because the reports name the instant something happens after: a
    unit due at 04:34:50 is still refused at 04:34:20.
    """
    utc = instant.astimezone(datetime.UTC)
    minute = utc.replace(second=0, microsecond=0)
    if minute < utc:
        minute += datetime.timedelta(minutes=1)
    return f"{minute:%Y-%m-%d %H:%M} UTC"


def _triage(
    scope: Iterable[LedgerEntry], ctx: RunContext, now: datetime.datetime
) -> tuple[list[LedgerEntry], list[datetime.datetime]]:
    """What a drain takes from ``scope`` at ``now``, and when each unit its backoff holds falls due.

    One reading of the clock decides both: read twice, a unit falling due
    between the readings was named as held and queued as well.
    """
    drainable: list[LedgerEntry] = []
    held: list[datetime.datetime] = []
    for entry in scope:
        next_try = _held_until(entry, ctx.config, now)
        if next_try is not None:
            held.append(next_try)
        elif is_drainable(entry, ctx, now=now):
            drainable.append(entry)
    return drainable, held


def _backoff_note(held: Sequence[datetime.datetime]) -> str | None:
    """The note naming the blocked units a drain passes over, by when each falls due.

    No run touches a held unit until it falls due, so neither the report's
    counts nor its parked rows name it, and a run that processed nothing
    would otherwise say nothing about work it is still owed.
    """
    if not held:
        return None
    earliest = _utc_minute(min(held))
    if len(held) == 1:
        return f"1 blocked unit waits out its backoff — it falls due {earliest}"
    return f"{len(held)} blocked units wait out their backoff — the next falls due {earliest}"


def _parked_row(entry: LedgerEntry, item_id: str, ctx: RunContext) -> ParkedUnit:
    """One parked entry as both report surfaces read it.

    The run report says what THIS run parked and the standing view says
    what is parked now; they are the same shape read at two moments, so
    they are built here once.

    ``drainable`` is the builder's answer for a waiting row: whether the
    capability it waits on has an active provider right now. The renderer
    cannot ask (payloads are self-contained), and without the fact it
    captioned every waiting row "retries when a provider appears" — sending
    a reader hunting for a missing provider the same report listed as
    active.

    ``cognitive`` is the other half of that answer, and the two are
    exclusive: the row is not drainable because the capability resolves to
    the cognitive floor for THIS unit's format. No provider will ever
    appear for it, so the retry caption was false in the other direction —
    the reader is the provider, and the row belongs with the work only
    they can move. Transcription has no floor, so a waiting transcribe row
    is neither and keeps the retry caption, which is true of it alone.

    Built here, with the config in hand, is also where a resting media
    unit is told apart: under ``media_fetch: none`` the drain defers every
    media job, so a parked one waits on the owner flipping the config, not
    on any retry the engine will make. The renderer cannot ask the config
    (payloads are self-contained), so the row itself carries the
    classification — marked ``resting``, reason naming what unblocks it,
    and no attempt count, because "attempt n of m" is retry framing for
    retries that are switched off. ``manual`` media rows keep their own
    stated reason: they wait on the owner either way, and turning media
    back on resumes nothing for them.

    A blocked row its backoff still holds carries ``next_try``, when its
    next try falls due, in UTC rounded up to the minute — which the
    renderer cannot work out either: "attempt 4 of 8" alone, under the
    engine's retries, said the next run takes it while every run until
    then passes it by.
    """
    if is_resting(entry, ctx.config):
        return {
            "item": item_id,
            "url": entry.url,
            "status": entry.status,
            "reason": "media_fetch is `none` — stays parked until it is turned back on",
            "resting": True,
        }
    row: ParkedUnit = {
        "item": item_id,
        "url": entry.url,
        "status": entry.status,
        "reason": entry.reason
        or entry.error
        or (f"waiting on {entry.needs}" if entry.needs else "no reason recorded"),
    }
    if entry.needs is not None:
        row["need"] = entry.needs
    if entry.attempts is not None:
        # The report splits parked entries by who owns the next action, and
        # for a blocked one the answer is "the engine, this many more
        # times" — which only the cap makes readable.
        row["attempts"] = entry.attempts
        row["attempt_cap"] = MAX_BLOCKED_ATTEMPTS
        next_try = _held_until(entry, ctx.config, ctx.now())
        if next_try is not None:
            row["next_try"] = _utc_minute(next_try)
    if entry.status is Status.WAITING:
        if is_drainable(entry, ctx):
            row["drainable"] = True
        elif is_cognitive_park(entry, ctx):
            row["cognitive"] = True
    return row


def _transcript_body(kind: Kind, notes: str, transcript: str) -> str:
    """A transcribable unit's body: the transcript composed onto its notes, per kind.

    Total over the transcribable kinds, mirroring _acquire_audio — a kind
    added to acquisition alone must fail loudly here, never silently take
    the podcast body.
    """
    match kind:
        case Kind.YOUTUBE:
            return youtube_body(notes, transcript)
        case Kind.PODCAST:
            return podcast_body(notes, transcript)
        case Kind.INSTAGRAM | Kind.X:
            return post_body(notes, transcript)
        case _:
            raise RuntimeError(
                f"no transcript body for kind '{kind}' — _acquire_audio "
                "and the body dispatch must cover the same kinds"
            )


def _park_notes(kind: Kind, body: str | None) -> str:
    """The notes a transcribe park's body carries, as :func:`_transcript_body` takes them.

    Exactly as the drain reads a stored park back: stripped, as the disk
    round trip leaves it, and a youtube park's description unframed from
    the section it writes, since :func:`youtube_body` frames the bare text
    again.
    """
    if body is None:
        return ""
    notes = body.strip()
    return description_text(notes) if kind is Kind.YOUTUBE else notes


def duplicate_media_reason(held: str) -> str:
    """The reason a media unit closes ``skipped``: its item already holds its bytes as ``held``."""
    return f"byte-identical to {held}, which the item already holds"


def _drop_superseded_outputs(
    instance: Instance, entry: LedgerEntry, path: str, *, drivers: Sequence[SourceDriver]
) -> None:
    """Drop the unit's earlier-kind output — once ``path`` replaces it.

    A redetection relabels a unit, so its output file is renamed by kind.
    The stale file leaves the disk here, on the success that replaces it,
    and never earlier: a corrected fetch that parks must leave the item
    exactly as enriched as it found it. The ledger's audit trail keeps the
    history either way. Every route to a unit's own output comes through
    here — the drain's fetch write, the transcribe drain's landing, a media
    download, and a hand-written file closed by ``mark``.

    The directory searched is the replacement's own, not the one the
    entry's ``item`` names: a unit's outputs all live beside each other by
    construction, and the stored string is the attribution as of the day
    the line was written, which a rename since leaves naming nothing.

    Candidates are every other markdown beside the replacement, and each
    must PROVE it belongs to this unit by the URL it records, read by
    identity (:func:`_names_unit`): the URL is the unit's identity (two
    entries under one URL are one hash), so a match is this unit's own
    earlier output and nothing else's, a copy landed before a re-key and
    recording the URL as spelled then included — matching
    on names alone once unlinked a hash6 neighbour's enrichment while its
    ledger line still read ``done``. Names cannot bound the search: a copy
    can stand under a name other than the unit's own
    (:meth:`_Drain._stored_output`), and a migration-seeded rerun that
    landed the engine-named file beside a hand heal's left the item
    listing two views of one unit. A candidate that cannot
    be read is left alone — an unreadable file is not proof of anything.
    Nothing is dropped for a replacement that is not on disk — a mistyped
    ``mark --path`` must not cost the item its enrichment.
    """
    if not (instance.root / path).is_file():
        return
    item_dir = (instance.root / path).parent
    current = Path(path).name
    for stale in sorted(item_dir.glob("*.md")):
        if stale.name == current:
            continue
        try:
            fields, _body = read_enrichment(stale)
        except (OSError, UnicodeDecodeError):
            continue
        if _names_unit(fields.get("url"), entry, drivers):
            stale.unlink()


def refresh_item_frontmatter(  # noqa: PLR0913 — three optional ledger reads
    instance: Instance,
    item_id: str,
    path: Path | None = None,
    *,
    entries: dict[str, LedgerEntry] | None = None,
    owners: Mapping[str, tuple[str, ...]] | None = None,
    owed: Collection[str] | None = None,
) -> str | None:
    """Derive one item's ``status``/``enrichment:``; write only on change.

    The listing is the enrichment directory's markdown files; the status is
    the ledger's answer to "has the whole item landed" — ``enriched`` only
    when no unit the item owns is still owed (:func:`_owed_units`), ``raw``
    while one is. Callers holding the ledger pass ``entries``, and the
    ownership map and the owed units with it where they have them (they
    cost a corpus read and a ledger read); the rest read them here.

    Silent when the corpus file is gone or unreadable: a heal may outlive
    its item (excluded after capture), an unreadable item is seeding's to
    name — and the ledger write this follows must stand either way. A
    refresh the derived listing itself refuses — an on-disk enrichment
    filename the corpus schema cannot hold (a hand-written name with a
    comma, bracket, or edge whitespace) — comes back as the failure detail
    for callers with a report to surface (the drain's notes, the describe
    verb's confirmation line); quiet callers (the mark and pass verbs)
    ignore it, and no caller ever dies on it.
    """
    if path is None:
        path = instance.corpus_dir / item_id[:4] / f"{item_id}.md"
    try:
        item = corpus.read_item(path)
    except (OSError, UnicodeDecodeError, corpus.CorpusSchemaError):
        # UnicodeDecodeError is a ValueError, not an OSError: without it a
        # single non-UTF-8 item made mark and pass exit 1 AFTER their write
        # had landed, and the retry duplicated the record.
        return None
    files = sorted(p.name for p in (instance.enrichment_dir / item_id).glob("*.md"))
    ledgered = _item_units(instance, item_id, entries, owners, owed)
    status = item.status if ledgered is None else _derived_status(files, *ledgered)
    try:
        updated = dataclasses.replace(item, status=status, enrichment=files)
        if updated != item:
            corpus.write_item(path, updated)
    except (OSError, corpus.CorpusSchemaError) as e:
        return str(e)
    return None


def _unit_owners(
    instance: Instance,
    entries: Mapping[str, LedgerEntry],
    drivers: Sequence[SourceDriver] | None = None,
) -> dict[str, tuple[str, ...]]:
    """Which live corpus items each work unit belongs to.

    The one resolution is :func:`dex_engine.pipeline.ownership.unit_owners`
    — frontmatter claims first, the ``parent`` chain for the units no
    frontmatter names, the stored string last — shared with lint so every
    reader and every write answers ownership identically. This wrapper only
    supplies the driver registry for the standing-report paths that hold no
    RunContext.

    Args:
        instance: The instance.
        entries: The ledger, hash -> latest entry.
        drivers: The driver registry that owns canonicalization; built
            fresh when the caller has none in hand.

    Returns:
        Work hash -> the owning item ids, in id order. Every hash in
        ``entries`` has an answer; none is ever empty.
    """
    return unit_owners(
        instance.root, entries, drivers if drivers is not None else default_drivers()
    )


def _item_units(
    instance: Instance,
    item_id: str,
    entries: dict[str, LedgerEntry] | None,
    owners: Mapping[str, tuple[str, ...]] | None,
    owed: Collection[str] | None,
) -> tuple[list[LedgerEntry], Collection[str]] | None:
    """The item's ledger units, and the units still owed — from the caller's maps, or read here.

    Ownership is the corpus's answer, not the line's stored string
    (:func:`_unit_owners`): a renamed item's units are its own, and a URL
    two items list is owed by both.

    None means the ledger could not be read at all: the quiet callers write
    first and refresh after, so a nonconforming line must leave the status
    alone rather than raise past a write that already landed.
    """
    if entries is None:
        entries = _ledger_or_none(instance)
        if entries is None:
            return None
    if owners is None:
        owners = _unit_owners(instance, entries)
    if owed is None:
        landings = _landings_or_none(instance)
        if landings is None:
            return None
        owed = _owed_units(instance, entries, owners, landings)
    units = [entry for entry in entries.values() if item_id in owners.get(entry.hash, ())]
    return units, owed


def _ledger_or_none(instance: Instance) -> dict[str, LedgerEntry] | None:
    """The whole ledger, or None when it cannot be read at all."""
    try:
        return ledger.load(instance.ledger_path)
    except (OSError, UnicodeDecodeError, ledger.LedgerSchemaError):
        return None


def _landings_or_none(instance: Instance) -> dict[str, LedgerEntry] | None:
    """Every unit's latest landing (:func:`ledger.latest_outputs`), or None when unreadable."""
    try:
        return ledger.latest_outputs(instance.ledger_path)
    except (OSError, UnicodeDecodeError, ledger.LedgerSchemaError):
        return None


def _owner(entry: LedgerEntry, owners: Mapping[str, tuple[str, ...]]) -> str:
    """The one live item a unit's work is written under (:meth:`_Drain.owner_of`).

    A line naming no live claimant was written before its item's rename,
    and the claimant that item became comes before any co-owner: first in
    id order, a co-owner took the unit and wrote a second copy under
    itself, stranding the renamed holder's file where no line named it.
    """
    claimants = owners.get(entry.hash) or (entry.item,)
    if entry.item in claimants:
        return entry.item
    return renamed_to(entry.item, claimants) or claimants[0]


def _landed_file(instance: Instance, owner: str, recorded: str) -> Path | None:
    """The file a recorded landing path names, where it still stands on disk.

    Resolved by file name under the owning item's directory: a rename moves
    the directory, and a path recorded before it names the dead id.
    """
    landed = instance.enrichment_dir / owner / PurePosixPath(recorded).name
    return landed if landed.is_file() else None


def _owed_units(
    instance: Instance,
    entries: Mapping[str, LedgerEntry],
    owners: Mapping[str, tuple[str, ...]],
    landings: Mapping[str, LedgerEntry],
) -> set[str]:
    """The units still owed work — the ones that hold an item ``raw``.

    Every queued or parked unit, but one: a rerun whose latest landing still
    stands on disk. Its item already holds what the unit landed, and a
    re-fetch that fails keeps that copy (:meth:`_Drain._apply_failure`).
    Counted owed, a healing migration's cohort — a thousand reruns, drained
    fifty a run — flipped every item it touched ``raw``, listed each as not
    finished and held it out of digest and wiki work for dozens of runs over
    copies nobody had touched, and every blocked retry did the same. A rerun
    with no landing standing is owed exactly as a fresh unit is.

    ``landings`` is :func:`ledger.latest_outputs`.
    """
    return {
        entry.hash
        for entry in entries.values()
        if entry.status in OUTSTANDING
        and not _stands_on_its_landing(instance, entry, owners, landings)
    }


def _stands_on_its_landing(
    instance: Instance,
    entry: LedgerEntry,
    owners: Mapping[str, tuple[str, ...]],
    landings: Mapping[str, LedgerEntry],
) -> bool:
    """Whether ``entry`` is a rerun whose latest landing still stands on disk."""
    landing = landings.get(entry.hash)
    return (
        entry.rerun
        and landing is not None
        and landing.path is not None
        and _landed_file(instance, _owner(entry, owners), landing.path) is not None
    )


def _derived_status(files: list[str], units: list[LedgerEntry], owed: Collection[str]) -> str:
    """``enriched`` iff the item owes no further work.

    An item is one unit of knowledge — the post, the thread parents above
    it, the links harvest promoted, the media, the video awaiting its
    transcript — so one owed unit (:func:`_owed_units`) keeps the whole
    item ``raw`` and out of digest/wiki. A dead link or a deliberately
    skipped unit owes nothing and holds nothing hostage, and neither does a
    rerun whose earlier landing still stands.

    What it OWES is the whole question, and the ledger answers it through
    the ownership map (``units``) — never the item's own directory
    listing. Seeding dedupes by work hash, so a URL shared into two
    captures is ledgered once and its enrichment lands under the first
    item only; reading the second item's empty directory as "not
    enriched" left it ``raw`` permanently, on no surface, with no verb
    that could move it — ``fetch`` refuses a URL another item enriches,
    ``mark`` heals the unit, which was never the thing that was wrong,
    and a digest pass cannot lift a status it does not derive. The
    listing is where the item's OWN files are, which is a different
    question from who owes what.

    The listing still answers for one item: the capture that seeded
    nothing at all. No units and no files is a text/image-only share,
    which owes its description and its digest — and an ``any()`` over no
    units would call that finished.
    """
    if not units and not files:
        return "raw"
    return "raw" if any(unit.hash in owed for unit in units) else "enriched"


# ---------------------------------------------------------------------------
# Verbs (called by the CLI; zero business logic lives there).
# ---------------------------------------------------------------------------


def _finish(drain: _Drain) -> RunResult:
    """File this run's errors upstream, then render the enrich-report.

    The filer runs after the drain — it fires only on ``status: error``
    outcomes already ledgered — and its notes/failures land on the same
    report, so the human always knows what was reported.

    The run's own writes are read back first: the report states outcomes on
    the strength of having written them, so a write the ledger did not
    resolve to is named here rather than reported as work that landed
    (:func:`_writes_that_did_not_land`).
    """
    ctx = drain.ctx
    inert = _writes_that_did_not_land(ctx.instance, drain.written)
    if inert:
        drain.notes.append(
            f"{len(inert)} of this run's ledger writes did not take effect — the ledger "
            "still resolves those units to an earlier line. Lines are ordered by this "
            "machine's wall clock, so a clock set BACKWARDS writes work into the past, "
            "where it loses and `compact` deletes it: check the clock, then re-run. The "
            f"units are {', '.join(sorted(inert))}."
        )
    outcome = issues.report_errors(
        drain.error_events,
        enabled=ctx.config.report_issues,
        state_dir=ctx.instance.state_dir,
        engine_version=ctx.engine_version,
        command=ctx.command,
        today=ctx.today,
        gh=ctx.gh,
    )
    drain.notes.extend(outcome.notes)
    payload = drain.report_payload()
    if outcome.filed:
        payload["issues_filed"] = outcome.filed
    drain.close_ledger()
    return RunResult(
        report=surfaces.render("enrich-report", payload),
        counts=payload["counts"],
        items=tuple(payload["items"]),
        parked=tuple(payload["parked"]),
        incomplete=tuple(payload.get("incomplete", ())),
        cognitive=tuple(payload.get("cognitive", ())),
        undescribed=tuple(payload.get("undescribed_media", ())),
        unchanged=tuple(payload.get("unchanged", ())),
        notes=tuple(payload.get("notes", ())),
        pacing=tuple(drain.pacing),
        did=tuple(drain.did),
        broken=tuple(drain.broken),
        broken_notes=tuple(drain.broken_notes),
        issues_filed=outcome.filed,
    )


def run(ctx: RunContext, *, limit: int | None = None) -> str:
    """One full run's rendered enrich-report (:func:`run_result`)."""
    return run_result(ctx, limit=limit).report


def run_result(ctx: RunContext, *, limit: int | None = None) -> RunResult:
    """One full run: seed from the corpus, drain, report.

    Big rerun cohorts pace themselves: fresh work drains first, then at
    most :data:`RERUN_DRAIN_CAP` rerun entries — no ``--limit`` babysitting
    needed, and the report states the cohort position.

    Args:
        ctx: The run context.
        limit: Optional cap on TOTAL units processed this run (the rerun
            cap still binds the rerun slice within it).

    Returns:
        What the run did and left owed, with its enrich-report.
    """
    drain = _Drain(ctx=ctx)
    drain.seed_from_corpus()
    drain.drain(limit=limit)
    drain.derive_no_source_items()
    drain.derive_undescribed_items()
    return _finish(drain)


def run_transcribe(ctx: RunContext, *, limit: int = TRANSCRIBE_RUN_CAP) -> str:
    """The transcription drain's rendered enrich-report (:func:`transcribe_result`)."""
    return transcribe_result(ctx, limit=limit).report


def transcribe_result(ctx: RunContext, *, limit: int = TRANSCRIBE_RUN_CAP) -> RunResult:
    """Drain the waiting/transcribe cohort through the capability.

    Args:
        ctx: The run context (``--model`` overrides arrive already built
            into ``ctx.capabilities``).
        limit: Per-run cap on attempts that REACH a provider — default 10,
            so a resurrected backlog never monopolizes a machine.
            Failed acquisitions and provider-missing passes don't burn it.

    Returns:
        What the drain did and left owed, with its enrich-report.
    """
    drain = _Drain(ctx=ctx)
    # The dedicated verb is bounded by --limit alone — wired through the
    # same budget the full run uses, so both count provider-reaching
    # attempts only.
    drain.transcribe_budget = limit
    drain.seed_from_corpus()
    availability = ctx.provider_available(Need.TRANSCRIBE, None)
    if not availability.ok:
        drain.notes.append(f"no transcription provider available — {availability.reason}")
        return _finish(drain)
    targets = {unit_hash for unit_hash, entry in drain.entries.items() if _is_transcribe_job(entry)}
    drain.drain(only=targets)
    return _finish(drain)


def fetch_urls(
    ctx: RunContext,
    item_id: str,
    urls: Sequence[str],
    *,
    parent: str | None = None,
    force: bool = False,
) -> str:
    """Fetch specific extra URLs into an existing item, ledgered as children.

    This is the ONE way a link is promoted: which links are primary
    artifacts of the item's subject is judgment, so a session names
    them and the engine bounds what it is handed. ``parent`` defaults to the
    item's primary work unit; depth is the parent's + 1; both re-entry caps
    bound the admission. ``--force`` may exceed the URL cap for an
    owner-requested deepen — the cap fire is still recorded (a superseded
    skipped line in the audit trail) — and reaches no further: the depth
    bound has no override.

    Args:
        ctx: The run context.
        item_id: The owning corpus item id.
        urls: The URLs to fetch.
        parent: Overriding parent work-unit hash.
        force: Exceed the URL cap deliberately.

    Returns:
        The rendered enrich-report for the fetched units.

    Raises:
        ValueError: Unknown item, or no parent unit is derivable.
    """
    drain = _Drain(ctx=ctx)
    drain.seed_from_corpus()  # loads item paths and keeps seeds honest
    if item_id not in drain.item_paths:
        raise ValueError(f"unknown corpus item {item_id!r}")
    parent_entry = _resolve_parent(drain, item_id, parent)
    targets: set[str] = set()
    for url in urls:
        unit_hash = _admit_fetch(drain, item_id, url, parent_entry, force=force)
        if unit_hash is not None:
            targets.add(unit_hash)
    drain.drain(only=targets)
    return _finish(drain).report


def _resolve_parent(drain: _Drain, item_id: str, parent: str | None) -> LedgerEntry:
    """The stated parent, or the item's primary unit — the corpus's answer.

    Which units are the item's is asked of the corpus
    (:meth:`_Drain.owners_of`), never of the line's stored string: a
    renamed item's primary unit sits in the ledger under the dead id, and
    scanning the string told its owner the item had no primary work unit —
    both implied causes false — while demanding a ``--parent`` hash for a
    unit the ledger held all along.

    The question is MEMBERSHIP among the unit's claimants, not equality
    with one name: seeding hands a shared URL's unit to the first claimant
    and the line names only that one, but every item listing the URL owns
    the unit — asked as equality, only the first claimant could ever
    ``enrich fetch``, and the second was told the same two false causes.
    """
    if parent is not None:
        entry = drain.entries.get(parent)
        if entry is None:
            raise ValueError(f"--parent {parent!r} is not a ledger entry")
        return entry
    for entry in drain.entries.values():
        if item_id in drain.owners_of(entry) and (entry.depth or 0) == 0:
            return entry
    raise ValueError(f"item {item_id!r} has no primary work unit — pass --parent <hash> explicitly")


def _is_cap_refusal(entry: LedgerEntry) -> bool:
    """True for a cap-fire marker line — refused work, not an admitted unit."""
    return entry.cap is not None


def _requeue_in_place(drain: _Drain, existing: LedgerEntry) -> str:
    """Re-fetch a unit the item already owns: same depth/parent/via.

    Never re-parents (re-fetching the item's primary URL must not nest it
    under itself) and never re-spends the URL cap — the unit is already
    counted. The attribution is asked of the corpus
    (:meth:`_Drain.owner_of`), like every write: carried from the held
    line it spells a renamed item's dead id, and a run dying between this
    line and the drain's outcome leaves that spelling standing.

    A rerun is a landed unit fetched again, so the requeue is one only
    where the held line names a landing, or is a rerun still owed. A retry
    of a unit that never landed, or that a rerun already closed without
    content, is fresh work: marked a rerun, each failed retry read as a
    page taken from the item (:func:`_took_its_page_away`), with nothing
    changed. The flag rides every later line, so the line that closes the
    unit keeps that evidence through a compact, which drops a closed
    unit's landing.
    """
    holds_landing = existing.path is not None or (existing.rerun and existing.status in OUTSTANDING)
    requeued = dataclasses.replace(
        existing,
        item=drain.owner_of(existing),
        status=Status.QUEUED,
        needs=None,
        attempts=None,
        path=None,
        title=None,
        error=None,
        reason=None,
        rerun=holds_landing,
    )
    drain.record(requeued)
    return existing.hash


def _admit_fetch(
    drain: _Drain, item_id: str, url: str, parent: LedgerEntry, *, force: bool
) -> str | None:
    """Admit one URL of an ``enrich fetch`` batch, answering the owner who asked.

    :meth:`_Drain.admit` owns the invariants; this owns the batch policy
    for URLs the owner typed — **one bad URL never aborts it**, and every
    refusal comes back as an answer on the report rather than as a raise.
    """
    try:
        admission = drain.admit(item_id, url, via="harvest", parent=parent, force=force)
    except ValueError as e:
        # A URL that cannot be canonicalized — or that the sniff HEAD
        # refuses, the same bad-seed class — parks alone; the URLs already
        # ledgered ahead of it keep their report.
        drain.park_bad_seed(item_id, url, e, what="fetch URL")
        return None
    if admission.held is not None:
        return _admit_held(drain, item_id, admission.url, admission.held)
    if admission.entry is None:
        # An owner-requested refusal IS surfaced: the owner asked, and a
        # bare "skipped 1" leaves the stated route unreachable.
        drain.notes.append(f"not fetched — {admission.url}: {admission.reason}")
        return None
    return admission.hash


def _admit_held(drain: _Drain, item_id: str, url: str, held: LedgerEntry) -> str | None:
    """Answer an ``enrich fetch`` of a URL whose unit the ledger already holds.

    One URL is one unit under one owner, and whose unit it is is the
    corpus's answer (:meth:`_Drain.owner_of`), never the stored string: a
    renamed item's own pre-rename unit spells the dead id, and comparing the
    string refused it as another item's — naming an id no corpus file
    answers to — leaving the requeue-in-place route unreachable.

    The owner's own fetch requeues the unit in place whatever its status.
    Another item's fetch never takes the unit over. A unit that landed, or
    is still owed, is refused, and the note says which. One that closed with
    nothing landed — dead, skipped, or done without an output — is requeued
    in place under its owner, exactly as the owner's own fetch would: a
    refusal there named an enrichment that does not exist, and kept a page
    an early engine condemned out of reach of every other item.
    """
    owner = drain.owner_of(held)
    if owner == item_id:
        return _requeue_in_place(drain, held)
    if held.status in OUTSTANDING:
        drain.notes.append(
            f"{url} is already owed under item {owner} ({held.status.value}) — one URL "
            f"enriches under one item; not fetched into {item_id}"
        )
        return None
    if held.path is not None:
        drain.notes.append(
            f"{url} already enriches under item {owner} — one URL "
            f"enriches under one item; not fetched into {item_id}"
        )
        return None
    drain.notes.append(
        f"{url} fetched again under item {owner}, where it closed {held.status.value} with "
        f"nothing landed — one URL enriches under one item; its enrichment lands under "
        f"{owner}, not {item_id}"
    )
    return _requeue_in_place(drain, held)


def status_report(ctx: RunContext, *, item_id: str | None = None) -> str:
    """The standing view's rendered report (:func:`status_result`).

    With ``item_id``, renders that item's ledger view instead: every unit
    the item owns, with status, provenance, and outputs. "What was fetched
    for this item" is a ledger query — promoted URLs never live in corpus
    frontmatter.
    """
    if item_id is not None:
        return _item_status(ctx, ledger.load(ctx.instance.ledger_path), item_id)
    return status_result(ctx).report


def status_result(ctx: RunContext) -> StatusResult:
    """Ledger summary, parked standing view, digest backstop, capabilities."""
    entries = ledger.load(ctx.instance.ledger_path)
    counts: dict[Status, int] = {}
    waiting: dict[Need, int] = {}
    for entry in entries.values():
        counts[entry.status] = counts.get(entry.status, 0) + 1
        if entry.status is Status.WAITING and entry.needs is not None:
            waiting[entry.needs] = waiting.get(entry.needs, 0) + 1
    payload: StatusPayload = {"counts": counts}
    if waiting:
        payload["waiting"] = waiting
    parked = _parked_units(ctx, entries)
    if parked:
        payload["parked"] = parked
    undescribed = items_owing_descriptions(ctx.instance)
    if undescribed:
        payload["undescribed_media"] = undescribed
    orphans = digest_orphans(ctx.instance, ctx.config)
    if orphans:
        payload["orphans"] = orphans
    report = surfaces.render("status", payload)
    if ctx.capabilities is not None:
        report += "\n" + surfaces.render("capability-report", ctx.capabilities.report_payload())
    return StatusResult(
        report=report,
        counts=counts,
        waiting=waiting,
        parked=tuple(parked),
        undescribed=tuple(undescribed),
        orphans=tuple(orphans),
    )


def _parked_units(ctx: RunContext, entries: dict[str, LedgerEntry]) -> list[ParkedUnit]:
    """Every unit parked right now — what outlived the run that parked it.

    The session-end invariant is that the only entries surviving a
    session are ``waiting`` / ``blocked`` / ``error`` / ``manual``, each
    parked for a stated reason and each printed. The run report prints what
    ITS run parked; a unit that outlives that run is untouched standing
    state, which is this view's job — and it had no view at all. A
    ``manual`` line three months old rendered as ``**manual** 1`` and
    nowhere else: no id, no URL, no reason, while its item sat permanently
    raw, permanently undigestable, and named on no surface.

    A unit is one row however many items list it: the URL is its identity,
    and the item named is the first that claims it, as seeding's dedupe
    names it.

    Args:
        ctx: The run context.
        entries: The ledger, hash -> latest entry.

    Returns:
        The parked rows, by item then URL.
    """
    owners = _unit_owners(ctx.instance, entries, ctx.drivers)
    rows = [
        _parked_row(entry, owners.get(entry.hash, (entry.item,))[0], ctx)
        for entry in entries.values()
        if entry.status in PARKED
    ]
    rows.sort(key=lambda row: (row["item"], row["url"]))
    return rows


def _item_status(ctx: RunContext, entries: dict[str, LedgerEntry], item_id: str) -> str:
    """One item's units — the ones the corpus says are its.

    Asking the stored string told a renamed item it had "no ledger work
    units: a no-source capture, or `enrich run` has not seeded it yet",
    naming two causes that were not the cause while its work sat in the
    ledger under a dead id.
    """
    owners = _unit_owners(ctx.instance, entries, ctx.drivers)
    units: list[dict[str, object]] = []
    for entry in entries.values():
        if item_id not in owners.get(entry.hash, ()):
            continue
        unit: dict[str, object] = {"url": entry.url, "status": entry.status.value}
        if entry.job is not None:
            unit["job"] = entry.job.value
        if entry.via is not None:
            unit["via"] = entry.via
        if entry.depth is not None:
            unit["depth"] = entry.depth
        if entry.needs is not None:
            unit["needs"] = entry.needs.value
        if entry.reason is not None:
            unit["reason"] = entry.reason
        elif entry.error is not None:
            unit["reason"] = entry.error
        if entry.path is not None:
            unit["path"] = entry.path
        units.append(unit)
    return surfaces.render("item-status", {"item": item_id, "units": units})


def digest_orphans(
    instance: Instance, config: Config | None = None, left: Collection[str] = ()
) -> list[str]:
    """Items whose enrichment is newer than their digest — the backstop.

    Shared by ``enrich status`` and lint's health check: both list the same
    interrupted-session orphans, computed in one place.

    Staleness is read from committed records, never file mtimes: git stamps
    every file at checkout, so on a second machine the whole tree carries
    one mtime and staleness would be undetectable. They are the item's
    ``done`` ledger lines and its digest pass records, both of which travel
    in git, and each line wants a digest from after it. The instants the two
    were written at decide wherever both have one (:func:`_covers`): a
    source that lands in the evening is news to a digest drawn that
    morning. A ``done`` line that re-records an
    output as it stood — a rerun re-fetched to identical content, a stored
    copy kept — carries the day that output landed (:func:`ledger.stamp`),
    so it says when the enrichment last changed and not when a rerun last
    looked, but for one that looked again within a day or so of the landing.
    Nothing tells that line from a landing, and it lists its item once more.

    An item still owing a unit is never listed, however long it has owed
    it. Such an item derives ``raw``, and a raw item is one the ingest
    procedure forbids digesting — so listing it would report the same
    permanently-parked item as work to do on every run forever. A
    ``manual`` unit awaiting judgment, an ``error`` unit on an unchanged
    engine, a ``blocked`` unit past its attempts and a ``waiting`` unit
    with no provider all sit there indefinitely by design.

    Who is a candidate is asked of the ledger as well as the disk. An
    enrichment directory holding markdown is one answer — it covers files
    no ledger line wrote, like a session's media description. A live item
    the ledger records a landing for is another, and it is the only
    answer a co-claimant has: seeding dedupes by work hash, so a URL
    shared into two captures enriches under the first item, and the
    second — which derives ``enriched`` on the same landing, and is
    therefore digestible — has no directory to be found by. A live item
    whose every unit closed without content — ``dead``, or deliberately
    ruled out ``skipped`` — is the third (:func:`_terminal_no_content_items`):
    nothing landed and nothing owes, so neither of the first two answers
    finds it, yet its description and digest — from the owner's note —
    are exactly the work still owed. A live item a rerun took a page from
    since its last digest pass is the fourth
    (:func:`_page_lost_since_digest`): losing a page changes its enrichment
    as surely as landing one does, and the digest it holds states what is
    gone.

    Args:
        instance: The instance.
        config: Its config, where a unit that config keeps resting should
            hold no item back; without it, every outstanding unit does.
        left: The hashes of the units a session looked at and left, which
            hold none back either.

    Returns:
        Item ids that owe no further work and whose enrichment landed
        after their digest pass, that lost a page since it, or that have
        enrichment and no digest at all.
    """
    orphans = []
    if not instance.enrichment_dir.is_dir():
        return orphans
    entries = _ledger_or_none(instance)
    owners = _unit_owners(instance, entries) if entries is not None else {}
    owing = items_owing_work(instance, entries, owners, config, left)
    enriched_on = _enriched_on(entries, owners)
    live = {path.stem for path in instance.corpus_dir.glob("*/*.md")}
    recorded = digested_items(instance, live)
    digested_on = _digested_on(instance, live)
    page_lost = _page_lost_since_digest(instance, entries, owners, digested_on) & live
    # A directory's name is the attribution as of the day it was written,
    # like a ledger line's item: a rename interrupted between the corpus
    # file and the enrichment directory leaves the directory under the
    # dead old id, which the digest verb will refuse. So the candidate a
    # directory names is ownership-resolved (:func:`_dir_owner`), and the
    # mid-rename item is listed once, under the live id.
    candidates = {
        _dir_owner(item_dir.name, live)
        for item_dir in instance.enrichment_dir.iterdir()
        if item_dir.is_dir() and any(item_dir.glob("*.md"))
    }
    # A landing counts for the item the corpus says owns it, whether or not
    # that item has a directory — but only while the item is LIVE: a done
    # line naming an id no corpus file answers to is lint's ghost-item
    # finding, never work this backstop can ask anyone to do.
    candidates |= enriched_on.keys() & live
    # The third answer: an item whose every unit closed without content
    # (dead, or ruled out skipped). It has no enrichment directory and no
    # done line, so neither route above finds it — yet it owes exactly
    # what a no-source capture owes, description and digest from the
    # owner's note, and the no-digest branch below is what lists it.
    candidates.update(_terminal_no_content_items(entries, owners, live))
    # The fourth: an item a rerun took a page from since its digest pass.
    # Its directory may be empty and its other units closed, and the digest
    # it holds states what is gone.
    candidates |= page_lost
    for item_id in sorted(candidates):
        if item_id in owing:
            continue
        if item_id not in recorded or item_id in page_lost:
            orphans.append(item_id)
            continue
        digested = digested_on.get(item_id)
        # No moment on either side is no claim: enrichment written outside
        # the ledger (a media description) and digests older than the pass
        # record are facts about history, not staleness.
        if digested and _any_since(enriched_on.get(item_id, ()), digested):
            orphans.append(item_id)
    return orphans


def _dir_owner(name: str, live: AbstractSet[str]) -> str:
    """The live item an id-named artifact belongs to, else the name itself.

    A name matching a live item answers for itself. One matching no live
    item is resolved by its trailing shortid — a rename keeps the shortid
    and rewrites the slug, the same trailing-id match the exclusions and
    the harvest-pass reader use across renames — and attributes to the one
    live item carrying it. No live match, or two (six hex digits can
    collide), resolves nothing: the name stands, as it always did, and
    what it means is a finding, not an attribution to guess at.

    The names resolved this way are the id-keyed leftovers a rename can
    strand: an enrichment directory, a ``state/digests/<id>.md`` file
    (:func:`digested_items`), and a digest pass record's item.
    """
    if name in live:
        return name
    return renamed_to(name, live) or name


def digested_items(instance: Instance, live: set[str]) -> set[str]:
    """The item each recorded digest answers for — filenames ownership-resolved.

    A digest file's name is the attribution as of the day it was written,
    like an enrichment directory's: the rename procedure moves the corpus
    file and the enrichment directory, and ``state/digests/<old-id>.md``
    stays behind. Resolved by the same trailing-shortid rule
    (:func:`_dir_owner`), the renamed item keeps the digest it already
    recorded — asking for the live id's filename instead re-listed the
    item as owing a digest, and the re-digest that answered it left a
    ninth digest beside eight items, named on no surface, forever. A stem
    that resolves to nothing live stands as itself: the digest covers no
    live item, and the item missing one is still surfaced.

    Args:
        instance: The instance.
        live: The live corpus item ids.

    Returns:
        The resolved owner of every ``state/digests/*.md`` file.
    """
    if not instance.digests_dir.is_dir():
        return set()
    return {_dir_owner(path.stem, live) for path in instance.digests_dir.glob("*.md")}


def undescribed_media(
    instance: Instance, item_id: str, media: Sequence[str]
) -> UndescribedItem | None:
    """One item's describe row — its media against its descriptions — or None.

    What counts is what the item carries that has not entered the knowledge
    base in text form: every path its ``media:`` states that is a file
    under the instance root, plus the ``media-<n>.<ext>`` files the media
    stage downloaded into ``enrichment/<id>/``. A stated path that escapes
    the root or names no file on disk counts nothing — no description
    could ever close a row for a file that is not there, and the gap it
    names is the manual unit seeding parks, not describe work. A stated
    markdown file counts like the rest — nothing transcribes it and
    nothing extracts it, so without a row here nothing ever sends a
    session to read it, and its description is a summary of the document.
    An extraction asset (``<hash6>-asset-<n>.<ext>``) is deliberately not
    counted — it is a figure lifted out of a document that has already been
    extracted, and charging a description for each would invent work nobody
    wants.

    Counted, never paired by slot: a capture's media carries no slot at
    all, so which description covers which file is not derivable — and the
    row's job is to send the session to look, not to adjudicate. The two
    counts say how much of the looking is left.
    """
    item_dir = instance.enrichment_dir / item_id
    # The download family alone: an item's directory also holds the
    # enrichment its fetched pages wrote, and the assets an extraction
    # lifted out of a document — neither is a capture owed a description.
    family = (
        [path for path in item_dir.iterdir() if path.name.startswith("media-")]
        if item_dir.is_dir()
        else []
    )
    binaries = len(_media_on_disk(instance, media)) + sum(map(is_media_file, family))
    # An interrupted download's temp wears a media name and describes
    # nothing; `is_media_file` refuses it as media, and so does this.
    described = sum(1 for path in family if path.suffix == ".md" and path.is_file())
    if described >= binaries:
        return None
    return {"item": item_id, "binaries": binaries, "described": described}


def items_owing_descriptions(instance: Instance) -> list[UndescribedItem]:
    """Every live item carrying media nobody has described yet, by id.

    The standing reading behind the run report's describe queue, the
    status listing and the health check's advisory — one derivation, so no
    two surfaces can disagree about whether an item still owes a
    description. An unreadable corpus item states no media and makes no
    row: naming it is seeding's job and lint's, not this listing's.
    """
    rows = []
    for path in sorted(instance.corpus_dir.glob("*/*.md")):
        try:
            item = corpus.read_item(path)
        except (OSError, UnicodeDecodeError, corpus.CorpusSchemaError):
            continue
        row = undescribed_media(instance, item.id, item.media)
        if row is not None:
            rows.append(row)
    return rows


def items_owing_work(
    instance: Instance,
    entries: dict[str, LedgerEntry] | None,
    owners: Mapping[str, tuple[str, ...]],
    config: Config | None = None,
    left: Collection[str] = (),
) -> set[str]:
    """The items a unit is still owed on (:func:`_owed_units`) — the ones deriving ``raw``.

    Read off the same ownership map the frontmatter's ``raw`` is derived
    from (:func:`_unit_owners`): an item held out of digest by an
    outstanding unit and an item listed as owing one have to be the same
    item, or the backstop names work the ingest procedure forbids doing.
    Public because lint's coverage row applies the same exemption: a
    correctly parked item is not drift to place, it is work still owed.

    An unreadable ledger claims nothing: no item is held back, exactly as
    no item is called stale. Neither does a unit ``config`` keeps resting,
    where it is given, or one of ``left``, the hashes of those a session
    looked at and left: either would otherwise hold its item back for good.
    """
    owed = units_owed(instance, entries, owners, config)
    return {
        item_id
        for unit, entry in owed.items()
        if unit not in left
        for item_id in owners.get(unit, (entry.item,))
    }


def units_owed(
    instance: Instance,
    entries: Mapping[str, LedgerEntry] | None,
    owners: Mapping[str, tuple[str, ...]],
    config: Config | None = None,
) -> dict[str, LedgerEntry]:
    """The units still owed work, by hash, but for those ``config`` keeps resting."""
    landings = _landings_or_none(instance)
    if entries is None or landings is None:
        return {}
    owed = _owed_units(instance, entries, owners, landings)
    return {
        unit: entries[unit]
        for unit in owed
        if config is None or not is_resting(entries[unit], config)
    }


def with_something_to_read(
    instance: Instance, items: Collection[str], owners: Mapping[str, tuple[str, ...]]
) -> set[str]:
    """Those of ``items`` that can be written up from more than what the capture said.

    That is media the item states, a file in its enrichment directory, or
    what a unit of its landed under a co-owner, while it stands on disk.
    """
    live = {path.stem: path for path in instance.corpus_dir.glob("*/*.md")}
    holding = {
        _dir_owner(item_dir.name, live.keys())
        for item_dir in instance.enrichment_dir.glob("*/")
        if any(map(_holds_content, item_dir.iterdir()))
    }
    holding.update(_landed_items(instance, owners))
    for item_id in live.keys() & items:
        # One that will not read states no media: naming it is seeding's.
        with contextlib.suppress(OSError, ValueError):
            if _media_on_disk(instance, corpus.read_item(live[item_id]).media):
                holding.add(item_id)
    return holding.intersection(items)


def _landed_items(instance: Instance, owners: Mapping[str, tuple[str, ...]]) -> Iterator[str]:
    """Every owner of a unit whose landing stands on disk."""
    for landing in (_landings_or_none(instance) or {}).values():
        stands = landing.path is not None and _landed_file(
            instance, _owner(landing, owners), landing.path
        )
        if stands:
            yield from owners.get(landing.hash, (landing.item,))


def _holds_content(path: Path) -> bool:
    """Whether ``path`` is a whole file, and neither an editor's nor the desktop's."""
    hidden = path.name.startswith(".")
    return path.is_file() and not hidden and path.suffix != atomic.TEMP_SUFFIX


def _media_on_disk(instance: Instance, media: Sequence[str]) -> list[Path]:
    """The files under the instance root that an item's ``media:`` names."""
    stated = (resolve_repo_path(instance.root, repo_path) for repo_path in media)
    return [path for path in stated if path is not None and path.is_file()]


# The statuses that close a unit without producing content: confirmed gone,
# or deliberately ruled out (a cap-free skip — the skills' own heal marks a
# dead unit's sibling skipped with the reason stated). `done` landed
# content; everything else is outstanding.
_TERMINAL_NO_CONTENT = frozenset({Status.DEAD, Status.SKIPPED})


def _terminal_no_content_items(
    entries: Mapping[str, LedgerEntry] | None,
    owners: Mapping[str, tuple[str, ...]],
    live: set[str],
) -> list[str]:
    """The live items whose every ledger unit closed without content, sorted.

    One shared reading for the surfaces that owe such an item a listing —
    the run report and the digest backstop: every source confirmed gone or
    deliberately ruled out means the engine owes nothing further and no
    enrichment exists, so the item derives ``enriched`` with nothing to
    digest FROM but the owner's note — which is exactly its owed work,
    description + digest, and neither surface could see it as more than a
    count. Dead-only was the first spelling of this predicate, and it let
    the mixed item vanish: the skills' own heal marks a dead unit's
    sibling ``skipped`` with a reason, and that item owes exactly the same
    note-digest.

    Ownership is the corpus's answer, like every other reading off these
    maps. Cap-fire markers are not units — they record refused work — so
    they neither close an item nor break the reading. An item with no
    units at all is the no-source capture, a different listing. An
    unreadable ledger claims nothing.
    """
    if not entries:
        return []
    statuses: dict[str, set[Status]] = {}
    for entry in entries.values():
        if _is_cap_refusal(entry):
            continue
        for item_id in owners.get(entry.hash, (entry.item,)):
            statuses.setdefault(item_id, set()).add(entry.status)
    return sorted(
        item_id
        for item_id, seen in statuses.items()
        if item_id in live and seen <= _TERMINAL_NO_CONTENT
    )


class _Moment(NamedTuple):
    """When something was recorded: the day its writer had, and the instant, if it says."""

    day: datetime.date
    at: datetime.datetime | None


def _covers(digest: _Moment, change: _Moment) -> bool:
    """Whether ``digest`` was drawn from an item with ``change`` already made to it.

    The day is the writer's own, so days can put what two machines in
    different zones recorded in the wrong order. They decide only where an
    instant is missing, and a digest then covers the whole of its day.
    """
    if digest.at is None or change.at is None:
        return digest.day >= change.day
    return digest.at >= change.at


def _any_since(changes: Iterable[_Moment], digests: Collection[_Moment]) -> bool:
    """Whether no digest covers one of ``changes``."""
    return any(not any(_covers(digest, change) for digest in digests) for change in changes)


def _page_lost_since_digest(
    instance: Instance,
    entries: Mapping[str, LedgerEntry] | None,
    owners: Mapping[str, tuple[str, ...]],
    digested_on: Mapping[str, Collection[_Moment]],
) -> set[str]:
    """The items a rerun took a fetched page from since their last digest pass.

    A rerun is a landed unit fetched again, and one whose landing still
    stands keeps it and records done (:meth:`_Drain._apply_failure`). So a
    rerun that closed dead or skipped with its page gone from disk took that
    page from the item: a healing migration deleted an output it proved
    wrong, and the re-fetch then found the source gone. A digest drawn
    before then states what is gone, so only a pass recorded since covers
    the loss, and a digest older than pass records covers none. Named until
    then, whatever else the item holds — every unit closed, or a shared unit
    landed under another item.

    Shared by the run report and the digest backstop, like
    :func:`_terminal_no_content_items`. An unreadable ledger claims nothing.
    """
    lost = _by_item(
        (item_id, _Moment(entry.date, entry.at))
        for entry in (entries or {}).values()
        if _took_its_page_away(instance, entry, owners)
        for item_id in owners.get(entry.hash, (entry.item,))
    )
    return {
        item_id
        for item_id, moments in lost.items()
        if _any_since(moments, digested_on.get(item_id, ()))
    }


def _took_its_page_away(
    instance: Instance, entry: LedgerEntry, owners: Mapping[str, tuple[str, ...]]
) -> bool:
    """Whether ``entry`` is a rerun of a fetched page, closed with the page gone from disk.

    The rerun flag is the evidence that the unit had landed: a migration
    reseeds units it found stored, and ``enrich fetch`` sets it only where
    the unit holds a landing or is a rerun still owed
    (:func:`_requeue_in_place`). It rides the closing line, which a
    compact keeps. A heal that
    closed the rerun and kept its file took nothing away. The
    file is looked for at the unit's own name alone, where every page
    landing stands (:meth:`_Drain.own_output`); a compact drops a closed
    unit's landing line, so no other name would survive to look under.
    """
    if not entry.rerun or entry.job is not None or entry.status not in _TERMINAL_NO_CONTENT:
        return False
    page = f"{entry.kind.value}-{entry.hash[:6]}.md"
    return _landed_file(instance, _owner(entry, owners), page) is None


def _by_item(moments: Iterable[tuple[str, _Moment]]) -> dict[str, list[_Moment]]:
    each: dict[str, list[_Moment]] = {}
    for item_id, moment in moments:
        each.setdefault(item_id, []).append(moment)
    return each


def _enriched_on(
    entries: dict[str, LedgerEntry] | None, owners: Mapping[str, tuple[str, ...]]
) -> dict[str, list[_Moment]]:
    """When each item's ``done`` ledger lines say something of it landed.

    A nonconforming ledger (``entries`` None) is lint's own loud finding;
    the staleness backstop simply has nothing to compare and says nothing.
    """
    return _by_item(
        (item_id, _landed_at(entry))
        for entry in (entries or {}).values()
        if entry.status is Status.DONE
        for item_id in owners.get(entry.hash, (entry.item,))
    )


# Where a day ends last.
_LAST_ZONE = datetime.timezone(datetime.timedelta(hours=-12))


def _landed_at(entry: LedgerEntry) -> _Moment:
    """When what a ``done`` line records landed, which may be long before the line was written.

    One that re-records an output as it stood carries the day that output
    landed, and the instant it was only looked at again. It is known by a
    day already over everywhere at that instant, since which zone wrote it
    is not on record.
    """
    looked_again = entry.at is not None and entry.date < entry.at.astimezone(_LAST_ZONE).date()
    return _Moment(entry.date, None if looked_again else entry.at)


def _digested_on(instance: Instance, live: set[str]) -> dict[str, list[_Moment]]:
    """When each item's digest passes were recorded, by the live item they cover.

    A pass record names the item as of the day it was recorded, like the
    file it covers: resolved the same way (:func:`_dir_owner`), so a
    pre-rename pass still dates the live item's digest and every comparison
    against it survives the rename.
    """
    return _by_item(
        (_dir_owner(item, live), moment)
        for stage, item, moment in _pass_records(instance)
        if stage == "digest" and moment is not None
    )


def _pass_records(instance: Instance) -> Iterator[tuple[object, str, _Moment | None]]:
    """The stage and item of each recorded pass that names an item, and when, where it says.

    A line that is no such record is skipped: lint parses this file loudly.
    """
    path = instance.passes_path
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").split("\n"):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and isinstance(record.get("item"), str):
            yield record.get("stage"), record["item"], _recorded_at(record)


def _recorded_at(record: Mapping[str, object]) -> _Moment | None:
    try:
        day = datetime.date.fromisoformat(str(record.get("date")))
        at = datetime.datetime.fromisoformat(str(record["at"])) if "at" in record else None
    except ValueError:
        return None
    return _Moment(day, at if at is not None and at.tzinfo else None)


def passes_recorded(instance: Instance, live: set[str], stage: str) -> Counter[str]:
    """How many passes of ``stage`` are on record for each item, by the live id it goes by now."""
    return Counter(
        _dir_owner(item, live) for passed, item, _ in _pass_records(instance) if passed == stage
    )


def never_harvested(
    instance: Instance, config: Config | None = None, left: Collection[str] = ()
) -> list[str]:
    """Items whose fetched pages landed with no harvest pass ever recorded.

    A recorded pass is what makes "ran and promoted nothing" distinguishable
    from "never ran", and this is the reader of the distinction: the
    stale-pass check reads only the records that exist, so an item whose
    session skipped harvest outright was digested and cited on the strength
    of the shared link alone, on no surface at all.

    Who owes a pass is bounded the way the ingest procedure bounds the
    step. An item still owing a unit derives ``raw`` and has not reached
    harvest, so it is never listed, however long it stays parked — the same
    rule :func:`digest_orphans` applies. An item with no fetched page at
    all — a no-source capture, or one whose every unit closed without
    content (dead, or ruled out skipped) — has no pages to read the
    subject rule over; its work is description and digest, and it owes no
    pass. A fetched page is a ``done`` unit that is
    not a media download or an extracted asset, the same reading the URL
    cap counts (:meth:`_Drain.fetched_count`).

    A recorded pass covers an item by the id's trailing shortid, the
    trailing-id match exclusions already use across renames: a rename keeps
    the shortid and rewrites the slug, so a full-id match would report
    every renamed item's harvest as never run while the record stands in
    the file under the old name.

    An item on the digest backstop is listed here too when both hold: the
    two findings are different facts with different repairs — the
    backstop's repair is digest → place → wiki, which never runs harvest —
    so each check answers for itself, as the referential-integrity rows do.

    Args:
        instance: The instance.
        config: Its config, where a unit that config keeps resting should
            excuse no item; without it, every outstanding unit does.
        left: The hashes of the units a session looked at and left, which
            excuse none either.

    Returns:
        Item ids owing a harvest pass that no record covers, sorted.
    """
    entries = _ledger_or_none(instance)
    if not entries:
        return []
    owners = _unit_owners(instance, entries)
    owing = items_owing_work(instance, entries, owners, config, left)
    live = {path.stem for path in instance.corpus_dir.glob("*/*.md")}
    fetched = {
        item_id
        for entry in entries.values()
        if entry.status is Status.DONE and entry.job is None
        for item_id in owners.get(entry.hash, (entry.item,))
    }
    recorded = _harvested_shortids(instance)
    return sorted(
        item_id
        for item_id in fetched & live
        if item_id not in owing and item_id.rsplit("-", 1)[-1] not in recorded
    )


def _harvested_shortids(instance: Instance) -> set[str]:
    """The trailing shortid of every item a harvest pass was recorded for.

    Any rules version counts: a pass under old rules RAN, which is the
    stale-pass finding, never this one's.
    """
    return {
        item.rsplit("-", 1)[-1] for stage, item, _ in _pass_records(instance) if stage == "harvest"
    }


def _writes_that_did_not_land(
    instance: Instance, written: Mapping[str, LedgerEntry]
) -> dict[str, LedgerEntry | None]:
    """The appended lines the ledger does not resolve to, and what it resolves to instead.

    Appending is not landing. ``at`` decides which line of a hash is live
    and it comes from the writing machine's wall clock: a clock set
    BACKWARDS — a dead RTC, a container with no NTP, a restored snapshot —
    stamps the write in the past, where it loses to the very line it was
    meant to supersede, and ``compact`` then deletes it as superseded with
    no audit trail. The ledger's cost model for a wrong clock is one line's
    ordering, never the hash, and it holds only while a verb that reports
    an outcome reads its own write back rather than trusting the append.

    Args:
        instance: The instance whose ledger is re-read.
        written: The lines just appended, keyed by hash.

    Returns:
        One entry per write that is not live, mapped to the line that is —
        ``None`` where the hash carries no line at all. Empty is the
        healthy case.
    """
    if not written:
        return {}
    live = ledger.load(instance.ledger_path)
    return {
        unit_hash: live.get(unit_hash)
        for unit_hash, entry in written.items()
        if live.get(unit_hash) != entry
    }


def mark(  # noqa: PLR0913 — the verb mirrors its CLI flags
    ctx: RunContext,
    url: str,
    status: Status,
    *,
    reason: str | None = None,
    path: str | None = None,
    needs: Need | None = None,
) -> str:
    """Heal one ledger entry through the sanctioned verb.

    A heal never erases what it does not correct: done heals carry the
    prior entry's path/title forward unless a new ``path`` overrides them.
    The attribution is the corpus's answer (:meth:`_Drain.owner_of`), like
    every other write's — a renamed item's heal lands under the live id,
    never the dead string the prior line spells. The owning item's derived
    frontmatter is refreshed in the same call, so a hand-written enrichment
    file is listed the moment its heal lands.

    A done heal takes custody of the page output it names: the file moves
    to the unit's own name and the line records that name
    (:meth:`_Drain.own_output`), so a unit healed by hand stands where
    every reader and every healing migration looks for it, whatever name
    the session wrote it under. A path naming no file is recorded as given.

    A unit is found by its canonical identity, or — failing that — by the
    exact key it was stored under: bad seeds and every media line
    are keyed on the URL verbatim (canonicalization failed, or never ran),
    so a canonical-only lookup could never reach them, and the contract
    forbids healing them by hand.

    Args:
        ctx: The run context.
        url: The unit's URL — canonicalized first, then matched verbatim.
        status: The corrected status.
        reason: The stated reason (required for manual/skipped).
        path: Output path, for done heals that wrote a file.
        needs: The needed capability, for waiting/blocked heals (defaults
            to the prior entry's).

    The heal is read back before it is reported: a line is only a
    correction once the ledger resolves its hash to it, and on a machine
    whose clock runs behind it does not (:func:`_writes_that_did_not_land`).

    Returns:
        A one-line confirmation.

    Raises:
        ValueError: No ledger entry exists for the URL, ``error`` was
            requested (errors are engine outcomes, not heals), the
            status/field combination violates the ledger schema, or the
            written line did not become the unit's live line.
    """
    if status is Status.ERROR:
        raise ValueError("mark cannot write 'error' — errors are engine outcomes, not heals")
    if reason is not None:
        # Session-typed reasons arrive with tabs and newlines; the ledger
        # schema is single-line, so the verb normalizes exactly as the
        # scrubber does for engine-produced reasons.
        reason = " ".join(reason.split()) or None
    drain = _Drain(ctx=ctx)
    try:
        canonical, _ = drain.identify(url)
    except ValueError:
        # The URL a bad seed was parked for cannot be canonicalized — that
        # is why it parked. The verbatim key is the only one it ever had.
        canonical = url
    prior = drain.entries.get(work_hash(canonical))
    if prior is None:
        prior = drain.entries.get(work_hash(url))
    if prior is None:
        raise ValueError(f"no ledger entry for {canonical!r} — mark heals existing state")
    # The attribution is asked of the corpus before the write, like every
    # other write path: a heal carried on the stored string re-records a
    # renamed item's unit under the dead id, and the superseded-output drop
    # below then searches a directory the rename moved away.
    drain.resolve_owners()
    written = path if path is not None else (prior.path if status is Status.DONE else None)
    custody = _custody(drain, prior, status, written)
    effective_path = custody.recorded
    healed = LedgerEntry(
        hash=prior.hash,
        url=prior.url,
        item=drain.owner_of(prior),
        kind=prior.kind,
        format=prior.format,
        status=status,
        # A stray --needs on a status that cannot carry it passes through
        # and fails schema validation loudly rather than being silently
        # dropped.
        needs=(needs or prior.needs) if status in (Status.WAITING, Status.BLOCKED) else needs,
        attempts=max(prior.attempts or 0, 1) if status is Status.BLOCKED else None,
        http_shared=prior.http_shared,
        engine="seed",  # stamped in record
        date=datetime.date.min,
        job=prior.job,
        via=prior.via,
        parent=prior.parent,
        depth=prior.depth,
        rerun=prior.rerun,
        path=effective_path,
        title=prior.title if status is Status.DONE and effective_path is not None else None,
        error=None,
        reason=reason,
    )
    stamped = drain.record(healed)
    # Before anything acts on the heal: an append that lost its hash is a
    # correction that did not happen, and dropping the superseded outputs
    # or refreshing the item's frontmatter on the strength of it would
    # write the heal's view of the world over state the ledger disagrees
    # with. The line stays in the file as the audit trail of the attempt.
    live = _writes_that_did_not_land(ctx.instance, {stamped.hash: stamped})
    if stamped.hash in live:
        resolves = live[stamped.hash]
        instead = "no line at all" if resolves is None else f"{resolves.status.value}"
        raise ValueError(
            f"the {status.value} line for {prior.url} ({prior.hash}) was appended but did "
            f"not take effect — the ledger still resolves that unit to {instead}. Ledger "
            "lines are ordered by the writing machine's wall clock, so a clock set BACKWARDS "
            "stamps the correction in the past, where it loses to the line it was meant to "
            "supersede and `compact` deletes it. Check this machine's clock, then mark again."
        )
    moved = custody.take()
    if status is Status.DONE and effective_path is not None:
        # A hand-written enrichment closed by mark is one of the unit's own
        # outputs, so it supersedes an earlier kind's exactly as a drained
        # one does. This is the prescribed route out of a redetection whose
        # corrected fetch parks (a scanned PDF, no extractor); without the
        # drop the item keeps two files for one unit and serves the stale
        # pre-correction view to the digest and query layers forever.
        _drop_superseded_outputs(ctx.instance, healed, effective_path, drivers=ctx.drivers)
    # The heal's own line included: the drain's map is the ledger as of this
    # write, so a heal that completes an item flips its status in the same call.
    # Every item the corpus says owns the unit is refreshed, not the one the
    # line names: a shared URL completes two items at once, and a renamed
    # item's line names an id with no file to refresh at all.
    drain.resolve_owners()
    owed = drain.owed()
    for item_id in drain.owners.get(prior.hash, (prior.item,)):
        refresh_item_frontmatter(
            ctx.instance, item_id, entries=drain.entries, owners=drain.owners, owed=owed
        )
    drain.close_ledger()
    return f"marked {prior.url} ({prior.hash}) {status.value}{moved}"


@dataclass(frozen=True, slots=True, kw_only=True)
class _Custody:
    """The path a heal records, and the move of its file there, where one is due."""

    recorded: str | None
    moves: tuple[Path, Path] | None = None
    written: str | None = None

    def take(self) -> str:
        """Move the file to the recorded name; the confirmation's word on it, if it moved."""
        if self.moves is None:
            return ""
        source, destination = self.moves
        destination.parent.mkdir(parents=True, exist_ok=True)
        source.replace(destination)
        return f" · {self.written} moved to {self.recorded}, the unit's own name"


def _custody(drain: _Drain, prior: LedgerEntry, status: Status, path: str | None) -> _Custody:
    """What a heal naming ``path`` records, and the move a done heal makes first.

    ``path`` is session-typed, so it is held inside the instance root before
    anything is read, let alone moved.
    """
    root = drain.ctx.instance.root
    stays = _Custody(recorded=path)
    if status is not Status.DONE or path is None or resolve_repo_path(root, path) is None:
        return stays
    source = root / path
    if not source.is_file():
        return stays
    destination = drain.own_output(prior, source)
    if destination == source:
        return stays
    return _Custody(
        recorded=str(destination.relative_to(root)),
        moves=(source, destination),
        written=path,
    )


def live_item(instance: Instance, item_id: str, *, claim: str) -> str:
    """The live corpus item ``item_id`` names, asked exactly as the readers ask.

    The trailing-shortid rule (:func:`_dir_owner`), so an id whose slug a
    rename rewrote still names its item — the readers resolve it the same
    way. Whitespace is refused however the id resolves: a whole pasted
    list of ids taken as one argument ends in a real id, so the blob's
    trailing shortid resolves and the whole paste lands as one write no
    item can ever claim — while the session reads the work as done.
    Existence is the only claim checked; a corpus file that exists but
    cannot be read is seeding's to report.

    Args:
        instance: The instance.
        item_id: The id as the verb was given it.
        claim: What the verb does for an existing item, for the refusal
            — the clause after the id it could not find.

    Returns:
        The live id: ``item_id`` itself, or the renamed item it resolves to.

    Raises:
        ValueError: No live item answers to ``item_id``.
    """
    live = {path.stem for path in instance.corpus_dir.glob("*/*.md")}
    owner = _dir_owner(item_id, live)
    if any(map(str.isspace, item_id)) or owner not in live:
        shown = " ".join(item_id.split())
        if len(shown) > _SHOWN_ID_MAX:
            shown = f"{shown[:_SHOWN_ID_MAX]}…"
        raise ValueError(f"no corpus item {shown!r} — {claim}")
    return owner


def record_pass(ctx: RunContext, item_id: str, stage: str) -> str:
    """Record a stage completion in ``state/passes.jsonl``.

    "Ran and promoted nothing" must be distinguishable from "never ran" —
    hence a record even when a pass changed nothing. The item's derived
    frontmatter is refreshed in the same call — a pass often follows
    session-written enrichment the engine never saw.

    Args:
        ctx: The run context.
        item_id: The corpus item the pass covered.
        stage: One of harvest / digest / wiki.

    Returns:
        A one-line confirmation.

    Raises:
        ValueError: Unknown stage, or no corpus item under ``item_id``.
    """
    if stage not in _PASS_STAGES:
        options = ", ".join(sorted(_PASS_STAGES))
        raise ValueError(f"stage must be one of {options}, got {stage!r}")
    # The record names the id as given, not the item it resolves to: a
    # pass on a pre-rename id still records, and its readers resolve it
    # the same way the check here did. The refresh goes to the live item
    # — the id as given may name no corpus file at all.
    live = live_item(ctx.instance, item_id, claim="a pass records a stage for an existing item")
    record: dict[str, str | int] = {
        "stage": stage,
        "item": item_id,
        "date": ctx.today().isoformat(),
        "at": ctx.now().isoformat(),
    }
    if stage == "harvest":
        record["rules"] = HARVEST_RULES_VERSION
    path = ctx.instance.passes_path
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    refresh_item_frontmatter(ctx.instance, live)
    return f"recorded {stage} pass for {item_id}"


def compact(ctx: RunContext) -> str:
    """Compact the ledger to the latest line per hash, and a requeued unit's landing."""
    removed = ledger.compact(ctx.instance.ledger_path)
    noun = "line" if removed == 1 else "lines"
    return f"compacted: {removed} superseded {noun} removed"
