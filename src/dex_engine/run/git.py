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
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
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
    """Where a branch's commits come from and go to: the same name on its remote."""

    remote: str
    ref: str
    tracking: str


@dataclass(frozen=True, slots=True, kw_only=True)
class _Incoming:
    """The paths a merge may write that held nothing uncommitted before it."""

    tracked: tuple[str, ...]
    added: tuple[str, ...]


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
        return tuple(path for path in paths if _holds_markers(self._root / path))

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
        _refuse_unresolved(change.path for change in changes if change.state is PathState.UNMERGED)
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
        commit = ["commit", "--quiet", "--no-gpg-sign", "-m", message]
        if only:
            self._must([*commit, "--only", *_FROM_STDIN], stdin=_literals(only))
        else:
            self._must(commit)
        return self._signed(self._head())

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
        """``commit``, the tip just made, signed if the owner's config asks and signing works.

        Signed after it is made rather than as it is, so that a key that is
        locked, or an agent waiting for someone, costs a minute and leaves
        the unsigned commit whole: no lock is held while the signer runs.
        """
        wanted = git_output(self._root, ["config", "--type=bool", "--get", "commit.gpgSign"])
        if (wanted or "").strip() != "true":
            return commit
        headers, _, message = self._must(["cat-file", "commit", commit]).partition("\n\n")
        tree, *rest = (line.partition(" ") for line in headers.split("\n"))
        parents = [arg for name, _, value in rest if name == "parent" for arg in ("-p", value)]
        try:
            signed = self._must(
                ["commit-tree", "-S", *parents, tree[2]], stdin=message, limit=_SIGN_LIMIT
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
            GitError: No merge is in progress, a path is still in conflict or
                holds a conflict's markers, or a hook refused. Nothing in
                conflict was staged as settled.
        """
        if not self.merging():
            raise GitError("commit", "no merge is in progress")
        settled = list(resolved)
        unmerged = set(self.unmerged())
        _refuse_unresolved(
            [
                *sorted(unmerged.difference(settled)),
                *self.conflict_marked(settled),
                *self._staged_with_markers(),
            ]
        )
        there = {path for path in settled if os.path.lexists(self._root / path)}
        self._stage(there, [path for path in settled if path not in there])
        return self._commit(message)

    def _staged_with_markers(self) -> list[str]:
        """The paths this merge left in conflict that were staged with the markers still in.

        Only those: a page the other machine added may quote a conflict
        whole, and refusing it would leave the merge unfinished for good.
        """
        entries = _nul_split(self._must(["ls-files", "-z", "--resolve-undo"]))
        once = dict.fromkeys(entry.partition("\t")[2] for entry in entries)
        return [
            path
            for path in once
            if _marked((git_output(self._root, ["cat-file", "blob", f":0:{path}"]) or "").encode())
        ]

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
            GitError: Git could not merge, as when a file with uncommitted
                changes is in the way or a merge commit is refused. Whatever
                it had written by then is put back, and the tree is as it was
                unless the message says otherwise.
        """
        tracking = self._upstream().tracking
        theirs = self._commit_at(tracking)
        if theirs is None or self._holds(theirs):
            return Merge(outcome=MergeOutcome.CURRENT)
        if self._commit_at("HEAD") is None:
            raise GitError("merge", "there is no commit here yet to merge into")
        if self.merging():
            raise GitError("merge", "an earlier merge is not finished")
        already = {change.path for change in self.changes()}
        incoming = self._incoming(theirs, already)
        try:
            said = self._try_merge(theirs, tracking.removeprefix("refs/remotes/"))
        except BaseException:
            with contextlib.suppress(GitError):
                self._put_back(incoming)
            raise
        if self._holds(theirs):
            head = self._head()
            if head != theirs:
                self._signed(head)
            return Merge(outcome=MergeOutcome.MERGED)
        conflicts = tuple(path for path in self.unmerged() if path not in already)
        if conflicts:
            return Merge(outcome=MergeOutcome.CONFLICTED, conflicts=conflicts)
        try:
            self._put_back(incoming)
        except GitError as e:
            raise GitError("merge", f"{said}\nand what it wrote is still there: {e.said}") from e
        raise GitError("merge", said)

    def _holds(self, commit: str) -> bool:
        return self._git(["merge-base", "--is-ancestor", commit, "HEAD"]).code == 0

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

    def _incoming(self, theirs: str, already: Collection[str]) -> _Incoming:
        fields = _nul_split(
            self._must(["diff", "--name-status", "-z", "--no-renames", "HEAD", theirs])
        )
        written = [
            (how, path)
            for how, path in zip(fields[::2], fields[1::2], strict=True)
            if path not in already
        ]
        return _Incoming(
            tracked=tuple(path for how, path in written if how != "A"),
            # One on disk already is a file of the owner's that is ignored.
            added=tuple(
                path
                for how, path in written
                if how == "A" and not os.path.lexists(self._root / path)
            ),
        )

    def _put_back(self, incoming: _Incoming) -> None:
        """Return the paths a merge that died may have written to what HEAD has."""
        if self.merging():
            self._must(["merge", "--abort"])
        added = [change.path for change in self.changes(incoming.added)]
        for path in added:
            _remove(self._root, path)
        self._stage([], added)
        tracked = [change.path for change in self.changes(incoming.tracked)]
        if tracked:
            self._must(["checkout", "--quiet", "HEAD", *_FROM_STDIN], stdin=_literals(tracked))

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
            done = self._git(["push", "--porcelain", upstream.remote, f"HEAD:{upstream.ref}"])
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
                env={**os.environ, **_UNATTENDED},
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
_CONFIG = ("-c", "merge.directoryRenames=false")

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


def _remove(root: Path, path: str) -> None:
    """Remove the file at ``path``, and the directories that leaves empty."""
    file = root / path
    file.unlink(missing_ok=True)
    for directory in file.relative_to(root).parents[:-1]:
        try:
            (root / directory).rmdir()
        except OSError:
            return


def _refuse_unresolved(paths: Iterable[str]) -> None:
    unresolved = ", ".join(dict.fromkeys(paths))
    if unresolved:
        raise GitError("commit", f"still in conflict: {unresolved}")


def _literal(path: str) -> str:
    return f":(literal){path}"


_FROM_STDIN = ("--pathspec-from-file=-", "--pathspec-file-nul")


def _literals(paths: Iterable[str]) -> str:
    """Pathspecs for the paths, as ``_FROM_STDIN`` has a command read them."""
    return _nul_joined(map(_literal, paths))


def _nul_joined(paths: Iterable[str]) -> str:
    return "".join(f"{path}\0" for path in paths)


def _nul_split(printed: str) -> list[str]:
    return printed.split("\0")[:-1]


def _pathspecs(paths: Iterable[str]) -> Iterator[list[str]]:
    """The pathspec arguments naming ``paths``, a command's worth at a time.

    No paths is no command at all: git reads an empty pathspec as everything.
    """
    literal = [_literal(path) for path in paths]
    for start in range(0, len(literal), _PATHS_PER_CALL):
        yield ["--", *literal[start : start + _PATHS_PER_CALL]]


def _holds_markers(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            head = f.read(_BINARY_PROBE)
            return b"\0" not in head and _marked(head + f.read())
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return False


def _marked(content: bytes) -> bool:
    return _CONFLICT_MARKERS.search(content) is not None
