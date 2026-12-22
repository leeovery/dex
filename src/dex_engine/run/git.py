"""An instance's git: THE one place the engine commits, merges and pushes for a run.

Every call is unattended: git and what it starts can ask nobody anything,
each call has a time limit, and a lock another process holds for a moment
is waited out. What git answers is a value where a caller acts on it (a
conflict, a push the remote refused) and one exception, carrying git's own
words, everywhere else. Reading history stays with :mod:`dex_engine.gitread`.

Paths are strings relative to the instance's root, as git spells them, and
are always taken literally: ``*`` and ``:`` are characters in a name.
"""

import contextlib
import datetime
import os
import re
import signal
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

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
]


class GitError(RuntimeError):
    """Git could not do what was asked; ``said`` is git's own account of why."""

    def __init__(self, command: str, said: str) -> None:
        """Say which git command failed, and what it said."""
        super().__init__(f"git {command}: {said}")
        self.said = said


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
    """A merge's outcome, with the unmerged paths when it conflicted."""

    outcome: MergeOutcome
    conflicts: tuple[str, ...] = ()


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
class _Upstream:
    """Where a branch's commits come from and go to."""

    remote: str
    ref: str
    tracking: str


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
# Between asking a git that ran out of time to stop, which lets it remove its
# own lock files, and killing it.
_STOP_GRACE = 5

_LOCK_WAIT = 0.5
_LOCK_RETRIES = 60
_LOCK_HELD = re.compile(r"Unable to create '[^\n]*\.lock': File exists")

# The remote refusing before the push (`[rejected]`), and a push that landed
# there while this one was in flight.
_REMOTE_MOVED = re.compile(
    r"^!\t.*\t(?:\[rejected\]|\[remote rejected\] \((?:incorrect old value|cannot lock ref))",
    re.MULTILINE,
)
# What git exits with when it dies, as a push does when the connection or the
# sign-in fails; a push the remote or a hook refused exits 1.
_DIED = 128

_CONFLICT_MARKERS = re.compile(rb"^<{7}(?=[ \r\n]).*?^>{7}(?=[ \r\n]|\Z)", re.MULTILINE | re.DOTALL)
# How much of a file git reads to call it binary.
_BINARY_PROBE = 8000

# A command line holds only so much, and a pass may commit thousands of paths.
_PATHS_PER_CALL = 500


class Git:
    """The git repository an instance is, written to unattended."""

    def __init__(self, root: Path, *, sleep: Callable[[float], None] = time.sleep) -> None:
        """Work on the repository whose top is ``root``, waiting for locks through ``sleep``."""
        self._root = root
        self._sleep = sleep

    # -- what is uncommitted -------------------------------------------------

    def changes(self, paths: Iterable[str] | None = None) -> tuple[Change, ...]:
        """Every uncommitted path, or those at or under ``paths``; ignored files are not listed."""
        states: dict[str, PathState] = {}
        for pathspecs in _pathspecs(paths):
            printed = self._must(
                [
                    "status",
                    "--porcelain=v1",
                    "-z",
                    "--untracked-files=all",
                    "--no-renames",
                    *pathspecs,
                ]
            )
            for entry in printed.split("\0")[:-1]:
                code, path = entry[:2], entry[3:]
                # A file dropped from the index but still on disk is listed
                # twice, as deleted and as untracked.
                dropped = states.get(path) is PathState.DELETED and code == "??"
                states[path] = PathState.MODIFIED if dropped else _state(code)
        return tuple(
            Change(path=path, state=state, changed_at=_changed_at(self._root / path))
            for path, state in states.items()
        )

    def unmerged(self) -> tuple[str, ...]:
        """The paths a merge left in conflict that nobody has resolved."""
        return tuple(change.path for change in self.changes() if change.state is PathState.UNMERGED)

    def conflict_marked(self, paths: Iterable[str]) -> tuple[str, ...]:
        """Which of ``paths`` are text files that still hold a conflict's markers.

        Only the opening and closing pair counts: ``=======`` alone is a
        markdown heading's underline.
        """
        return tuple(path for path in paths if _holds_markers(self._root / path))

    # -- committing ----------------------------------------------------------

    def commit(self, message: str, paths: Iterable[str] | None = None) -> str | None:
        """Commit ``paths``, or everything in the tree, as it stands on disk.

        A path may be a directory, or one that is gone, whose deletion is
        committed. Whatever else is staged or changed stays as it is. A
        merge in progress is finished by the commit, and git allows only the
        whole index then: ``paths`` are staged as they stand, and the merge
        is committed with them. Staging a conflicted path calls it resolved,
        markers and all, so ask :meth:`unmerged` and :meth:`conflict_marked`
        first.

        Args:
            message: The commit message.
            paths: What to commit; ``None`` commits everything.

        Returns:
            The new commit, or ``None`` when there was nothing to commit.

        Raises:
            GitError: Git or a hook refused, as git does while a path outside
                ``paths`` is unmerged.
        """
        asked = None if paths is None else list(paths)
        self._stage(asked)
        commit = ["commit", "--quiet", "-m", message]
        if self._merging():
            self._must(commit)
            return self._head()
        # Untracked still means never staged: a repository inside this one,
        # or a file that arrived under a given directory since.
        staged = [
            change.path for change in self.changes(asked) if change.state is not PathState.UNTRACKED
        ]
        if not staged:
            return None
        if asked is None:
            self._must(commit)
        else:
            self._must(
                [*commit, "--only", "--pathspec-from-file=-", "--pathspec-file-nul"],
                stdin=_nul_separated(map(_literal, staged)),
            )
        return self._head()

    def _stage(self, paths: list[str] | None) -> None:
        if paths is None:
            self._must(["add", "--all"])
            return
        # update-index, because add refuses a path whose deletion is already
        # staged.
        self._must(
            ["update-index", "--add", "--remove", "-z", "--stdin"],
            stdin=_nul_separated(change.path for change in self.changes(paths)),
        )

    def _merging(self) -> bool:
        return self._commit_at("MERGE_HEAD") is not None

    # -- the remote ----------------------------------------------------------

    def has_origin(self) -> bool:
        """Whether the instance has an ``origin`` to fetch from and push to."""
        return origin_url(self._root) is not None

    def fetch(self) -> None:
        """Fetch the branch's remote; unreachable or not signed in is a ``GitError``."""
        self._must(["fetch", "--quiet", self._upstream().remote], limit=_FETCH_LIMIT)

    def merge(self) -> Merge:
        """Merge what was last fetched of the branch's upstream, whatever the owner's config says.

        Raises:
            GitError: Git refused to merge, as it does when a file with
                uncommitted changes is in the way; the tree is as it was.
        """
        tracking = self._upstream().tracking
        if self._commit_at(tracking) is None:
            return Merge(outcome=MergeOutcome.CURRENT)
        before = self._commit_at("HEAD")
        short = tracking.removeprefix("refs/remotes/")
        done = self._git(
            [
                "merge",
                "--ff",
                "--commit",
                "--no-squash",
                "--no-autostash",
                "--no-rerere-autoupdate",
                "-m",
                f"Merge remote-tracking branch '{short}'",
                tracking,
            ]
        )
        if done.code == 0:
            moved = self._commit_at("HEAD") != before
            return Merge(outcome=MergeOutcome.MERGED if moved else MergeOutcome.CURRENT)
        conflicts = self.unmerged()
        if not conflicts:
            raise GitError("merge", done.said)
        return Merge(outcome=MergeOutcome.CONFLICTED, conflicts=conflicts)

    def push(self) -> Push:
        """Push the branch to its upstream.

        Raises:
            GitError: Anything but a remote that moved or could not be
                reached, such as a rule or a hook refusing the push.
        """
        upstream = self._upstream()
        done = self._git(["push", "--porcelain", upstream.remote, f"HEAD:{upstream.ref}"])
        if done.code == 0:
            return Push(outcome=PushOutcome.PUSHED, said=done.said)
        if _REMOTE_MOVED.search(done.out):
            return Push(outcome=PushOutcome.MOVED, said=done.said)
        if done.code == _DIED:
            return Push(outcome=PushOutcome.UNREACHABLE, said=done.said)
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

    def _upstream(self) -> _Upstream:
        branch = git_output(self._root, ["symbolic-ref", "--quiet", "--short", "HEAD"])
        if branch is None:
            raise GitError("symbolic-ref", "no branch is checked out")
        branch = branch.strip()
        fields = "%(upstream:remotename)%00%(upstream:remoteref)%00%(upstream)"
        configured = self._must(["for-each-ref", f"--format={fields}", f"refs/heads/{branch}"])
        remote, _, rest = configured.strip().partition("\0")
        ref, _, tracking = rest.partition("\0")
        # A branch may track another local one, whose remote git calls ".".
        if tracking and remote != ".":
            return _Upstream(remote=remote, ref=ref, tracking=tracking)
        return _Upstream(
            remote="origin", ref=f"refs/heads/{branch}", tracking=f"refs/remotes/origin/{branch}"
        )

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
        for query in (added, ["config", "--get", "user.name"]):
            name = (git_output(self._root, query) or "").strip()
            if name:
                return name
        return None

    def _head(self) -> str:
        return self._must(["rev-parse", "HEAD"]).strip()

    def _commit_at(self, revision: str) -> str | None:
        return git_output(
            self._root, ["rev-parse", "--quiet", "--verify", f"{revision}^{{commit}}"]
        )

    # -- running git ---------------------------------------------------------

    def _must(
        self, args: Sequence[str], *, stdin: str | None = None, limit: float | None = None
    ) -> str:
        done = self._git(args, stdin=stdin, limit=limit)
        if done.code != 0:
            raise GitError(args[0], done.said)
        return done.out

    def _git(
        self, args: Sequence[str], *, stdin: str | None = None, limit: float | None = None
    ) -> _Finished:
        """Run git, again while another process holds a lock it needs."""
        limit = _LONG_LIMIT if limit is None else limit
        done = _run(self._root, args, stdin=stdin, limit=limit)
        for _ in range(_LOCK_RETRIES):
            if done.code == 0 or not _LOCK_HELD.search(done.err):
                break
            self._sleep(_LOCK_WAIT)
            done = _run(self._root, args, stdin=stdin, limit=limit)
        return done


def _run(root: Path, args: Sequence[str], *, stdin: str | None, limit: float) -> _Finished:
    try:
        # A session of its own leaves git, and any ssh it starts, no terminal
        # to ask at, and lets a call out of time be stopped with its children.
        child = subprocess.Popen(  # noqa: S603 — engine-built args, no shell
            ["git", "-C", str(root), "-c", "commit.gpgSign=false", *args],  # noqa: S607 — git resolves via PATH like every dev tool
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, **_UNATTENDED},
            start_new_session=True,
        )
    except OSError as e:
        raise GitError(args[0], str(e)) from e
    with child:
        try:
            out, err = child.communicate(None if stdin is None else os.fsencode(stdin), limit)
        except subprocess.TimeoutExpired as e:
            _stop(child)
            raise GitError(args[0], f"did not finish within {limit} seconds") from e
        except BaseException:
            _stop(child)
            raise
    return _Finished(
        code=child.returncode, out=os.fsdecode(out), err=err.decode("utf-8", "replace")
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
    # Git's messages are read here, in English.
    "LC_ALL": "C",
}


def _stop(child: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(child.pid, signal.SIGTERM)
        try:
            child.wait(_STOP_GRACE)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)


def _state(code: str) -> PathState:
    if code == "??":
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


def _literal(path: str) -> str:
    return f":(literal){path}"


def _nul_separated(paths: Iterable[str]) -> str:
    return "".join(f"{path}\0" for path in paths)


def _pathspecs(paths: Iterable[str] | None) -> Iterator[list[str]]:
    """The pathspec arguments naming ``paths``, a command's worth at a time.

    No paths is no command at all: git reads an empty pathspec as everything.
    """
    if paths is None:
        yield []
        return
    literal = [_literal(path) for path in paths]
    for start in range(0, len(literal), _PATHS_PER_CALL):
        yield ["--", *literal[start : start + _PATHS_PER_CALL]]


def _holds_markers(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            head = f.read(_BINARY_PROBE)
            if b"\0" in head:
                return False
            return _CONFLICT_MARKERS.search(head + f.read()) is not None
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return False
