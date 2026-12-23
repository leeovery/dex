"""Tests for run/branch.py: what it makes of an origin's branches, over real git."""

from collections.abc import Callable
from pathlib import Path

import pytest

from dex_engine.run.branch import astray, misplaced
from dex_engine.run.git import Git, RemoteBranches


@pytest.fixture
def root(tmp_path: Path, own_git: Callable[..., None]) -> Path:
    """An instance with one commit on ``main``, and an empty bare origin beside it."""
    for name, bare in (("origin.git", ["--bare"]), ("instance", [])):
        own_git(tmp_path, "init", "-q", "-b", "main", *bare, name)
    root = tmp_path / "instance"
    own_git(root, "commit", "-q", "--allow-empty", "-m", "first")
    own_git(root, "remote", "add", "origin", str(tmp_path / "origin.git"))
    return root


def test_an_origin_with_no_branch_yet_has_nowhere_for_captures_to_arrive(root, own_git):
    assert Git(root).remote_branches() == RemoteBranches(names=frozenset())
    assert astray(Git(root), root) == ()
    own_git(root, "checkout", "-q", "--detach")
    assert astray(Git(root), root) == ("no branch is checked out",)


def test_an_instance_with_no_origin_works_on_any_branch(root, own_git):
    own_git(root, "remote", "remove", "origin")
    own_git(root, "checkout", "-q", "-b", "notes")
    assert astray(Git(root), root) == ()


def test_an_origin_whose_default_it_does_not_have_is_known_by_its_only_branch(root, own_git):
    own_git(root.parent / "origin.git", "symbolic-ref", "HEAD", "refs/heads/master")
    own_git(root, "push", "-q", "origin", "main")
    assert Git(root).remote_branches() == RemoteBranches(names=frozenset({"main"}))
    assert astray(Git(root), root) == ()
    own_git(root, "checkout", "-q", "-b", "tidying")
    assert astray(Git(root), root)[1:] == ("captures arrive on `main`",)


def test_several_branches_and_no_default_is_said_not_to_be_known(root, own_git):
    own_git(root.parent / "origin.git", "symbolic-ref", "HEAD", "refs/heads/master")
    own_git(root, "push", "-q", "origin", "main", "main:laptop")
    assert astray(Git(root), root) == ()
    own_git(root, "checkout", "-q", "-b", "tidying")
    assert astray(Git(root), root)[1:] == (
        "which branch captures arrive on isn't known: the origin has `laptop`, `main`",
    )


def test_a_default_that_moved_since_the_clone_is_the_origins(root, own_git):
    own_git(root, "push", "-q", "origin", "main", "main:trunk")
    own_git(root, "remote", "set-head", "origin", "main")
    own_git(root.parent / "origin.git", "symbolic-ref", "HEAD", "refs/heads/trunk")
    assert astray(Git(root), root) == ("`main` is checked out", "captures arrive on `trunk`")


def test_asking_brings_nothing_in(root, own_git):
    own_git(root, "push", "-q", "origin", "main")
    own_git(root, "update-ref", "-d", "refs/remotes/origin/main")
    assert Git(root).remote_branches() == RemoteBranches(names=frozenset({"main"}), default="main")
    assert not (root / ".git" / "FETCH_HEAD").exists()
    assert not (root / ".git" / "refs" / "remotes" / "origin" / "main").exists()


def test_an_origin_that_is_not_there_cannot_be_asked(root, own_git):
    own_git(root, "remote", "set-url", "origin", str(root.parent / "nowhere.git"))
    assert Git(root).remote_branches() is None
    assert astray(Git(root), root) == ()


def test_files_in_conflict_with_no_merge_to_finish_are_found(root, own_git):
    (root / "lens.md").write_text("First.\n")
    own_git(root, "add", "-A")
    own_git(root, "commit", "-q", "-m", "a lens")
    (root / "lens.md").write_text("Put by.\n")
    own_git(root, "stash", "-q")
    (root / "lens.md").write_text("Since.\n")
    own_git(root, "commit", "-q", "-a", "-m", "since")
    with pytest.raises(Exception, match="stash"):
        own_git(root, "stash", "pop", "-q")
    assert astray(Git(root), root) == ("files are in conflict",)


def test_one_with_a_merge_half_done_is_in_its_place_all_the_same(root, own_git):
    (root / "lens.md").write_text("First.\n")
    own_git(root, "add", "-A")
    own_git(root, "commit", "-q", "-m", "a lens")
    own_git(root, "push", "-q", "origin", "main")
    own_git(root, "checkout", "-q", "-b", "tidying")
    (root / "lens.md").write_text("Tidied.\n")
    own_git(root, "commit", "-q", "-a", "-m", "tidied")
    assert misplaced(Git(root), root)
    own_git(root, "checkout", "-q", "main")
    (root / "lens.md").write_text("Since.\n")
    own_git(root, "commit", "-q", "-a", "-m", "since")
    with pytest.raises(Exception, match="merge"):
        own_git(root, "merge", "-q", "tidying")
    assert astray(Git(root), root)[0] == "a merge was started and not finished"
    assert not misplaced(Git(root), root)


def test_one_half_way_through_a_merge_on_another_branch_the_origin_has_is_misplaced(root, own_git):
    own_git(root, "push", "-q", "origin", "main", "main:laptop")
    own_git(root, "checkout", "-q", "-b", "laptop")
    here = (root / ".git" / "refs" / "heads" / "laptop").read_text()
    (root / ".git" / "MERGE_HEAD").write_text(here)
    assert Git(root).merging()
    assert misplaced(Git(root), root)
    own_git(root, "symbolic-ref", "HEAD", "refs/heads/main")
    assert not misplaced(Git(root), root)
    own_git(root, "remote", "remove", "origin")
    own_git(root, "symbolic-ref", "HEAD", "refs/heads/laptop")
    assert not misplaced(Git(root), root)


@pytest.mark.parametrize("backend", ["--merge", "--apply"])
def test_a_rebase_not_finished_is_named_with_its_branch(root, own_git, backend):
    (root / "lens.md").write_text("First.\n")
    own_git(root, "add", "-A")
    own_git(root, "commit", "-q", "-m", "a lens")
    own_git(root, "checkout", "-q", "-b", "tidying")
    (root / "lens.md").write_text("Tidied.\n")
    own_git(root, "commit", "-q", "-a", "-m", "tidied")
    own_git(root, "checkout", "-q", "main")
    (root / "lens.md").write_text("Since.\n")
    own_git(root, "commit", "-q", "-a", "-m", "since")
    with pytest.raises(Exception, match="rebase"):
        own_git(root, "rebase", backend, "main", "tidying")
    assert astray(Git(root), root) == ("a rebase of `tidying` was started and not finished",)
