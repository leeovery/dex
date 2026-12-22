"""An instance's git: THE one place the engine commits, merges and pushes for a run.

Every call is unattended: git and what it starts can ask at no terminal,
each call has a time limit, and a lock another process holds for a moment
is waited out. What git answers is a value where a caller acts on it (a
conflict, a push that did not land) and one exception, carrying git's own
words, everywhere else. Reading history stays with :mod:`dex_engine.gitread`.

Paths are strings relative to the instance's root, as git spells them, and
are always taken literally: ``*`` and ``:`` are characters in a name. A
repository of its own inside the instance (a clone, a worktree) is not the
instance's content, and is neither listed nor committed.
"""

import contextlib
import datetime
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath

from dex_engine.gitread import git_output
from dex_engine.origin import origin_url

__all__ = [
    "Change",
    "Git",
    "GitError",
    "Merge",
    "MergeOutcome",
    "PathState",
    "Push",
    "PushOutcome",
    "RemoteBranches",
]


class GitError(RuntimeError):
    """Git could not do what was asked; ``said`` is git's own account of why."""

    def __init__(self, command: str, said: str) -> None:
        """Say which git command failed, and what it said."""
        super().__init__(f"git {command}: {said}")
        self.said = said


class _OutOfTimeError(GitError):
    """Git was stopped at its time limit."""


class PathState(StrEnum):
    """What is uncommitted about one path; a rename is a deletion and an addition."""

    MODIFIED = "modified"
    ADDED = "added"
    DELETED = "deleted"
    UNTRACKED = "untracked"
    UNMERGED = "unmerged"


@dataclass(frozen=True, slots=True, kw_only=True)
class Change:
    """One uncommitted path, and when it last changed if it is still on disk."""

    path: str
    state: PathState
    changed_at: datetime.datetime | None


class MergeOutcome(StrEnum):
    """How bringing in the upstream's commits ended."""

    CURRENT = "current"
    MERGED = "merged"
    CONFLICTED = "conflicted"


@dataclass(frozen=True, slots=True, kw_only=True)
class Merge:
    """A merge's outcome, with the unmerged paths when it conflicted.

    ``set_aside`` is where files of the owner's now are that git ignores and
    the merge had a different file for:
    ``cache/set-aside/<when>/<the path each was at>``.
    """

    outcome: MergeOutcome
    conflicts: tuple[str, ...] = ()
    set_aside: tuple[str, ...] = ()


class PushOutcome(StrEnum):
    """How a push ended."""

    PUSHED = "pushed"
    MOVED = "moved"
    UNREACHABLE = "unreachable"


@dataclass(frozen=True, slots=True, kw_only=True)
class Push:
    """A push's outcome, and what git said about it."""

    outcome: PushOutcome
    said: str


@dataclass(frozen=True, slots=True, kw_only=True)
class RemoteBranches:
    """The branches the origin holds, and which of them is its default, where it says."""

    names: frozenset[str]
    default: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class _Upstream:
    """Where a branch's commits come from and go to: the same name on its remote."""

    remote: str
    ref: str
    tracking: str


@dataclass(frozen=True, slots=True, kw_only=True)
class _Write:
    """One path a merge writes: the index entry it has and gets, ``None`` for no file.

    An entry is git's ``<mode> <blob>``.
    """

    path: str
    before: str | None
    after: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class _Plan:
    """A merge worked out before it is run: what it will write, and what was there.

    ``writes`` is ``None`` from a git too old to say. ``already`` are the
    paths uncommitted beforehand, ``absent`` those written that had no file on
    disk, and ``set_aside`` maps where each file moved out of the merge's way
    was to where it is.
    """

    writes: tuple[_Write, ...] | None
    already: frozenset[str]
    absent: frozenset[str]
    set_aside: dict[str, str]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Finished:
    """One git process that ran to its end."""

    code: int
    out: str
    err: str

    @property
    def said(self) -> str:
        words = "\n".join(text for text in (self.err.strip(), self.out.strip()) if text)
        return words or f"exited {self.code}"


# A push or a merge moves whole videos through LFS, and a commit or a status
# may hash them.
_LONG_LIMIT = 3600
_FETCH_LIMIT = 600
_SIGN_LIMIT = 60
_ASK_LIMIT = 60
# Between asking a git that ran out of time to stop, which lets it remove its
# own lock files, and killing whatever is left of it.
_STOP_GRACE = 5
_STOP_POLL = 0.05

_LOCK_WAIT = 0.5
_LOCK_RETRIES = 60
_LOCK_HELD = re.compile(r"Unable to create '[^\n]*\.lock': File exists")

# A porcelain push's line for a ref that did not land: `rejected` is git's own
# word for a remote that moved, `remote rejected` is the remote's.
_REFUSED = re.compile(r"^!\t.*\t\[(rejected|remote rejected)\](?: \((.*)\))?$", re.MULTILINE)
# The remote's reasons when another push landed while this one was in flight.
_OVERTAKEN = ("incorrect old value", "cannot lock ref")

_LINK_MODE = "160000"
# What the index takes as an instruction to drop a path.
_NO_ENTRY = f"0 {'0' * 40}"
_SET_ASIDE = "cache/set-aside"

_COMMITTED = re.compile(r"^\[.*? ([0-9a-f]{40})\] ", re.MULTILINE)
_IDENTITY = re.compile(r"(.*) <(.*)> (\d+ [+-]\d+)")

_CONFLICT_BLOCK = re.compile(
    rb"^<{7}(?=[ \r\n]).*?^>{7}(?=[ \r\n]|\Z)[^\n]*", re.MULTILINE | re.DOTALL
)
# How much of a file git reads to call it binary.
_BINARY_PROBE = 8000

# A command line holds only so much, and a pass may commit thousands of paths.
_PATHS_PER_CALL = 500


class Git:
    """The git repository an instance is, written to unattended."""

    def __init__(
        self,
        root: Path,
        *,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(datetime.UTC),
    ) -> None:
        """Work on the repository whose top is ``root``.

        Args:
            root: The instance's root.
            sleep: How to wait for a lock another process holds.
            now: The clock that names where a merge sets files aside.
        """
        self._root = root
        self._sleep = sleep
        self._now = now

    # -- what is uncommitted -------------------------------------------------

    def changes(self, paths: Iterable[str] | None = None) -> tuple[Change, ...]:
        """Every uncommitted path, or those at or under ``paths``.

        Asked for everything, a file any ignore rule matches is not listed. A
        file named in ``paths`` is listed whatever ignores it, and a
        directory is read by the instance's own ``.gitignore`` alone: an
        owner's rules for their machine must not hide what the engine wrote.
        """
        asked = None if paths is None else list(paths)
        states: dict[str, PathState] = {}
        for code, path in self._uncommitted(asked):
            # A repository inside this one.
            if path.endswith("/"):
                continue
            # A file dropped from the index but still on disk is listed
            # twice, as deleted and as untracked.
            dropped = states.get(path) is PathState.DELETED and code == _UNTRACKED
            states[path] = PathState.MODIFIED if dropped else _state(code)
        return tuple(
            Change(path=path, state=state, changed_at=_changed_at(self._root / path))
            for path, state in states.items()
        )

    def _uncommitted(self, paths: list[str] | None) -> Iterator[tuple[str, str]]:
        """Each uncommitted path after git's two-letter code for it."""
        status = ["status", "--porcelain=v1", "-z", "--no-renames", "--ignore-submodules=all"]
        if paths is None:
            yield from _coded(self._must([*status, "--untracked-files=all"]))
            return
        for pathspecs in _pathspecs(paths):
            yield from _coded(self._must([*status, "--untracked-files=no", *pathspecs]))
        directories = [path for path in paths if _is_directory(self._root / path)]
        files = [path for path in paths if not _is_directory(self._root / path)]
        others = ["ls-files", "-z", "--others"]
        for query, asked in (
            (others, files),
            ([*others, "--exclude-per-directory=.gitignore"], directories),
        ):
            for pathspecs in _pathspecs(asked):
                for path in _nul_split(self._must([*query, *pathspecs])):
                    yield _UNTRACKED, path

    def unmerged(self) -> tuple[str, ...]:
        """The paths a merge left in conflict that nobody has resolved."""
        return tuple(change.path for change in self.changes() if change.state is PathState.UNMERGED)

    def conflict_marked(self, paths: Iterable[str]) -> tuple[str, ...]:
        """Which of ``paths`` are text files that still hold a conflict's markers.

        Only the opening and closing pair counts: ``=======`` alone is a
        markdown heading's underline.
        """
        return tuple(path for path in paths if _blocks(_text(self._root / path)))

    # -- committing ----------------------------------------------------------

    def commit(self, message: str, paths: Iterable[str] | None = None) -> str | None:
        """Commit ``paths``, or everything in the tree, as it stands on disk.

        A path may be a directory, or one that is gone, whose deletion is
        committed; :meth:`changes` given the same paths lists what goes in.
        Whatever else is staged or changed stays as it is.

        Args:
            message: The commit message.
            paths: What to commit; ``None`` commits everything.

        Returns:
            The new commit, or ``None`` when there was nothing to commit.

        Raises:
            GitError: A merge is in progress, a path is unmerged, or git or a
                hook refused.
        """
        if self.merging():
            raise GitError("commit", "a merge is in progress, and is finished on its own")
        asked = None if paths is None else list(paths)
        changes = self.changes(asked)
        unmerged = [change.path for change in changes if change.state is PathState.UNMERGED]
        if unmerged:
            raise GitError("commit", f"still unmerged: {', '.join(unmerged)}")
        gone = [change.path for change in changes if change.state is PathState.DELETED]
        self._stage(
            [change.path for change in changes if change.state is not PathState.DELETED], gone
        )
        if asked is None:
            return self._commit_index(message)
        return self._commit_only(message, {change.path for change in changes}, gone)

    def _commit_index(self, message: str) -> str | None:
        links = [path for path, mode in self._staged().items() if mode == _LINK_MODE]
        if links:
            self._must(["reset", "--quiet", *_FROM_STDIN], stdin=_literals(links))
        return self._commit(message) if self._staged() else None

    def _commit_only(self, message: str, paths: set[str], gone: Collection[str]) -> str | None:
        staged = self._staged()
        ours = [path for path in staged if path in paths]
        if not ours:
            return None
        # Told which paths to commit, git takes each as it is on disk, so one
        # that is gone from the index but still there (a rename of case alone,
        # a file no longer tracked) can only go in with the whole index.
        if not any(os.path.lexists(self._root / path) for path in gone):
            return self._commit(message, ours)
        others = staged.keys() - paths
        if others:
            raise GitError(
                "commit",
                f"{', '.join(gone)}: deleted from the index and still on disk, which cannot be "
                f"committed while something else is staged: {', '.join(sorted(others))}",
            )
        return self._commit(message)

    def _commit(self, message: str, only: Collection[str] = ()) -> str:
        """Commit the index, or ``only`` some of it, and sign as the owner's config asks."""
        commit = ["commit", "--no-gpg-sign", "-m", message]
        if only:
            printed = self._must([*commit, "--only", *_FROM_STDIN], stdin=_literals(only))
        else:
            printed = self._must(commit)
        # Git's own report of the commit: the tip may be another process's by now.
        made = _COMMITTED.search(printed)
        return self._head() if made is None else self._signed(made[1])

    def _stage(self, present: Collection[str], gone: Collection[str]) -> None:
        """Stage each path as it is on disk, and each one gone as deleted."""
        for how, paths in ((["--force-remove"], gone), (["--add", "--remove"], present)):
            if paths:
                self._must(["update-index", *how, "-z", "--stdin"], stdin=_nul_joined(paths))

    def _staged(self) -> dict[str, str]:
        """Each path whose index entry differs from HEAD, and the mode staged for it."""
        printed = self._must(
            ["diff", "--cached", "--raw", "-z", "--no-renames", "--ignore-submodules=none"]
        )
        fields = _nul_split(printed)
        return {
            path: entry.split()[1] for entry, path in zip(fields[::2], fields[1::2], strict=True)
        }

    def _signed(self, commit: str) -> str:
        """``commit``, just made here, signed if the owner's config asks and signing works.

        Signed after it is made rather than as it is, so that a key that is
        locked, or an agent waiting for someone, costs a minute and leaves
        the unsigned commit whole: no lock is held while the signer runs.
        """
        wanted = git_output(self._root, ["config", "--type=bool", "--get", "commit.gpgSign"])
        if (wanted or "").strip() != "true":
            return commit
        headers, _, message = self._must(["cat-file", "commit", commit]).partition("\n\n")
        fields = [line.partition(" ")[::2] for line in headers.split("\n")]
        tree = next(value for name, value in fields if name == "tree")
        parents = [arg for name, value in fields if name == "parent" for arg in ("-p", value)]
        try:
            signed = self._must(
                ["commit-tree", "-S", *parents, tree],
                stdin=message,
                limit=_SIGN_LIMIT,
                env=_identities(fields),
            ).strip()
            # Only while the tip is still this commit: another process may
            # have committed on top of it.
            self._must(["update-ref", "-m", "commit: sign", "HEAD", signed, commit])
        except GitError:
            return commit
        return signed

    # -- merges --------------------------------------------------------------

    def merging(self) -> bool:
        """Whether a merge has been started and not finished."""
        return self._commit_at("MERGE_HEAD") is not None

    def finish_merge(self, message: str, resolved: Iterable[str]) -> str:
        """Commit the merge in progress, with the ``resolved`` paths as they are on disk.

        Git commits a merge whole, so whatever else is staged goes with it.

        Args:
            message: The commit message.
            resolved: The conflicted paths settled on disk, as
                :meth:`unmerged` names them; one that is gone is settled as
                deleted. Those already staged need no naming.

        Returns:
            The merge commit.

        Raises:
            GitError: No merge is in progress, a path is still unmerged or
                still holds conflict markers, or a hook refused. Nothing in
                conflict was staged as settled.
        """
        if not self.merging():
            raise GitError("commit", "no merge is in progress")
        settled = list(resolved)
        self._refuse_unsettled(settled)
        there = {path for path in settled if os.path.lexists(self._root / path)}
        self._stage(there, [path for path in settled if path not in there])
        return self._commit(message)

    def _refuse_unsettled(self, settled: Collection[str]) -> None:
        unmerged = [path for path in self.unmerged() if path not in settled]
        # The paths this merge left in conflict that were staged since.
        entries = _nul_split(self._must(["ls-files", "-z", "--resolve-undo"]))
        staged = dict.fromkeys(entry.partition("\t")[2] for entry in entries)
        marked = [path for path in settled if self._marked_by_us(path, _text(self._root / path))]
        marked += [
            path
            for path in staged
            if path not in settled and self._marked_by_us(path, self._blob(f":0:{path}"))
        ]
        problems = [
            f"{problem}: {', '.join(paths)}"
            for problem, paths in (
                ("still unmerged", unmerged),
                ("still holds conflict markers", marked),
            )
            if paths
        ]
        if problems:
            raise GitError("commit", "; ".join(problems))

    def _marked_by_us(self, path: str, content: bytes) -> bool:
        """Whether ``content`` holds a conflict that neither side's version of ``path`` quoted."""
        found = _blocks(content)
        return bool(found) and not found <= (
            _blocks(self._blob(f"HEAD:{path}")) | _blocks(self._blob(f"MERGE_HEAD:{path}"))
        )

    def _blob(self, name: str) -> bytes:
        """The blob ``name`` names, empty when there is none."""
        done = self._git(["cat-file", "blob", name])
        return os.fsencode(done.out) if done.code == 0 else b""

    # -- the remote ----------------------------------------------------------

    def has_origin(self) -> bool:
        """Whether the instance has an ``origin`` to fetch from and push to."""
        return origin_url(self._root) is not None

    def fetch(self) -> None:
        """Fetch the branch's remote; unreachable or not signed in is a ``GitError``."""
        self._must(["fetch", "--quiet", self._upstream().remote], limit=_FETCH_LIMIT)

    def merge(self) -> Merge:
        """Merge what was last fetched of the branch's upstream, whatever the owner's config says.

        Git takes a file it ignores for one nobody wants, so one the merge
        has a different file for is moved aside first, and reported.

        Raises:
            GitError: Git could not merge, as when a file with uncommitted
                changes is in the way or a merge commit is refused. What it
                had written by then is put back, and what was set aside
                returned. A file that is neither what was committed here nor
                what the merge writes is someone's work, or one git was half
                way through: it is left, and named.
        """
        tracking = self._upstream().tracking
        theirs = self._commit_at(tracking)
        if theirs is None or self._holds(theirs):
            return Merge(outcome=MergeOutcome.CURRENT)
        if self._commit_at("HEAD") is None:
            raise GitError("merge", "there is no commit here yet to merge into")
        if self.merging():
            raise GitError("merge", "an earlier merge is not finished")
        plan = self._plan(theirs)
        try:
            self._set_aside(plan)
            said = self._try_merge(theirs, tracking.removeprefix("refs/remotes/"))
        except BaseException:
            with contextlib.suppress(GitError, OSError):
                # A merge that stopped in conflict had finished writing.
                if not self._new_conflicts(plan):
                    self._put_back(plan)
            raise
        aside = tuple(plan.set_aside.values())
        if self._holds(theirs):
            self._sign_merge(theirs)
            return Merge(outcome=MergeOutcome.MERGED, set_aside=aside)
        conflicts = self._new_conflicts(plan)
        if conflicts:
            return Merge(outcome=MergeOutcome.CONFLICTED, conflicts=conflicts, set_aside=aside)
        try:
            left = self._put_back(plan)
        except (GitError, OSError) as e:
            still = [place for place in aside if os.path.lexists(self._root / place)]
            raise GitError(
                "merge",
                f"{said}\nwhat it wrote could not all be put back: {e}"
                + _naming("still set aside", still),
            ) from e
        raise GitError("merge", said + _naming("left as they are", left))

    def _holds(self, commit: str) -> bool:
        return self._git(["merge-base", "--is-ancestor", commit, "HEAD"]).code == 0

    def _new_conflicts(self, plan: _Plan) -> tuple[str, ...]:
        return tuple(path for path in self.unmerged() if path not in plan.already)

    def _try_merge(self, theirs: str, name: str) -> str:
        """Run the merge, and return what git said however it ended."""
        try:
            return self._git(
                [
                    "merge",
                    "--ff",
                    "--commit",
                    "--no-squash",
                    "--no-autostash",
                    "--no-rerere-autoupdate",
                    "--no-verify-signatures",
                    "--no-gpg-sign",
                    "-m",
                    f"Merge remote-tracking branch '{name}'",
                    theirs,
                ]
            ).said
        except _OutOfTimeError as e:
            return e.said

    def _sign_merge(self, theirs: str) -> None:
        """Sign the merge of ``theirs`` if it is the tip: not a fast-forward, nor a later commit."""
        head = self._head()
        parents = self._must(["rev-parse", f"{head}^@"]).split()
        if parents[1:] == [theirs]:
            self._signed(head)

    def _plan(self, theirs: str) -> _Plan:
        """Work out the merge of ``theirs`` without touching the tree or the index."""
        already = frozenset(change.path for change in self.changes())
        done = self._git(
            ["merge-tree", "--write-tree", "-z", "--name-only", "--no-messages", "HEAD", theirs]
        )
        merged = done.out.partition("\0")[0]
        # Both a merge with conflicts and a revision git can't merge exit 1.
        if done.code > 1 or not merged:
            return _Plan(writes=None, already=already, absent=frozenset(), set_aside={})
        writes = tuple(self._writes(merged))
        absent = frozenset(write.path for write in writes if not _is_file(self._root / write.path))
        return _Plan(writes=writes, already=already, absent=absent, set_aside={})

    def _writes(self, merged: str) -> Iterator[_Write]:
        fields = _nul_split(
            self._must(["diff-tree", "-r", "-z", "--raw", "--no-renames", "HEAD", merged])
        )
        for entry, path in zip(fields[::2], fields[1::2], strict=True):
            old_mode, new_mode, old_blob, new_blob, how = entry[1:].split()
            yield _Write(
                path=path,
                before=None if how == "A" else f"{old_mode} {old_blob}",
                after=None if how == "D" else f"{new_mode} {new_blob}",
            )

    def _set_aside(self, plan: _Plan) -> None:
        """Move the ignored files the merge would replace out of its way.

        A repository of its own that is ignored goes whole: git deletes that too.
        """
        incoming = {
            write.path: write.after
            for write in plan.writes or ()
            if write.before is None and write.after is not None
        }
        # One of ours may be where the merge needs a directory.
        ours = {_standing(self._root, path) for path in incoming} - {None}
        ignored = {
            path.removesuffix("/")
            for pathspecs in _pathspecs(sorted(filter(None, ours)))
            for path in _nul_split(
                self._must(
                    ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", *pathspecs]
                )
            )
        }
        same = self._on_disk_as({path: incoming[path] for path in ignored & incoming.keys()})
        when = self._now().strftime("%Y-%m-%dT%H%M%S.%fZ")
        for path in sorted(ignored - same):
            place = f"{_SET_ASIDE}/{when}/{path}"
            _move(self._root, path, place)
            plan.set_aside[path] = place

    def _put_back(self, plan: _Plan) -> list[str]:
        """Take back what a merge that did not go through wrote.

        Judged by content alone: a path is the merge's while it holds what
        the merge writes there, or holds nothing.

        Returns:
            The paths left as they are, because they hold something else.
        """
        if plan.writes is None:
            return [change.path for change in self.changes() if change.path not in plan.already]
        # A page deleted here and not committed is one the merge writes anew.
        absent = plan.absent | plan.set_aside.keys()
        writes = [
            write
            for write in plan.writes
            if write.path in absent or (write.before and write.path not in plan.already)
        ]
        if self.merging():
            # Never --abort, which takes whatever anyone staged with it.
            self._must(["merge", "--quit"])
        unstaged = self._unstage(writes)
        # A merge puts no file on disk for a link to another repository.
        writes = [
            write
            for write in writes
            if not any(
                (entry or "").startswith(_LINK_MODE) for entry in (write.before, write.after)
            )
        ]
        merges = self._on_disk_as({write.path: write.after for write in writes})
        ours = self._on_disk_as({write.path: write.before for write in writes})
        there = [write.path for write in writes if write.path not in absent]
        return [
            *self._take_away([write.path for write in writes if write.path in absent], merges),
            *self._restore([path for path in there if path not in ours], merges, unstaged),
            *self._return_set_aside(plan.set_aside),
        ]

    def _take_away(self, added: Iterable[str], merges: Collection[str]) -> list[str]:
        """Remove the files a merge wrote where none was, and return those holding others."""
        left = []
        for path in added:
            if path in merges:
                _remove(self._root, path)
            elif os.path.lexists(self._root / path):
                left.append(path)
        return left

    def _restore(
        self, changed: Iterable[str], merges: Collection[str], unstaged: Collection[str]
    ) -> list[str]:
        """Write HEAD's files back where a merge's are, and return the paths that hold others.

        They are written from the index, so one someone staged a change to is left.
        """
        gone, left = [], []
        for path in changed:
            free = path in merges or not os.path.lexists(self._root / path)
            (gone if free and path in unstaged else left).append(path)
        if gone:
            self._must(["checkout", "--quiet", *_FROM_STDIN], stdin=_literals(gone))
        return left

    def _return_set_aside(self, set_aside: Mapping[str, str]) -> list[str]:
        """Move each file back to where it was, and return the ones whose place is taken."""
        left = []
        for path, place in set_aside.items():
            if _standing(self._root, path) is None:
                _move(self._root, place, path)
            else:
                left.append(place)
        return left

    def _unstage(self, writes: Sequence[_Write]) -> set[str]:
        """Return the index entries the merge wrote to HEAD's; the paths that then have those."""
        printed = _nul_split(self._must(["ls-files", "-z", "--stage"]))
        entries = {}
        for line in printed:
            entry, _, path = line.partition("\t")
            entries[path] = entry.removesuffix(" 0")
        merged = {
            write.path: write.before or _NO_ENTRY
            for write in writes
            if entries.get(write.path) == write.after
        }
        if merged:
            self._must(["update-index", "-z", "--index-info"], stdin=_index_info(merged))
        return {
            write.path
            for write in writes
            if write.path in merged or entries.get(write.path) == write.before
        }

    def _on_disk_as(self, entries: Mapping[str, str | None]) -> set[str]:
        """The paths whose file on disk is what ``entries`` says, as git would store it."""
        expected = {path: entry for path, entry in entries.items() if entry is not None}
        if not expected:
            return set()
        with tempfile.TemporaryDirectory() as scratch:
            # An index of these alone, so git compares them, through the
            # filters each path has.
            env = {"GIT_INDEX_FILE": f"{scratch}/index"}
            self._must(["update-index", "-z", "--index-info"], stdin=_index_info(expected), env=env)
            self._git(["update-index", "-q", "--refresh"], env=env)
            differing = self._must(["diff-files", "-z", "--name-only"], env=env)
        return expected.keys() - _nul_split(differing)

    def push(self) -> Push:
        """Push the branch to its own name on its remote.

        ``UNREACHABLE`` is every way a push fails without the remote having
        judged it: no network, no sign-in, a connection or an LFS upload that
        failed part way, or no answer in time.

        Raises:
            GitError: The remote refused it for a reason of its own, such as
                a rule on the branch.
        """
        upstream = self._upstream()
        try:
            done = self._git(
                ["push", "--porcelain", "--no-follow-tags", upstream.remote, f"HEAD:{upstream.ref}"]
            )
        except _OutOfTimeError as e:
            return Push(outcome=PushOutcome.UNREACHABLE, said=e.said)
        if done.code == 0:
            return Push(outcome=PushOutcome.PUSHED, said=done.said)
        refused = _REFUSED.search(done.out)
        if refused is None:
            return Push(outcome=PushOutcome.UNREACHABLE, said=done.said)
        by, reason = refused.groups(default="")
        if by == "rejected" or reason.startswith(_OVERTAKEN):
            return Push(outcome=PushOutcome.MOVED, said=done.said)
        raise GitError("push", done.said)

    def unpushed(self) -> bool:
        """Whether there are commits here the last fetch or push did not see on the origin.

        Never when there is no origin to push them to.
        """
        if not self.has_origin() or self._commit_at("HEAD") is None:
            return False
        tracking = self._upstream().tracking
        if self._commit_at(tracking) is None:
            return True
        return bool(self._must(["rev-list", "--max-count=1", f"{tracking}..HEAD"]))

    def remote_branches(self) -> RemoteBranches | None:
        """The branches the origin holds now, or ``None`` when it can't be asked.

        Asks and brings nothing in: no commit, and no ref here, is changed.
        """
        try:
            done = self._git(
                ["ls-remote", "--symref", "origin", "HEAD", "refs/heads/*"], limit=_ASK_LIMIT
            )
        except _OutOfTimeError:
            return None
        if done.code != 0:
            return None
        lines = [line.partition("\t")[::2] for line in done.out.splitlines()]
        heads = "refs/heads/"
        names = frozenset(ref.removeprefix(heads) for _, ref in lines if ref.startswith(heads))
        named = [said.removeprefix(f"ref: {heads}") for said, ref in lines if ref == "HEAD"]
        return RemoteBranches(names=names, default=next(iter(names.intersection(named)), None))

    def check_branch(self) -> None:
        """Refuse a checkout the engine must not commit to and push from.

        Raises:
            GitError: No branch is checked out, or the one that is follows a
                branch of another name, onto which it would be pushed.
        """
        self._upstream()

    def _upstream(self) -> _Upstream:
        ref = (git_output(self._root, ["symbolic-ref", "--quiet", "HEAD"]) or "").strip()
        if not ref:
            raise GitError("symbolic-ref", "no branch is checked out")
        branch = ref.removeprefix("refs/heads/")
        remote = self._config(f"branch.{branch}.remote") or "origin"
        followed = (self._config(f"branch.{branch}.merge") or ref).removeprefix("refs/heads/")
        if followed != branch:
            raise GitError(
                "branch", f"{branch} is checked out and follows {followed} on {remote}, not itself"
            )
        return _Upstream(remote=remote, ref=ref, tracking=f"refs/remotes/{remote}/{branch}")

    def _config(self, key: str) -> str:
        return (git_output(self._root, ["config", "--get", key]) or "").strip()

    # -- history -------------------------------------------------------------

    def added_by(self, path: str) -> str | None:
        """Who added ``path``: the author of the commit that did, else git's configured user."""
        added = [
            "log",
            "--no-follow",
            "--no-show-signature",
            "--diff-filter=A",
            "--max-count=1",
            "--format=%an",
            "--",
            _literal(path),
        ]
        author = (git_output(self._root, added) or "").strip()
        return author or self._config("user.name") or None

    def _head(self) -> str:
        return self._must(["rev-parse", "HEAD"]).strip()

    def _commit_at(self, revision: str) -> str | None:
        """The commit ``revision`` names, or ``None`` when it names none."""
        found = git_output(
            self._root, ["rev-parse", "--quiet", "--verify", f"{revision}^{{commit}}"]
        )
        return None if found is None else found.strip()

    # -- running git ---------------------------------------------------------

    def _must(
        self,
        args: Sequence[str],
        *,
        stdin: str | None = None,
        limit: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> str:
        done = self._git(args, stdin=stdin, limit=limit, env=env)
        if done.code != 0:
            raise GitError(args[0], done.said)
        return done.out

    def _git(
        self,
        args: Sequence[str],
        *,
        stdin: str | None = None,
        limit: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> _Finished:
        """Run git, again while another process holds a lock it needs."""
        limit = _LONG_LIMIT if limit is None else limit
        env = {**os.environ, **_UNATTENDED, **(env or {})}
        done = _run(self._root, args, stdin=stdin, limit=limit, env=env)
        for _ in range(_LOCK_RETRIES):
            if done.code == 0 or not _LOCK_HELD.search(done.err):
                break
            self._sleep(_LOCK_WAIT)
            done = _run(self._root, args, stdin=stdin, limit=limit, env=env)
        return done


def _run(
    root: Path, args: Sequence[str], *, stdin: str | None, limit: float, env: Mapping[str, str]
) -> _Finished:
    # Files, not pipes: a hook may leave a process behind holding what it was
    # given, and a pipe would keep us waiting for it after git is done.
    with (
        tempfile.TemporaryFile() as given,
        tempfile.TemporaryFile() as out,
        tempfile.TemporaryFile() as err,
    ):
        given.write(os.fsencode(stdin or ""))
        given.seek(0)
        try:
            # A session of its own leaves git, and any ssh it starts, no
            # terminal to ask at, and lets a call out of time be stopped with
            # its children.
            child = subprocess.Popen(  # noqa: S603 — engine-built args, no shell
                ["git", "-C", str(root), *_CONFIG, *args],  # noqa: S607 — git resolves via PATH like every dev tool
                stdin=given,
                stdout=out,
                stderr=err,
                env=env,
                start_new_session=True,
            )
        except OSError as e:
            raise GitError(args[0], str(e)) from e
        try:
            code = child.wait(limit)
        except subprocess.TimeoutExpired as e:
            _stop(child)
            raise _OutOfTimeError(args[0], f"did not finish within {limit} seconds") from e
        except BaseException:
            _stop(child)
            raise
        out.seek(0)
        err.seek(0)
        return _Finished(
            code=code, out=os.fsdecode(out.read()), err=err.read().decode("utf-8", "replace")
        )


# A file the other machine added stays where it put it, even when its
# directory was renamed here, so a merge writes no path neither side has.
_CONFIG = (
    *("-c", "merge.directoryRenames=false"),
    # A commit is reported by its whole id.
    *("-c", "core.abbrev=40"),
)

_UNATTENDED = {
    "GIT_TERMINAL_PROMPT": "0",
    # Set but empty, so git tries no askpass window of the owner's.
    "GIT_ASKPASS": "",
    "SSH_ASKPASS_REQUIRE": "never",
    "GCM_INTERACTIVE": "never",
    "GIT_EDITOR": "true",
    # Status refreshes the index as it reads, and would hold the lock another
    # process's commit needs.
    "GIT_OPTIONAL_LOCKS": "0",
    # Media LFS cannot download stays as its pointer, which commits as the
    # same file, where failing would stop a merge half way through the tree.
    "GIT_LFS_SKIP_DOWNLOAD_ERRORS": "1",
    # Git's messages are read here, in English.
    "LC_ALL": "C",
}


def _stop(child: subprocess.Popen[bytes]) -> None:
    """Stop git and everything it started, which may outlive it."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(child.pid, signal.SIGTERM)
        for _ in range(round(_STOP_GRACE / _STOP_POLL)):
            child.poll()
            # Raises once nothing of the group is left.
            os.killpg(child.pid, 0)
            time.sleep(_STOP_POLL)
        os.killpg(child.pid, signal.SIGKILL)
    child.wait()


_UNTRACKED = "??"


def _coded(status: str) -> Iterator[tuple[str, str]]:
    for entry in _nul_split(status):
        yield entry[:2], entry[3:]


def _state(code: str) -> PathState:
    if code == _UNTRACKED:
        return PathState.UNTRACKED
    if "U" in code or code in {"AA", "DD"}:
        return PathState.UNMERGED
    if "D" in code:
        return PathState.DELETED
    return PathState.ADDED if "A" in code else PathState.MODIFIED


def _changed_at(path: Path) -> datetime.datetime | None:
    try:
        return datetime.datetime.fromtimestamp(path.lstat().st_mtime, datetime.UTC)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _is_directory(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _is_file(path: Path) -> bool:
    return os.path.lexists(path) and not _is_directory(path)


def _naming(what: str, paths: Collection[str]) -> str:
    return f"\n{what}: {', '.join(paths)}" if paths else ""


def _standing(root: Path, path: str) -> str | None:
    """What is on disk at ``path``, or the file standing where it needs a directory."""
    for part in (*reversed(PurePosixPath(path).parents[:-1]), PurePosixPath(path)):
        if _is_file(root / part):
            return str(part)
    return path if os.path.lexists(root / path) else None


def _move(root: Path, path: str, to: str) -> None:
    try:
        (root / to).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(root / path, root / to)
    except OSError as e:
        raise GitError("merge", f"{path} could not be moved to {to}: {e}") from e
    _prune(root, path)


def _remove(root: Path, path: str) -> None:
    (root / path).unlink(missing_ok=True)
    _prune(root, path)


def _prune(root: Path, path: str) -> None:
    """Remove the directories that losing the file at ``path`` left empty."""
    for directory in PurePosixPath(path).parents[:-1]:
        try:
            (root / directory).rmdir()
        except OSError:
            return


def _identities(headers: Iterable[tuple[str, str]]) -> dict[str, str]:
    """The environment that has git make a commit as whoever made the one with ``headers``."""
    env = {}
    for who, line in headers:
        found = _IDENTITY.fullmatch(line) if who in {"author", "committer"} else None
        if found:
            name, email, date = found.groups()
            of = f"GIT_{who.upper()}"
            env |= {f"{of}_NAME": name, f"{of}_EMAIL": email, f"{of}_DATE": f"@{date}"}
    return env


def _index_info(entries: Mapping[str, str]) -> str:
    return _nul_joined(f"{entry}\t{path}" for path, entry in entries.items())


def _literal(path: str) -> str:
    return f":(literal){path}"


_FROM_STDIN = ("--pathspec-from-file=-", "--pathspec-file-nul")


def _literals(paths: Iterable[str]) -> str:
    """Pathspecs for the paths, as ``_FROM_STDIN`` has a command read them."""
    return _nul_joined(map(_literal, paths))


def _nul_joined(lines: Iterable[str]) -> str:
    return "".join(f"{line}\0" for line in lines)


def _nul_split(printed: str) -> list[str]:
    return printed.split("\0")[:-1]


def _pathspecs(paths: Iterable[str]) -> Iterator[list[str]]:
    """The pathspec arguments naming ``paths``, a command's worth at a time.

    No paths is no command at all: git reads an empty pathspec as everything.
    """
    literal = [_literal(path) for path in paths]
    for start in range(0, len(literal), _PATHS_PER_CALL):
        yield ["--", *literal[start : start + _PATHS_PER_CALL]]


def _text(path: Path) -> bytes:
    """A text file's content; nothing for one that is binary, or is not a file there."""
    try:
        with path.open("rb") as f:
            head = f.read(_BINARY_PROBE)
            return b"" if b"\0" in head else head + f.read()
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return b""


def _blocks(content: bytes) -> set[bytes]:
    """Each run of ``content`` from a conflict's opening marker to its closing one."""
    return set(_CONFLICT_BLOCK.findall(content))
