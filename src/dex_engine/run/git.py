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
import copy
import datetime
import hashlib
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Self

from dex_engine.gitread import git_output
from dex_engine.origin import origin_url

__all__ = [
    "Change",
    "Git",
    "GitError",
    "Lfs",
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


class Lfs(StrEnum):
    """Whether git-lfs takes in the files this clone gives it."""

    SET_UP = "set up"
    UNSET = "on the machine, and not set up in the clone"
    ABSENT = "not on the machine"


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
class _Plan:
    """A merge worked out before the tree or the index is touched.

    ``commit`` is what HEAD is to move to, ``None`` for a merge that
    conflicts, and ``tree`` what the merge puts on disk, ``None`` from a git
    too old to say. Of the paths that changes, ``kept`` hold a file of
    someone's already and ``gone`` hold nothing. ``aside`` maps where each
    ignored file in the way goes to where it was.
    """

    head: str
    theirs: str
    message: str
    commit: str | None
    tree: str | None
    kept: frozenset[str]
    gone: frozenset[str]
    aside: Mapping[str, str]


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
_NO_FILE = ("000000", _LINK_MODE)
_SET_ASIDE = "cache/set-aside"
_MERGE_TRIES = 3
# Git's exit for a command line it does not know: what a git before 2.38 makes
# of `merge-tree --write-tree`.
_USAGE = 129

_COMMITTED = re.compile(r"^\[.*? ([0-9a-f]{40})\] ", re.MULTILINE)
_IDENTITY = re.compile(r"(.*) <(.*)> (\d+ [+-]\d+)")

_UNMERGED = "still unmerged"
_MARKED = "still holds conflict markers"
_WHOLE = "for git-lfs, which is not set up here to take it in"
_CONFLICT_BLOCK = re.compile(
    rb"^<{7}(?=[ \r\n]).*?^>{7}(?=[ \r\n]|\Z)[^\n]*", re.MULTILINE | re.DOTALL
)
_LFS_POINTER = b"version https://git-lfs"
# As if no filter were set for the files git-lfs holds. One that names a
# program that is not there fails whatever git command meets such a file.
_NO_LFS_FILTER = {
    "filter.lfs.clean": "",
    "filter.lfs.smudge": "",
    "filter.lfs.process": "",
    "filter.lfs.required": "false",
}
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
        self._without_lfs = False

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

    # -- git-lfs -------------------------------------------------------------

    def lfs(self) -> Lfs:
        """Whether git-lfs would take in a file committed now."""
        if self._without_lfs or self._git(["lfs", "version"]).code != 0:
            return Lfs.ABSENT
        # A filter git is not told to require is one it does without when it fails.
        required = git_output(self._root, ["config", "--type=bool", "--get", "filter.lfs.required"])
        filtered = self._config("filter.lfs.clean") and (required or "").strip() == "true"
        return Lfs.SET_UP if filtered else Lfs.UNSET

    def set_up_lfs(self) -> None:
        """Set git-lfs up in this clone alone.

        Raises:
            GitError: It could not be, or not all of it.
        """
        self._must(["lfs", "install", "--local"])

    def without_lfs(self) -> Self:
        """This repository as a machine with no git-lfs can still work on it.

        A clone git-lfs was once set up in has its filter in the config and
        its hooks in place, and each fails there, whatever it is asked.
        """
        other = copy.copy(self)
        other._without_lfs = True  # noqa: SLF001 — its own class
        return other

    def stored_whole(self, paths: Iterable[str]) -> frozenset[str]:
        """Which of ``paths`` are git-lfs's to hold, and would be committed whole as things stand.

        A file that is a pointer already goes in as one, whatever is set up.
        """
        whole = {path for path in self.for_lfs(paths) if _is_whole(self._root / path)}
        return frozenset() if not whole or self.lfs() is Lfs.SET_UP else frozenset(whole)

    def for_lfs(self, paths: Iterable[str]) -> list[str]:
        """Those of ``paths`` the instance's attributes give git-lfs to hold."""
        asked = _nul_joined(paths)
        if not asked:
            return []
        fields = _nul_split(self._must(["check-attr", "-z", "--stdin", "filter"], stdin=asked))
        return [path for path, _, value in zip(*(iter(fields),) * 3, strict=True) if value == "lfs"]

    def unstage(self, paths: Collection[str]) -> None:
        """Put the index back to HEAD's version of ``paths``, each left as it is on disk."""
        if paths:
            self._must(["reset", "--quiet", *_FROM_STDIN], stdin=_literals(paths))

    def _refuse_whole(self, paths: Iterable[str]) -> None:
        whole = self.stored_whole(paths)
        if whole:
            raise GitError("commit", f"{_WHOLE}: {', '.join(sorted(whole))}")

    # -- committing ----------------------------------------------------------

    def commit(self, message: str, paths: Iterable[str] | None = None) -> str | None:
        """Commit ``paths``, or everything in the tree, as it stands on disk.

        A path may be a directory, or one that is gone, whose deletion is
        committed; :meth:`changes` given the same paths lists what goes in.
        Whatever else is staged or changed stays as it is. Nothing git-lfs is
        to hold goes in but as its pointer: history keeps a video for good.

        Args:
            message: The commit message.
            paths: What to commit; ``None`` commits everything.

        Returns:
            The new commit, or ``None`` when there was nothing to commit.

        Raises:
            GitError: A merge is in progress, a path is unmerged, one would be
                committed whole that is for git-lfs (:meth:`stored_whole`), or
                git or a hook refused.
        """
        if self.merging():
            raise GitError("commit", "a merge is in progress, and is finished on its own")
        asked = None if paths is None else list(paths)
        changes = self.changes(asked)
        unmerged = [change.path for change in changes if change.state is PathState.UNMERGED]
        if unmerged:
            raise GitError("commit", f"still unmerged: {', '.join(unmerged)}")
        gone = [change.path for change in changes if change.state is PathState.DELETED]
        present = [change.path for change in changes if change.state is not PathState.DELETED]
        self._refuse_whole(present)
        self._stage(present, gone)
        if asked is None:
            return self._commit_index(message)
        return self._commit_only(message, {change.path for change in changes}, gone)

    def _commit_index(self, message: str) -> str | None:
        self.unstage([path for path, mode in self._staged().items() if mode == _LINK_MODE])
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
        reported = _COMMITTED.search(printed)
        if reported is None:
            return self._head()
        made = reported[1]
        signed = self._signed(made)
        # Only while the tip is still this commit: another process may have
        # committed on top of it.
        if signed != made and self._moved_head(made, signed, "commit: sign"):
            return signed
        return made

    def _stage(self, present: Collection[str], gone: Collection[str]) -> None:
        """Stage each path as it is on disk, and each one gone as deleted."""
        for how, paths in ((["--force-remove"], gone), (["--add", "--remove"], present)):
            if paths:
                self._must(["update-index", *how, "-z", "--stdin"], stdin=_nul_joined(paths))
        self._stage_as_pointers(present)

    def _stage_as_pointers(self, staged: Iterable[str]) -> None:
        """Stage afresh those of ``staged`` that git-lfs holds, where it is set up.

        Git keeps what it has staged of a file unchanged on disk since, so
        one staged before git-lfs was set up would go in whole.
        """
        for_lfs = self.for_lfs(staged)
        if for_lfs and self.lfs() is Lfs.SET_UP:
            self._must(["add", "--renormalize", *_FROM_STDIN], stdin=_literals(for_lfs))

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
        """A signed copy of ``commit``, or itself if the owner doesn't sign or signing fails.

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
            return self._must(
                ["commit-tree", "-S", *parents, tree],
                stdin=message,
                limit=_SIGN_LIMIT,
                env=_identities(fields),
            ).strip()
        except GitError:
            return commit

    def _moved_head(self, was: str, to: str, why: str) -> bool:
        """Move HEAD from one commit to another, and say if it was still there to move."""
        return self._git(["update-ref", "-m", why, "HEAD", to, was]).code == 0

    # -- merges --------------------------------------------------------------

    def merging(self) -> bool:
        """Whether a merge has been started and not finished."""
        return self._commit_at("MERGE_HEAD") is not None

    def finish_merge(self, message: str, resolved: Iterable[str]) -> str:
        """Commit the merge in progress, with the ``resolved`` paths as they are on disk.

        Git commits a merge whole, so whatever else is staged goes with it,
        but for a file that would go in whole and is for git-lfs.

        Args:
            message: The commit message.
            resolved: The conflicted paths settled on disk, as
                :meth:`unmerged` names them; one that is gone is settled as
                deleted. Those already staged need no naming.

        Returns:
            The merge commit.

        Raises:
            GitError: No merge is in progress, a path is still unmerged, still
                holds conflict markers or would be committed whole that is for
                git-lfs, or a hook refused. Nothing in conflict was staged as
                settled.
        """
        if not self.merging():
            raise GitError("commit", "no merge is in progress")
        settled = list(resolved)
        self._refuse_unsettled(settled)
        there = {path for path in settled if os.path.lexists(self._root / path)}
        self._stage(there, [path for path in settled if path not in there])
        added = [
            path
            for path in self._staged_beside_the_merge()
            if path not in settled and os.path.lexists(self._root / path)
        ]
        self.unstage(self.stored_whole(added))
        self._stage_as_pointers(added)
        return self._commit(message)

    def _staged_beside_the_merge(self) -> list[str]:
        """The files staged that are as neither side of the merge in progress has them."""
        listing = ["diff-index", "--cached", "-z", "--name-only", "--diff-filter=d"]
        ours, theirs = (_nul_split(self._must([*listing, side])) for side in ("HEAD", "MERGE_HEAD"))
        return sorted({*ours} & {*theirs})

    def unsettled(self, resolved: Collection[str]) -> dict[str, str]:
        """What still keeps the merge in progress from being finished: each path, and why.

        ``resolved`` are the paths settled on disk, as :meth:`finish_merge`
        takes them.
        """
        found = dict.fromkeys(self.stored_whole(resolved), _WHOLE)
        found |= {path: _UNMERGED for path in self.unmerged() if path not in resolved}
        for path, quoted in self._quoted().items():
            content = _text(self._root / path) if path in resolved else self._blob(f":0:{path}")
            if not _blocks(content) <= quoted:
                found[path] = _MARKED
        return found

    def committed_in_conflict(self, paths: Iterable[str]) -> tuple[str, ...]:
        """Which of ``paths`` hold a conflict that this branch's last merge was committed with.

        One already in either side's page is a quotation, as it is to
        :meth:`finish_merge`.
        """
        merge = self._must(["rev-list", "--merges", "--first-parent", "--max-count=1", "HEAD"])
        if not merge.strip():
            return ()
        at = [f"{merge.strip()}{side}" for side in ("", "^1", "^2")]
        held = []
        for path in paths:
            merged, *sides = (_blocks(self._blob(f"{commit}:{path}")) for commit in at)
            if merged.difference(*sides) & _blocks(_text(self._root / path)):
                held.append(path)
        return tuple(held)

    def in_conflict(self) -> dict[str, tuple[str, ...]]:
        """Each path whatever stopped part way left in conflict, staged since or not.

        With each a mark of every conflict it quotes, for :meth:`still_marked`
        to know them by once git has forgotten there was one.
        """
        return {
            path: tuple(sorted(map(_mark_of, quoted))) for path, quoted in self._quoted().items()
        }

    def still_marked(self, quoted: Mapping[str, Collection[str]]) -> tuple[str, ...]:
        """Which files hold a conflict's markers, but for those ``quoted`` says each quotes.

        Only the opening and closing pair counts: ``=======`` alone is a
        markdown heading's underline.
        """
        return tuple(
            path
            for path, marks in quoted.items()
            if not {_mark_of(block) for block in _blocks(_text(self._root / path))} <= {*marks}
        )

    def _refuse_unsettled(self, settled: Collection[str]) -> None:
        found = self.unsettled(settled)
        problems = [
            f"{problem}: {', '.join(path for path, why in found.items() if why == problem)}"
            for problem in (_UNMERGED, _MARKED, _WHOLE)
            if problem in found.values()
        ]
        if problems:
            raise GitError("commit", "; ".join(problems))

    def _quoted(self) -> dict[str, set[bytes]]:
        """Each path the merge left in conflict, staged since or not, with the conflicts it quotes.

        Those are the ones already in either side's page, whatever it was
        called there.
        """
        quoted: dict[str, set[bytes]] = {}
        for line in _nul_split(self._must(["ls-files", "-z", "--unmerged", "--resolve-undo"])):
            entry, _, path = line.partition("\t")
            _, blob, stage = entry.split()
            sides = quoted.setdefault(path, set())
            if stage in {"2", "3"}:
                sides |= _blocks(self._blob(blob))
        return quoted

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

        The merge is made away from the tree, which only ever moves forward to
        it, whole or not at all. One that conflicts is run in the tree, and
        left there for :meth:`finish_merge`. Git takes a file it ignores for
        one nobody wants, so one the merge has a different file for is moved
        aside first, and reported.

        Raises:
            GitError: A merge is in progress, a path is unmerged,
                :meth:`check_branch` refuses, or git could not merge, as when
                a file with uncommitted changes is in the way. The tree is
                then as it was, but for a file that is neither what was
                committed here nor what the merge writes: that is someone's
                work, or one git was half way through, and is named.
        """
        aside: list[str] = []
        for _ in range(_MERGE_TRIES):
            plan = self._plan()
            aside += plan.aside if plan else ()
            merge = self._carry_out(plan) if plan else Merge(outcome=MergeOutcome.CURRENT)
            if merge:
                there = (place for place in aside if os.path.lexists(self._root / place))
                return replace(merge, set_aside=tuple(there))
        raise GitError("merge", "another commit landed here each time it was about to go in")

    def _plan(self) -> _Plan | None:
        """Work out the merge of the upstream, or ``None`` when HEAD holds it already."""
        tracking = self._upstream().tracking
        changes = self.changes()
        if self.merging():
            raise GitError("merge", "an earlier merge is not finished")
        unmerged = [change.path for change in changes if change.state is PathState.UNMERGED]
        if unmerged:
            raise GitError("merge", f"still unmerged: {', '.join(unmerged)}")
        theirs = self._commit_at(tracking)
        if theirs is None:
            return None
        head = self._head()
        if self._holds(head, theirs):
            return None
        message = f"Merge remote-tracking branch '{tracking.removeprefix('refs/remotes/')}'"
        return self._planned(head, theirs, message, {change.path for change in changes})

    def _planned(self, head: str, theirs: str, message: str, uncommitted: set[str]) -> _Plan:
        """Work out the merge of ``theirs`` into ``head``, and what stands on disk in its way."""
        commit, tree = self._worked_out(head, theirs, message)
        before, after = self._differing(head, tree) if tree else ({}, {})
        names = _names(self._root, before | after)
        own = {path for path, name in names.items() if name in uncommitted}
        if tree and not commit and (blocking := own | self._staged().keys()):
            # Git would refuse too, but by resetting the tree and applying
            # again all that was uncommitted, which a stop in between loses.
            raise GitError(
                "merge", f"it conflicts, and these are uncommitted: {', '.join(sorted(blocking))}"
            )
        added = {path: entry for path, entry in after.items() if path not in before}
        in_the_way, same = self._ignored(added, names)
        when = self._now().strftime("%Y-%m-%dT%H%M%S.%fZ")
        return _Plan(
            head=head,
            theirs=theirs,
            message=message,
            commit=commit,
            tree=tree,
            kept=frozenset(own | same),
            gone=frozenset(before.keys() - names.keys()),
            aside={f"{_SET_ASIDE}/{when}/{path}": path for path in in_the_way},
        )

    def _worked_out(self, head: str, theirs: str, message: str) -> tuple[str | None, str | None]:
        """What to move ``head`` to, and the tree that, or a merge that conflicts, puts on disk."""
        if self._holds(theirs, head):
            return theirs, theirs
        # Named as the merge in the tree names them, so that a conflict's
        # markers read the same in both.
        done = self._git(["merge-tree", "--write-tree", "--no-messages", "HEAD", theirs])
        tree = done.out.partition("\n")[0]
        if done.code == _USAGE:
            return None, None
        # What git can't merge at all exits 1 too, with no tree.
        if done.code == 1 and tree:
            return None, tree
        if done.code != 0:
            raise GitError("merge-tree", done.said)
        merge = ["commit-tree", "-p", head, "-p", theirs, tree]
        return self._signed(self._must(merge, stdin=message).strip()), tree

    def _differing(self, head: str, tree: str) -> tuple[dict[str, str], dict[str, str]]:
        """The files that are not the same in both, by path, with the index entry each has there.

        An entry is git's ``<mode> <blob>``. A link to another repository puts
        no file on disk.
        """
        fields = _nul_split(
            self._must(["diff-tree", "-r", "-z", "--raw", "--no-renames", head, tree])
        )
        before, after = {}, {}
        for entry, path in zip(fields[::2], fields[1::2], strict=True):
            old_mode, new_mode, old_blob, new_blob, _ = entry[1:].split()
            for side, mode, blob in ((before, old_mode, old_blob), (after, new_mode, new_blob)):
                if mode not in _NO_FILE:
                    side[path] = f"{mode} {blob}"
        return before, after

    def _ignored(
        self, added: Mapping[str, str], names: Mapping[str, str]
    ) -> tuple[list[str], set[str]]:
        """The ignored files where others are to be ``added``, and those the same as what is.

        A repository of its own that is ignored goes whole: git deletes that too.
        """
        standing = {names[path] for path in added.keys() & names.keys()}
        listing = ["ls-files", "-z", "--others", "--ignored", "--exclude-standard"]
        ignored = {
            path.removesuffix("/")
            for pathspecs in _pathspecs(sorted(standing))
            for path in _nul_split(self._must([*listing, *pathspecs]))
        }
        same = self._on_disk_as({path: added[path] for path in ignored & added.keys()})
        return sorted(ignored - same), same

    def _carry_out(self, plan: _Plan) -> Merge | None:
        """Run the merge planned, or ``None`` when HEAD had moved from where it starts.

        Whatever stops git or this process, how it ended is read from HEAD and
        the index, and a merge that went through is never undone.
        """
        try:
            for place, path in plan.aside.items():
                _move(self._root, path, place)
            said = self._run_merge(plan)
            merge = self._ended(plan)
            left = "" if merge else self._put_right(plan)
        except BaseException:
            with _uninterrupted(), contextlib.suppress(GitError, OSError):
                if self._ended(plan) is None:
                    self._put_right(plan)
            raise
        if merge is None and self._head() == plan.head:
            raise GitError("merge", said + left)
        return merge

    def _run_merge(self, plan: _Plan) -> str:
        """Run git's merge without the owner's options for it, and return what it said."""
        branch = self._upstream().ref.removeprefix("refs/heads/")
        config = ["-c", f"branch.{branch}.mergeOptions="]
        merge = ["merge", "--no-autostash", "--no-verify-signatures"]
        if plan.commit:
            merge += ["--ff-only", plan.commit]
        else:
            config += ["-c", "core.hooksPath=/dev/null"]
            merge += ["--no-commit", "--no-ff", "--no-rerere-autoupdate", "-m", plan.message]
            merge.append(plan.theirs)
        try:
            said = self._git([*config, *merge]).said
        except _OutOfTimeError as e:
            said = e.said
        # Nothing to settle after all: HEAD had moved, or git was too old to
        # say so beforehand.
        if not plan.commit and self.merging() and not self.unmerged():
            self._commit(plan.message)
        return said

    def _ended(self, plan: _Plan) -> Merge | None:
        """How the merge went through, or ``None`` when it did not.

        Where git was stopped with only its last step to take, this takes it.
        """
        if self._holds("HEAD", plan.commit or plan.theirs):
            return Merge(outcome=MergeOutcome.MERGED)
        if plan.commit:
            moved = self._staged_whole(plan.head, plan.commit) and self._moved_head(
                plan.head, plan.commit, "merge: Fast-forward"
            )
            return Merge(outcome=MergeOutcome.MERGED) if moved else None
        conflicts = self.unmerged()
        if conflicts and (self.merging() or self._said_whose(plan)):
            return Merge(outcome=MergeOutcome.CONFLICTED, conflicts=conflicts)
        return None

    def _staged_whole(self, head: str, commit: str) -> bool:
        """Whether the index holds all that ``commit`` changes: git writes it whole, then HEAD."""
        listing = ["-r", "-z", "--name-only"]
        changed = _nul_split(self._must(["diff-tree", *listing, head, commit]))
        unlike = _nul_split(self._must(["diff-index", "--cached", *listing, commit]))
        return set(changed).isdisjoint(unlike)

    def _said_whose(self, plan: _Plan) -> bool:
        """Record what is being merged, if the conflict in the index is this merge's.

        Git writes the index, then that, and names the tree it left in between.
        """
        left = self._git(["rev-parse", "--quiet", "--verify", "AUTO_MERGE"]).out.strip()
        if left != plan.tree:
            return False
        path = self._must(["rev-parse", "--git-path", "MERGE_HEAD"]).strip()
        (self._root / path).write_text(f"{plan.theirs}\n")
        return True

    def _holds(self, tip: str, commit: str) -> bool:
        done = self._git(["merge-base", "--is-ancestor", commit, tip])
        if done.code not in {0, 1}:
            raise GitError("merge-base", done.said)
        return done.code == 0

    def _put_right(self, plan: _Plan) -> str:
        """Undo what a merge that did not go through wrote, and say what is left of it."""
        if plan.tree is None:
            return "\nthis git is too old to say what it wrote, so nothing was put back"
        try:
            left = _naming("left as they are", self._undo(plan, plan.tree))
        except (GitError, OSError) as e:
            left = f"\nwhat it wrote could not all be put back: {e}"
        for place, path in plan.aside.items():
            if os.path.lexists(self._root / place) and not _names(self._root, [path]):
                with contextlib.suppress(GitError):
                    _move(self._root, place, path)
        still = [place for place in plan.aside if os.path.lexists(self._root / place)]
        return left + _naming("still set aside", still)

    def _undo(self, plan: _Plan, tree: str) -> list[str]:
        """Put HEAD's files back where the merge's are, and return those that are neither's.

        A path is the merge's while it holds what the merge writes there, or
        nothing: no file, or an empty one, as git leaves one it was stopped
        over. What is staged stays. It is someone's, or else the whole merge,
        and only HEAD could not be moved: the next merge moves it.
        """
        before, after = self._differing("HEAD", tree)
        names = _names(self._root, before | after)
        empty = {path for path in after if _is_empty(self._root / path)}
        merged, ours = self._on_disk_as(after) | empty, self._on_disk_as(before)
        someones = plan.kept | self._staged().keys()
        for path in merged - someones:
            _remove(self._root, path)
        had = before.keys() - someones - plan.gone
        self._restore(sorted(had - _names(self._root, had).keys()))
        known = {names[path] for path in names.keys() & (merged | ours | plan.kept)}
        return sorted(
            name for name in {*names.values()} - known if not _is_directory(self._root / name)
        )

    def _restore(self, missing: Sequence[str]) -> None:
        """Write out what the index holds at ``missing``, each although another fails."""
        if not missing:
            return
        done = self._git(["checkout-index", "-z", "--stdin"], stdin=_nul_joined(missing))
        if done.code != 0:
            for path in missing:
                self._git(["checkout-index", "--quiet", "--", path])
            still = [path for path in missing if not os.path.lexists(self._root / path)]
            raise GitError("checkout-index", done.said + _naming("still missing", still))

    def _on_disk_as(self, expected: Mapping[str, str]) -> set[str]:
        """The paths whose file on disk is what its entry says, as git would store it."""
        if not expected:
            return set()
        with tempfile.TemporaryDirectory() as scratch:
            # An index of these alone, so git compares them, through the
            # filters each path has.
            env = {"GIT_INDEX_FILE": f"{scratch}/index"}
            entries = _nul_joined(f"{entry}\t{path}" for path, entry in expected.items())
            self._must(["update-index", "-z", "--index-info"], stdin=entries, env=env)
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
        push = ["push", "--porcelain", "--no-follow-tags"]
        if self._without_lfs and self._held_up_for_nothing(upstream.tracking):
            push.append("--no-verify")
        try:
            done = self._git([*push, upstream.remote, f"HEAD:{upstream.ref}"])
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

    def _held_up_for_nothing(self, tracking: str) -> bool:
        """Whether git-lfs's own hook would stop a push that holds nothing of git-lfs's.

        The hook sends the files the pointers stand for, and fails with no
        git-lfs to run. A commit that adds one must wait for it: the origin
        would have a pointer to nothing.
        """
        hook = self._root / self._must(["rev-parse", "--git-path", "hooks/pre-push"]).strip()
        if b"git lfs pre-push" not in _text(hook):
            return False
        since = [f"^{tracking}"] if self._commit_at(tracking) else []
        adding = ["log", "-z", "--format=", "--name-only", "--no-renames", "--diff-filter=d"]
        added = _nul_split(self._must([*adding, "HEAD", *since, "--"]))
        return not self.for_lfs({path for path in added if path})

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
        if self._without_lfs:
            env |= _configured(_NO_LFS_FILTER, after=int(env.get("GIT_CONFIG_COUNT") or 0))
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
        child = None
        try:
            # Stopped as it starts git, this would not know which git to stop.
            with _uninterrupted():
                # A session of its own leaves git, and any ssh it starts, no
                # terminal to ask at, and lets a call out of time be stopped
                # with its children.
                child = subprocess.Popen(  # noqa: S603 — engine-built args, no shell
                    ["git", "-C", str(root), *_CONFIG, *args],  # noqa: S607 — git resolves via PATH like every dev tool
                    stdin=given,
                    stdout=out,
                    stderr=err,
                    env=env,
                    start_new_session=True,
                )
            code = child.wait(limit)
        except BaseException as e:
            if child:
                _stop(child)
            elif isinstance(e, OSError):
                raise GitError(args[0], str(e)) from e
            if isinstance(e, subprocess.TimeoutExpired):
                raise _OutOfTimeError(args[0], f"did not finish within {limit} seconds") from e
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


def _configured(config: Mapping[str, str], *, after: int) -> dict[str, str]:
    """The environment that sets ``config`` for git, ``after`` as many settings as it has."""
    env = {"GIT_CONFIG_COUNT": str(after + len(config))}
    for place, (key, value) in enumerate(config.items(), start=after):
        env |= {f"GIT_CONFIG_KEY_{place}": key, f"GIT_CONFIG_VALUE_{place}": value}
    return env


@contextlib.contextmanager
def _uninterrupted() -> Iterator[None]:
    """Hold back every signal that would raise here until the block is done."""
    arrived: list[int] = []
    # Python runs a signal's handler in the main thread alone.
    here = threading.current_thread() is threading.main_thread()
    handlers = {sig: signal.getsignal(sig) for sig in signal.valid_signals() if here}
    held = {sig: handler for sig, handler in handlers.items() if callable(handler)}
    try:
        for sig in held:
            signal.signal(sig, lambda number, _: arrived.append(number))
        yield
    finally:
        for sig, handler in held.items():
            signal.signal(sig, handler)
        for sig in arrived:
            signal.raise_signal(sig)


def _stop(child: subprocess.Popen[bytes]) -> None:
    """Stop git and everything it started, which may outlive it."""
    with _uninterrupted():
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, signal.SIGTERM)
            for _ in range(round(_STOP_GRACE / _STOP_POLL)):
                _reap(child, os.WNOHANG)
                # Raises once nothing of the group is left.
                os.killpg(child.pid, 0)
                time.sleep(_STOP_POLL)
            os.killpg(child.pid, signal.SIGKILL)
        _reap(child)


def _reap(child: subprocess.Popen[bytes], how: int = 0) -> None:
    """Collect ``child`` once it has ended.

    Not by asking it, which can wait for ever: whatever stopped us as we
    waited for it may have left the lock it holds to do so taken.
    """
    with contextlib.suppress(ChildProcessError):
        pid, status = os.waitpid(child.pid, how)
        if pid:
            child.returncode = os.waitstatus_to_exitcode(status)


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


def _is_empty(path: Path) -> bool:
    return path.is_file() and not path.is_symlink() and not path.stat().st_size


def _is_whole(path: Path) -> bool:
    """Whether ``path`` is a file of its own content, and not the pointer git-lfs commits for it.

    Git stores a link as a link, and git-lfs an empty file as it is.
    """
    if path.is_symlink() or not path.is_file() or _is_empty(path):
        return False
    with path.open("rb") as file:
        return file.read(len(_LFS_POINTER)) != _LFS_POINTER


def _naming(what: str, paths: Collection[str]) -> str:
    return f"\n{what}: {', '.join(paths)}" if paths else ""


def _names(root: Path, paths: Iterable[str]) -> dict[str, str]:
    """What stands on disk at each of ``paths`` where anything does, by its name there.

    A disk may find ``export.gz`` for ``Export.gz``, and a file may stand where
    a path needs a directory.
    """
    listed = cache(lambda place: {entry.name: entry.inode() for entry in os.scandir(place)})

    def standing(path: str) -> Path | None:
        place = root
        for part in PurePosixPath(path).parts:
            if not os.path.lexists(place / part):
                return None
            if part in listed(place):
                place /= part
            else:
                inode = (place / part).lstat().st_ino
                place /= next((name for name, i in listed(place).items() if i == inode), part)
            if not _is_directory(place):
                break
        return place

    try:
        found = {path: standing(path) for path in paths}
    except OSError as e:
        raise GitError("merge", str(e)) from e
    return {path: str(place.relative_to(root)) for path, place in found.items() if place}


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


def _mark_of(block: bytes) -> str:
    return hashlib.sha1(block).hexdigest()[:12]  # noqa: S324 — a change key, not a security context
