"""dex-sync: pin-aware engine sync — step 0 of every dex-run session.

Flow::

    1. read .dex-engine-pin → check the latest release (git ls-remote --tags)
    2. newer release? → bump the pin, RE-EXEC sync at the new tag
       (majors auto-apply too — the always-migratable commitment — announcing
       loudly)
    3. run pending migrations (new code, before anything else touches state),
       then read which directives the instance has yet to complete
    4. refresh engine-managed machinery from the running — pinned — version's
       bundled template: CLAUDE.md, .claude/skills/dex-*,
       .claude/dex-contract.md, bin/dex, .gitattributes (CLAUDE.md waits
       while git history does not hold what it would replace; the README,
       lens.md and every other instance-owned file are never touched)
    5. on a Mac whose Claude Code someone connected, move it onto the shared
       dex server once its anchor is pinned to this release, or keep its job
       loaded once moved (never fatal; a failure is filed as an engine
       issue, and a failed move waits a day before the same release tries
       it again)
    6. render the sync report (one surface): the pending directives for the
       run to perform after its pull, the lens check's note when lens.md
       still holds the seed's placeholder lines or will not read as text,
       what step 5 did, whatever a read of the chat clients' own configs
       says about this instance's reach into chat, and, when step 4 changed
       CLAUDE.md, the contract or a skill, a closing line that ends the run
       in progress, since that run began with the instructions it replaced

``.dex-engine-pin`` is one line at the instance root — ``<tag> <commit>`` —
committed, instance-owned: sync writes its *value* — it is not a
synced-template file. The commit is the tag's peeled commit, and it is what
the shim launches by: uv treats a full commit as immutable and never
re-resolves it, where a tag costs a release lookup on every launch. A pin
that carries no commit yet (written by an older sync) gains one at the next
successful release check.
Bootstrap: the first tag-aware sync pins that sync's own release. Until any
release tag exists (pre-first-tag), sync runs migrations + template sync
without pinning and the shim keeps tracking main; the same holds when the
running engine is newer than every release. A failed release check (offline,
remote unreachable) is a note on the report, never a dead instance — the
next sync retries.

Mint cuts releases and changelogs — human-invoked, never the engine; this
command only consumes them. Rollback is editing the pin line.

Run from the instance root: dex-sync (or bin/dex sync).
"""

import argparse
import datetime
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Protocol

from dex_engine import directives, migrations
from dex_engine.directives import Directive
from dex_engine.lens import read_lens
from dex_engine.migrations import AppliedMigration
from dex_engine.pin import PIN_FILE, pin_fields, read_pin, read_pin_commit, write_pin
from dex_engine.pipeline import issues
from dex_engine.pipeline.types import Config, Instance, parse_version
from dex_engine.render import surfaces
from dex_engine.serve.connect import Switch, connect_gaps, switch_code, switch_issue
from dex_engine.template import bundled_template
from dex_engine.version import engine_version

__all__ = [
    "PIN_FILE",
    "REPO_URL",
    "Refresh",
    "Release",
    "ReleaseChannel",
    "ReleaseCheckError",
    "SyncResult",
    "build_parser",
    "check_pin",
    "main",
    "read_pin",
    "read_pin_commit",
    "release_tags",
    "run_sync",
    "switch_row",
    "sync",
    "write_pin",
]

REPO_URL = "https://github.com/leeovery/dex"
# uvx otherwise takes the newest interpreter on the machine, and onnxruntime
# (faster-whisper's dependency) can trail a new CPython by months with no
# wheels. instance/dex carries the same literal; a shim test holds them equal.
ENGINE_PYTHON = "3.14"


# What a bumped pin re-executes at the new tag unless the caller resumes itself.
_RESUME = ("dex-sync",)


class ReleaseCheckError(RuntimeError):
    """The release check could not reach or read the remote's tags."""


@dataclass(frozen=True, slots=True, kw_only=True)
class ReleaseChannel:
    """The seams between sync and the world outside the instance.

    ``ls_remote`` lists the remote's tags (raw ``git ls-remote --tags``
    output); ``execute`` replaces this process with the given argv. Both are
    injected so the bootstrap/bump/re-exec flow is testable without a
    network or a process boundary.
    """

    repo_url: str = REPO_URL
    ls_remote: Callable[[str], str]
    execute: Callable[[list[str]], None]


class Switcher(Protocol):
    """Moves this machine's Claude Code onto the shared dex server; never raises."""

    def __call__(
        self, root: Path, *, engine_version: str, now: Callable[[], datetime.datetime]
    ) -> Switch | None:
        """Switch for the instance at ``root``, as the running engine, by sync's clock."""
        ...


def _git_ls_remote(repo_url: str) -> str:
    try:
        completed = subprocess.run(  # noqa: S603 — engine-built args, no shell
            ["git", "ls-remote", "--tags", repo_url],  # noqa: S607 — git resolves via PATH like every dev tool
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise ReleaseCheckError(f"git ls-remote --tags {repo_url}: {e}") from e
    return completed.stdout


def _exec_argv(argv: list[str]) -> None:
    """Replace this process with ``argv`` — the production re-exec seam."""
    os.execvp(argv[0], argv)  # noqa: S606 — re-exec at the new tag IS the mechanism


def default_channel() -> ReleaseChannel:
    """The production channel: real git, real process replacement."""
    return ReleaseChannel(repo_url=REPO_URL, ls_remote=_git_ls_remote, execute=_exec_argv)


# ---------------------------------------------------------------------------
# Pin file
# ---------------------------------------------------------------------------


def check_pin(pin: str) -> None:
    """Refuse a pin that names no release.

    Raises:
        ValueError: ``pin`` is not a release tag.
    """
    try:
        parse_version(pin)
    except ValueError as e:
        raise ValueError(
            f"{PIN_FILE} holds {pin!r}, which is not a release tag — repair the pin "
            "line (rollback is editing it)"
        ) from e


# ---------------------------------------------------------------------------
# Release discovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Release:
    """One release on the remote: its tag, the tag's version, and its commit."""

    tag: str
    version: tuple[int, ...]
    commit: str


def release_tags(listing: str) -> list[Release]:
    """Parse ``git ls-remote --tags`` output into releases.

    Only version-shaped tags (``v0.2.1`` / ``0.2.1``) are releases; other
    tags (e.g. an instance's standing ``inbox`` release) are ignored. A
    release's commit is its peeled ``^{}`` line where the listing has one:
    an annotated tag's own line names the tag object, which uv accepts as a
    ref but builds a second, separate environment for. A lightweight tag
    has no peeled line and its own line already names the commit.
    """
    found: dict[str, Release] = {}
    for raw_line in listing.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        sha, _, ref = line.partition("\t")
        if not ref.startswith("refs/tags/"):
            continue
        name = ref.removeprefix("refs/tags/")
        tag = name.removesuffix("^{}")
        if tag in found and name == tag:
            continue  # the tag's own line never overrides its peeled one
        try:
            version = parse_version(tag)
        except ValueError:
            continue
        found[tag] = Release(tag=tag, version=version, commit=sha)
    return list(found.values())


def _check_releases(channel: ReleaseChannel, notes: list[str]) -> list[Release] | None:
    """The remote's release tags; ``None`` when the check itself failed."""
    try:
        listing = channel.ls_remote(channel.repo_url)
    except ReleaseCheckError as e:
        notes.append(
            f"release check failed ({e}) — proceeding on the current pin/version; "
            "the next sync retries"
        )
        return None
    return release_tags(listing)


# ---------------------------------------------------------------------------
# Pin settlement: bump + re-exec, bootstrap, or proceed
# ---------------------------------------------------------------------------


def _settle_pin(  # noqa: PLR0913 — pin settlement reads every seam: pin, tags, version, channel, resume, echo
    root: Path,
    *,
    pin: str | None,
    tags: list[Release],
    running_version: str,
    channel: ReleaseChannel,
    resume: tuple[str, ...],
    echo: Callable[[str], None],
    notes: list[str],
) -> bool:
    """Settle the pin against the remote's releases; True means re-exec'd as ``resume``.

    The pin is bumped *before* the re-exec, deliberately: if the exec fails,
    the pin already names the new tag and the next shim run lands there.
    """
    if not tags:
        if pin is None:
            notes.append(
                "no release tags on the remote yet — running unpinned, tracking main "
                "(pre-first-release)"
            )
        else:
            notes.append(
                f"pinned {pin}, but the remote lists no release tags — pin left alone; "
                "check the remote"
            )
        return False
    latest = max(tags, key=lambda release: release.version)
    if pin is not None:
        pin_version = parse_version(pin)
        if latest.version <= pin_version:
            _carry_commit(root, pin=pin, tags=tags, notes=notes)
            return False
        _announce(
            echo, current=pin, latest_tag=latest.tag, major=latest.version[0] > pin_version[0]
        )
        write_pin(root, latest.tag, latest.commit)
        channel.execute(_reexec_argv(channel.repo_url, latest.tag, resume=resume, previous=pin))
        return True
    running = parse_version(running_version)
    if latest.version > running:
        _announce(
            echo,
            current=f"unpinned, engine {running_version}",
            latest_tag=latest.tag,
            major=latest.version[0] > running[0],
        )
        write_pin(root, latest.tag, latest.commit)
        channel.execute(_reexec_argv(channel.repo_url, latest.tag, resume=resume, previous=None))
        return True
    own = next((release for release in tags if release.version == running), None)
    if own is not None:
        write_pin(root, own.tag, own.commit)
        notes.append(f"first tag-aware sync — pinned this engine's own release {own.tag}")
    else:
        notes.append(
            f"running engine {running_version} is newer than the latest release "
            f"{latest.tag} — left unpinned until it is released"
        )
    return False


def _carry_commit(root: Path, *, pin: str, tags: list[Release], notes: list[str]) -> None:
    """Give a current pin the commit its tag names, where it lacks or mislays it.

    A pin written before commits were recorded launches by tag — a release
    lookup on every launch — until this rewrites it. The commit follows the
    tag: what the remote says the tag points at is what the pin says, so a
    tag that moved is corrected here too. A pin whose tag the remote no
    longer lists is left as it is.
    """
    release = next((candidate for candidate in tags if candidate.tag == pin), None)
    if release is None or read_pin_commit(root) == release.commit:
        return
    write_pin(root, pin, release.commit)
    notes.append(
        f"pin now records {pin}'s commit ({release.commit[:12]}) — launches no longer "
        "resolve the tag over the network"
    )


def _announce(echo: Callable[[str], None], *, current: str, latest_tag: str, major: bool) -> None:
    if major:
        banner = "=" * 68
        echo(banner)
        echo(f"MAJOR ENGINE UPGRADE: {current} → {latest_tag}")
        echo("Auto-applying — the always-migratable commitment. Migrations")
        echo("run before anything touches state; review the sync report closely.")
        echo(banner)
    echo(
        f"engine release {latest_tag} available (currently {current}) — "
        "bumping the pin and re-running sync at the new tag"
    )


def _reexec_argv(
    repo_url: str, tag: str, *, resume: tuple[str, ...], previous: str | None
) -> list[str]:
    argv = ["uvx", "--python", ENGINE_PYTHON, "--from", f"git+{repo_url}@{tag}", *resume]
    if previous is not None:
        argv += ["--previous-pin", previous]
    return argv


# ---------------------------------------------------------------------------
# Template sync — the machinery refresh dex-new also uses
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Refresh:
    """What one template sync did to an instance.

    ``changed`` describes every write and removal. ``held`` says why
    CLAUDE.md was left as it stands, and is ``None`` when sync wrote it or
    it was already current. ``instructions`` says whether any of those
    writes or removals touched what a session loads as its instructions:
    CLAUDE.md, the contract, or a synced skill. ``rewritten`` is the paths
    of those written, so it is empty where the only change was a removal.
    """

    changed: list[str]
    held: str | None = None
    instructions: bool = False
    rewritten: tuple[str, ...] = ()


def _git_uncommitted(path: Path) -> str | None:
    """Why git history may not hold ``path`` as it stands; ``None`` when it does.

    Whatever ``git status`` lists for the path (an edit, staged or not, an
    untracked or an ignored file) is content no commit holds. A git that
    cannot answer, outside a repository or absent altogether, vouches for
    nothing either.
    """
    try:
        done = subprocess.run(  # noqa: S603 — engine-built args, no shell
            [  # noqa: S607 — git resolves via PATH like every dev tool
                "git",
                "--no-optional-locks",
                "-C",
                str(path.parent),
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--ignored",
                "--",
                path.name,
            ],
            capture_output=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return f"git cannot say whether it is committed ({e})"
    if done.returncode != 0:
        said = done.stderr.decode("utf-8", "replace").strip().partition("\n")[0]
        return f"git cannot say whether it is committed ({said or f'exit {done.returncode}'})"
    return "it has uncommitted changes" if done.stdout.strip() else None


def _is_removal(change: str) -> bool:
    """Whether one of a refresh's change descriptions is a removal, not a written path."""
    return change.startswith("removed ")


def _write_if_changed(root: Path, dest: Path, content: str, changed: list[str]) -> None:
    if dest.exists() and dest.read_text(encoding="utf-8") == content:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding="utf-8")
    changed.append(str(dest.relative_to(root)))


def _take_over(
    root: Path,
    dest: Path,
    content: str,
    changed: list[str],
    uncommitted: Callable[[Path], str | None],
) -> str | None:
    """Write an engine-owned file an owner may have written into; say why when it waits.

    Overwriting loses nothing only while git history holds what it
    replaces, so a copy that differs and that git cannot vouch for stays
    as it stands until its edit is committed.
    """
    if dest.exists() and dest.read_text(encoding="utf-8") != content:
        reason = uncommitted(dest)
        if reason is not None:
            rel = dest.relative_to(root)
            return (
                f"left {rel} untouched: {reason}. Sync overwrites it only once git history "
                "holds what it would replace, so the next sync after a commit takes it over"
            )
    _write_if_changed(root, dest, content, changed)
    return None


def _copy_tree(
    root: Path, src_dir: Traversable, dest_dir: Path, changed: list[str], *, owned: bool = False
) -> None:
    for item in src_dir.iterdir():
        dest = dest_dir / item.name
        if item.is_dir():
            if owned:
                _converge_shape(root, dest, changed, to_dir=True)
            _copy_tree(root, item, dest, changed, owned=owned)
        elif item.is_file():
            if owned:
                _converge_shape(root, dest, changed, to_dir=False)
            _write_if_changed(root, dest, item.read_text(encoding="utf-8"), changed)


def _converge_shape(root: Path, dest: Path, changed: list[str], *, to_dir: bool) -> None:
    """Clear what stands at ``dest`` when its shape contradicts the template's.

    A release may replace a synced file with a same-named directory, or
    fold a directory down to one file. Inside a ``dex-*`` skill the
    template is authoritative — the rule pruning already applies — so the
    conflicting entry is removed, reported as a machinery change, and the
    copy that follows writes the template's shape. Without this the sync
    itself died: ``mkdir`` over the standing file raised
    ``FileExistsError``, and ``read_text`` over the standing directory its
    own ``OSError``. A symlink is unlinked rather than followed, so
    whatever it pointed at is left alone — pruning's rule here too.
    """
    if to_dir:
        # A symlink resolving to a real directory keeps its shape; a file,
        # a symlink to one, or a dangling symlink does not.
        conflict = (dest.is_symlink() or dest.exists()) and not dest.is_dir()
        noun = "directory"
    else:
        conflict = dest.is_dir()
        noun = "file"
    if not conflict:
        return
    if dest.is_dir() and not dest.is_symlink():
        shutil.rmtree(dest)
    else:
        dest.unlink()
    changed.append(f"removed {dest.relative_to(root)} (template ships a {noun} here now)")


def sync(
    root: Path,
    template: Traversable | None = None,
    *,
    uncommitted: Callable[[Path], str | None] = _git_uncommitted,
) -> Refresh:
    """Refresh engine-managed machinery from the bundled instance template.

    Copies ``CLAUDE.md``, ``.claude/skills/dex-*`` (recursively),
    ``.claude/dex-contract.md``, ``bin/dex`` (kept executable), and
    ``.gitattributes`` — and REMOVES any ``dex-*`` skill directory the
    template no longer ships (the ``dex-`` namespace under
    ``.claude/skills`` is engine-owned; a retired skill left in place would
    keep loading its stale procedure in sessions). CLAUDE.md is the same in
    every instance, but an owner may have written into one: a copy that
    differs is overwritten only once git history holds it, so an
    uncommitted edit is never destroyed and a committed one stays
    recoverable. Also ensures the gitignored ``cache/`` directory exists —
    every render receipt goes through it, and a pre-existing instance never
    scaffolded. Instance-owned files (the README, ``lens.md``, content,
    ``.dex-engine-pin``, non-``dex-`` skills) are never touched. ``dex-new``
    calls this directly to seed a fresh instance.

    Args:
        root: The instance root.
        template: The template tree; ``None`` uses the running engine's
            bundled copy (which is what "sync copies from the bundled
            template of the running — pinned — version" means).
        uncommitted: Why git history may not hold a file as it stands, or
            ``None`` when it does. Asked only about a CLAUDE.md that
            differs from the template's.

    Returns:
        The refresh: why CLAUDE.md was left as it stands, when it was,
        whether the instructions a session loads changed and which of them
        were written, and the change descriptions. Those are paths
        (relative to ``root``) that were written because they differed,
        plus ``removed <path>`` entries for retired skills, for files a
        synced ``dex-*`` skill no longer carries, and for entries cleared
        because the template's shape changed (a file where it now ships a
        directory, or the reverse).
    """
    tpl = template if template is not None else bundled_template()
    # Ensured here, not only at scaffold: a migrated pre-existing instance
    # never went through dex-new, and the per-item procedure renders every
    # receipt through cache/receipt.json — the session's own write, which
    # cannot create the directory for itself. Idempotent, never a reported
    # change (gitignored ephemera, not machinery).
    (root / "cache").mkdir(exist_ok=True)
    changed: list[str] = []
    held = _refresh_instructions(root, tpl, changed, uncommitted)
    instructions = bool(changed)
    rewritten = tuple(change for change in changed if not _is_removal(change))
    _write_if_changed(
        root, root / "bin" / "dex", (tpl / "dex").read_text(encoding="utf-8"), changed
    )
    (root / "bin" / "dex").chmod(0o755)
    _write_if_changed(
        root,
        root / ".gitattributes",
        (tpl / "gitattributes").read_text(encoding="utf-8"),
        changed,
    )
    return Refresh(changed=changed, held=held, instructions=instructions, rewritten=rewritten)


def _refresh_instructions(
    root: Path,
    tpl: Traversable,
    changed: list[str],
    uncommitted: Callable[[Path], str | None],
) -> str | None:
    """Refresh what a session loads as its instructions: the skills, CLAUDE.md, the contract.

    Returns why CLAUDE.md was left as it stands, or ``None`` when it was
    written or already current.
    """
    template_skills: set[str] = set()
    for skill in (tpl / "skills").iterdir():
        if skill.is_dir():
            template_skills.add(skill.name)
            dest = root / ".claude" / "skills" / skill.name
            engine_owned = skill.name.startswith("dex-")
            # The synced dex-* skill mirrors the template exactly — shape
            # included: a same-named file where the template now ships a
            # directory (or the reverse) is converged, not crashed on. A
            # file the template dropped would otherwise keep loading its
            # stale procedure in every session, forever. Only the dex-*
            # directories sync owns are converged and pruned.
            _copy_tree(root, skill, dest, changed, owned=engine_owned)
            if engine_owned:
                _prune_tree(root, skill, dest, changed)
    _remove_retired_skills(root, template_skills, changed)
    held = _take_over(
        root,
        root / "CLAUDE.md",
        (tpl / "CLAUDE.md").read_text(encoding="utf-8"),
        changed,
        uncommitted,
    )
    _write_if_changed(
        root,
        root / ".claude" / "dex-contract.md",
        (tpl / "dex-contract.md").read_text(encoding="utf-8"),
        changed,
    )
    return held


def _prune_tree(root: Path, src_dir: Traversable, dest_dir: Path, changed: list[str]) -> None:
    """Remove whatever ``dest_dir`` holds that ``src_dir`` no longer carries.

    Called only inside ``dex-*`` skill directories, which are engine-owned
    whole — nothing instance-owned can live in one. A symlink is unlinked
    rather than followed, so whatever it pointed at is left alone.
    """
    if not dest_dir.is_dir():
        return
    keep = {item.name for item in src_dir.iterdir()}
    subdirs = {item.name for item in src_dir.iterdir() if item.is_dir()}
    for existing in sorted(dest_dir.iterdir()):
        if existing.name not in keep:
            if existing.is_dir() and not existing.is_symlink():
                shutil.rmtree(existing)
            else:
                existing.unlink()
            changed.append(f"removed {existing.relative_to(root)} (retired skill file)")
        elif existing.name in subdirs and existing.is_dir() and not existing.is_symlink():
            _prune_tree(root, src_dir / existing.name, existing, changed)


def _remove_retired_skills(root: Path, template_skills: set[str], changed: list[str]) -> None:
    skills_dir = root / ".claude" / "skills"
    if not skills_dir.is_dir():
        return
    for existing in sorted(skills_dir.iterdir()):
        if (
            existing.is_dir()
            and existing.name.startswith("dex-")
            and existing.name not in template_skills
        ):
            if existing.is_symlink():
                # rmtree refuses symlinks; unlink drops the link and leaves
                # whatever it pointed at alone.
                existing.unlink()
            else:
                shutil.rmtree(existing)
            changed.append(f"removed .claude/skills/{existing.name} (retired engine skill)")


# ---------------------------------------------------------------------------
# The full sync flow
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class SyncResult:
    """What one sync did and found, with the report that says so.

    Attributes:
        report: The rendered sync report.
        pin: The release the instance is pinned at, or ``None`` unpinned.
        previous_pin: The pin the re-execution moved from, or ``None`` when
            this sync did not follow one.
        applied: The migrations this sync applied, each with what it
            skipped and found odd.
        directives: The directives still to be performed, in order.
        instructions_changed: Whether anything a session loads as its
            instructions was written or removed.
        instructions: Those written, as paths relative to the root.
        lens_note: Why ``lens.md`` reads as general knowledge, when it is
            there and does.
        connect_gaps: What stands between the instance and each client's chat.
        switch: What moving Claude Code onto the shared server did, or
            ``None`` where there was nothing to say.
        notes: Everything else the report says, a line each.
        release_check: Why the release check settled nothing, also among
            ``notes``: the remote did not answer, or lists no release.
        held: Why CLAUDE.md was left as it stands, also among ``notes``.
        filing: What filing a failed switch did, also among ``notes``.
    """

    report: str
    pin: str | None
    previous_pin: str | None
    applied: tuple[AppliedMigration, ...]
    directives: tuple[Directive, ...]
    instructions_changed: bool
    instructions: tuple[str, ...]
    lens_note: str | None
    connect_gaps: tuple[dict[str, str], ...]
    switch: Switch | None
    notes: tuple[str, ...]
    release_check: str | None = None
    held: str | None = None
    filing: tuple[str, ...] = ()


def run_sync(  # noqa: PLR0913 — the seams are the signature: clocks, version, channel, echo, template, git, switch, gh
    instance: Instance,
    *,
    running_version: str,
    today: Callable[[], datetime.date],
    now: Callable[[], datetime.datetime],
    channel: ReleaseChannel,
    echo: Callable[[str], None],
    template: Traversable | None = None,
    previous_pin: str | None = None,
    resume: tuple[str, ...] = _RESUME,
    migrate: Callable[[Path], list[AppliedMigration]] | None = None,
    shipped: Sequence[Directive] | None = None,
    uncommitted: Callable[[Path], str | None] = _git_uncommitted,
    switch: Switcher = switch_code,
    gh: issues.GhRunner = issues.gh_runner,
) -> SyncResult | None:
    """Run the sync flow (pin check → migrations → template → switch → report) at ``instance.root``.

    Args:
        instance: The instance.
        running_version: The running engine's version (injected).
        today: Injected date clock.
        now: Injected UTC write-instant clock — migrations that seed ledger
            lines stamp it, so their writes order against another machine's.
        channel: Release-check and re-exec seams.
        echo: Where progress and the loud major announcement go (print in
            production) — distinct from the returned report.
        template: Template override for tests; ``None`` uses the bundled one.
            The lens check reads the seed's placeholder lines from it too.
        previous_pin: Set by the re-exec after a pin bump (via
            ``--previous-pin``) so the report can show the transition.
        resume: The entry point the re-exec runs at the new tag, and its
            arguments. ``--previous-pin`` and the old pin follow them
            whenever there was one, so whatever resumes must take it.
        migrate: Migration-runner override for tests; ``None`` runs the
            shipped migrations via :func:`dex_engine.migrations.run_pending`.
        shipped: Directive-set override for tests; ``None`` reads the
            engine's own directives against ``state/directives.jsonl``.
        uncommitted: The git seam behind CLAUDE.md's guard (see
            :func:`sync`); the default asks git.
        switch: Moves this machine's Claude Code onto the shared dex
            server; never raises. Handed ``running_version`` and ``now``,
            which a failed move is remembered by.
        gh: The ``gh`` seam a failed switch is filed through.

    Returns:
        What the sync did, with its rendered report, or ``None`` when this
        process re-exec'd onto a newer tag (only observable through a fake
        ``execute`` seam — the production seam never returns).

    Raises:
        ValueError: The pin line is not a release tag, or state is invalid.
        RuntimeError: A migration, the applied-migrations log, or the
            completed-directives log failed.
    """
    root = instance.root
    notes: list[str] = []
    pin = read_pin(root)
    pin_line = pin_fields(root)
    if pin is not None:
        check_pin(pin)
    tags = _check_releases(channel, notes)
    if tags is not None and _settle_pin(
        root,
        pin=pin,
        tags=tags,
        running_version=running_version,
        channel=channel,
        resume=resume,
        echo=echo,
        notes=notes,
    ):
        return None
    unsettled = None if tags else notes[-1]
    if migrate is not None:
        applied = migrate(root)
    else:
        applied = migrations.run_pending(root, today=today, now=now, engine_version=running_version)
    waiting = directives.pending(root, shipped)
    tpl = template if template is not None else bundled_template()
    refresh = sync(root, template=tpl, uncommitted=uncommitted)
    notes.extend(
        change if _is_removal(change) else f"refreshed: {change}" for change in refresh.changed
    )
    if refresh.held is not None:
        notes.append(refresh.held)
    if refresh.changed or pin_fields(root) != pin_line:
        notes.append("review + commit the refreshed files and the pin")
    switched = switch(root, engine_version=running_version, now=now)
    filing: list[str] = []
    if switched is not None and switched.reason is not None:
        failure = switch_issue(
            switched.reason, error=switched.error, engine_version=running_version
        )
        filing = _file_switch(instance, failure, version=running_version, today=today, gh=gh)
        notes.extend(filing)
    settled = read_pin(root)
    lens_note = read_lens(instance, tpl).note
    gaps = connect_gaps(root)
    payload = _report_payload(
        pin=settled,
        previous=previous_pin,
        applied=applied,
        waiting=waiting,
        machinery_changes=len(refresh.changed),
        instructions_changed=refresh.instructions,
        lens=lens_note,
        switch=switched,
        connect=gaps,
        notes=notes,
    )
    return SyncResult(
        report=surfaces.render("sync-report", payload),
        pin=settled,
        previous_pin=previous_pin,
        applied=tuple(applied),
        directives=tuple(waiting),
        instructions_changed=refresh.instructions,
        instructions=refresh.rewritten,
        lens_note=lens_note,
        connect_gaps=tuple(gaps),
        switch=switched,
        notes=tuple(notes),
        release_check=unsettled,
        held=refresh.held,
        filing=tuple(filing),
    )


def _file_switch(
    instance: Instance,
    failure: issues.Filable,
    *,
    version: str,
    today: Callable[[], datetime.date],
    gh: issues.GhRunner,
) -> list[str]:
    """File a failed switch as an engine issue; what the filer did, as report notes.

    Nobody reads a scheduled sync's report, so the issue is how the failure
    reaches anyone. A config that will not read leaves the owner's
    ``report_issues`` unknown, so nothing is filed, and the sync goes on.
    """
    try:
        enabled = Config.load(instance.config_path).report_issues
    except (OSError, ValueError) as e:
        return [f"the shared dex server switch's failure was not filed: {e}"]
    filing = issues.file_reports(
        [failure],
        enabled=enabled,
        state_dir=instance.state_dir,
        engine_version=version,
        today=today,
        gh=gh,
    )
    return filing.notes


def _report_payload(  # noqa: PLR0913 — the report's shape is its parameters
    *,
    pin: str | None,
    previous: str | None,
    applied: list[AppliedMigration],
    waiting: list[Directive],
    machinery_changes: int,
    instructions_changed: bool,
    lens: str | None,
    switch: Switch | None,
    connect: list[dict[str, str]],
    notes: list[str],
) -> dict[str, object]:
    migrations_payload: list[dict[str, object]] = [
        {
            "number": one.number,
            "intent": one.intent,
            "actions": list(one.report.actions),
            "skipped": [{"what": s.what, "why": s.why} for s in one.report.skipped],
            "anomalies": list(one.report.anomalies),
        }
        for one in applied
    ]
    payload: dict[str, object] = {
        "migrations": migrations_payload,
        "machinery_changes": machinery_changes,
    }
    if waiting:
        payload["directives"] = [
            {"number": directive.number, "intent": directive.intent} for directive in waiting
        ]
    if lens is not None:
        payload["lens"] = lens
    if switch is not None:
        payload["switch"] = switch_row(switch)
    if connect:
        payload["connect"] = connect
    if pin is not None:
        payload["pin"] = pin
        if previous is not None and previous != pin:
            payload["previous"] = previous
            if _is_major_bump(previous, pin):
                payload["major"] = True
    if notes:
        payload["notes"] = notes
    if instructions_changed:
        payload["instructions_changed"] = True
    return payload


def switch_row(switch: Switch) -> dict[str, str]:
    """The switch's outcome as the report's payload carries it."""
    row = {"result": str(switch.result)}
    if switch.reason is not None:
        row["reason"] = str(switch.reason)
    if switch.error is not None:
        row["error"] = switch.error
    return row


def _is_major_bump(previous: str, pin: str) -> bool:
    """Whether the pin transition crossed a major version.

    ``--previous-pin`` arrives from argv, so an unparseable value reads as
    not-major rather than failing the report the re-exec exists to render.
    """
    try:
        return parse_version(pin)[0] > parse_version(previous)[0]
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# CLI — parse, build, call; zero business logic
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """The argparse tree: dex-sync takes no operational flags."""
    parser = argparse.ArgumentParser(
        prog="dex-sync",
        description="Sync engine-managed machinery into the instance at cwd: "
        "pin check, migrations, template refresh, sync report.",
    )
    parser.add_argument(
        "--previous-pin",
        default=None,
        help="internal: set by the re-exec after a pin bump so the report shows the transition",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    """Parse, build the seams, run the sync flow from the instance at cwd."""
    args = build_parser().parse_args(argv)
    instance = Instance(root=Path.cwd())
    try:
        result = run_sync(
            instance,
            running_version=engine_version(),
            today=datetime.date.today,
            now=lambda: datetime.datetime.now(datetime.UTC),
            channel=default_channel(),
            echo=print,
            previous_pin=args.previous_pin,
        )
    except (OSError, ValueError, RuntimeError) as e:
        sys.exit(f"dex-sync: {e}")
    if result is not None:
        report = result.report
        sys.stdout.write(report if report.endswith("\n") else report + "\n")


if __name__ == "__main__":
    main()
