"""Whether the checkout is where the instance's captures arrive, with nothing half done in it.

A run commits, merges and pushes the branch that is checked out. On any
other branch than the one captures arrive on it would see none of them,
report that nothing is left, and push that branch.
"""

from pathlib import Path

from dex_engine.gitread import git_output
from dex_engine.run.git import Git, GitError, RemoteBranches

__all__ = ["astray", "misplaced"]

_REMOTE = "refs/remotes/origin/"


def astray(git: Git, root: Path) -> tuple[str, ...]:
    """What is wrong with the checkout, a line each, or nothing when a run can work in it.

    The last line says where captures arrive, when the origin has a branch
    at all. One with none yet belongs to an instance about to push its first.
    """
    here = _checked_out(root)
    origin = _origin(git, root)
    arrives = None if origin is None else _arrives_on(origin)
    wrong = _half_done(git, root) or _misplaced(git, here, origin, arrives)
    if not wrong:
        return ()
    if origin is None or not origin.names:
        return (wrong,)
    if arrives is not None:
        return (wrong, f"captures arrive on `{arrives}`")
    named = ", ".join(f"`{name}`" for name in sorted(origin.names))
    return (wrong, f"which branch captures arrive on isn't known: the origin has {named}")


def misplaced(git: Git, root: Path) -> bool:
    """Whether captures arrive on another branch than the one checked out, half done or not."""
    origin = _origin(git, root)
    arrives = None if origin is None else _arrives_on(origin)
    return _misplaced(git, _checked_out(root), origin, arrives) is not None


def _half_done(git: Git, root: Path) -> str | None:
    rebasing = _rebasing(root)
    if rebasing is not None:
        return f"a rebase{rebasing} was started and not finished"
    if git.merging():
        return "a merge was started and not finished"
    # A stash or a cherry-pick that stopped in conflict leaves these alone.
    if git.unmerged():
        return "files are in conflict"
    return None


def _misplaced(
    git: Git, here: str | None, origin: RemoteBranches | None, arrives: str | None
) -> str | None:
    if here is None:
        return "no branch is checked out"
    try:
        git.check_branch()
    except GitError as e:
        return e.said
    if origin is None or not origin.names:
        return None
    if here not in origin.names:
        return f"`{here}` is checked out, and the origin has no such branch"
    if arrives is not None and here != arrives:
        return f"`{here}` is checked out"
    return None


def _checked_out(root: Path) -> str | None:
    ref = (git_output(root, ["symbolic-ref", "--quiet", "HEAD"]) or "").strip()
    return ref.removeprefix("refs/heads/") or None


def _rebasing(root: Path) -> str | None:
    """The branch an unfinished rebase is of, as a clause, or ``None`` when there is none."""
    for kept in ("rebase-merge", "rebase-apply"):
        where = git_output(root, ["rev-parse", "--git-path", kept])
        if where is None or not (root / where.strip()).is_dir():
            continue
        try:
            ref = (root / where.strip() / "head-name").read_text(encoding="utf-8").strip()
        except OSError:
            return ""
        return f" of `{ref.removeprefix('refs/heads/')}`"
    return None


def _origin(git: Git, root: Path) -> RemoteBranches | None:
    """The origin's branches: asked of it, else as last fetched; ``None`` with no origin.

    What was last fetched does not say which is the default: git records
    that once, when it clones, and an owner may have changed it since.
    """
    if not git.has_origin():
        return None
    held = git.remote_branches()
    if held is not None:
        return held
    refs = git_output(root, ["for-each-ref", "--format=%(refname)", _REMOTE]) or ""
    names = {ref.removeprefix(_REMOTE) for ref in refs.splitlines()} - {"HEAD"}
    return RemoteBranches(names=frozenset(names))


def _arrives_on(origin: RemoteBranches) -> str | None:
    """The branch captures arrive on: the origin's default, else the only one it has."""
    if origin.default is not None:
        return origin.default
    return next(iter(origin.names)) if len(origin.names) == 1 else None
