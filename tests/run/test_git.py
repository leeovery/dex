"""Tests for run/git.py, over real git in temporary repositories.

``instance`` here is a clone with one commit, on ``main``, whose origin is a
bare repository beside it; ``laptop`` is a second clone of the same origin,
the other machine that moves it.
"""

import datetime
import http.server
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from dex_engine.gitread import git_output
from dex_engine.run import git as run_git
from dex_engine.run.git import Git, GitError, Lfs, MergeOutcome, PathState, PushOutcome

GITATTRIBUTES = Path(__file__).parents[2] / "instance" / "gitattributes"


def never_waits(seconds: float) -> None:
    pytest.fail(f"waited {seconds}s with nothing holding a lock")


def said(root: Path, *args: str) -> str:
    """What git printed for a query the test expects it to answer."""
    printed = git_output(root, args)
    assert printed is not None, f"git {args} did not answer"
    return printed


def files_in(root: Path, commit: str | None) -> dict[str, str]:
    """The paths ``commit`` changed, each with git's letter for how."""
    assert commit is not None
    fields = said(root, "show", "-z", "--no-renames", "--format=", "--name-status", commit).split(
        "\0"
    )
    return dict(zip(fields[1::2], fields[::2], strict=False))


def states(repo: Git) -> dict[str, PathState]:
    return {change.path: change.state for change in repo.changes()}


def executable(path: Path, script: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o755)


@pytest.fixture
def alone(tmp_path: Path, own_git: Callable[..., None]) -> Path:
    """An instance with one commit and no origin."""
    (tmp_path / "gitconfig").write_text(
        "[user]\n\tname = Sarah Collins\n\temail = sarah@example.com\n"
    )
    root = tmp_path / "alone"
    root.mkdir()
    own_git(root, "init", "-q", "-b", "main")
    (root / "lens.md").write_text("Sales notes.\n")
    (root / "corpus").mkdir()
    (root / "corpus" / "call.md").write_text("A call.\n")
    own_git(root, "add", "-A")
    own_git(root, "commit", "-q", "-m", "first")
    return root


@pytest.fixture
def instance(tmp_path: Path, alone: Path, own_git: Callable[..., None]) -> Path:
    own_git(tmp_path, "clone", "-q", "--bare", str(alone), "origin.git")
    own_git(tmp_path, "clone", "-q", "origin.git", "instance")
    return tmp_path / "instance"


@pytest.fixture
def laptop(tmp_path: Path, instance: Path, own_git: Callable[..., None]) -> Path:
    own_git(tmp_path, "clone", "-q", "origin.git", "laptop")
    return instance.parent / "laptop"


@pytest.fixture
def owner_ignores(tmp_path: Path, own_git: Callable[..., None]) -> Callable[[str], None]:
    """Ignore a pattern in every repository of the owner's, as a global excludes file does."""

    def ignore(pattern: str) -> None:
        (tmp_path / "excludes").write_text(f"{pattern}\n")
        own_git(tmp_path, "config", "--global", "core.excludesFile", str(tmp_path / "excludes"))

    return ignore


def embed(root: Path, own_git: Callable[..., None], name: str) -> None:
    """A repository of its own inside the instance, with one commit."""
    inner = root / name
    inner.mkdir(parents=True)
    own_git(inner, "init", "-q")
    (inner / "note.md").write_text("x")
    commit_all(inner, own_git)


def publish(root: Path, name: str, text: str) -> None:
    """Commit ``text`` as ``name`` in ``root`` and push it."""
    (root / name).write_text(text)
    repo = Git(root, sleep=never_waits)
    repo.commit(f"write {name}", [name])
    assert repo.push().outcome is PushOutcome.PUSHED


def conflicted(instance: Path, laptop: Path, name: str = "lens.md") -> Git:
    """The instance, stopped in a merge whose two sides both changed ``name``."""
    publish(laptop, name, "Theirs.\n")
    (instance / name).write_text("Ours.\n")
    repo = Git(instance, sleep=never_waits)
    repo.commit("ours", [name])
    repo.fetch()
    merge = repo.merge()
    assert merge.outcome is MergeOutcome.CONFLICTED
    assert merge.conflicts == (name,)
    return repo


def ends(pid: int) -> bool:
    """Whether the process is gone: one that was killed lingers until the system reaps it."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.01)
    return False


@contextmanager
def stops_at(*moments: tuple[str, str], sig: signal.Signals = signal.SIGINT) -> Iterator[None]:
    """Send this process ``sig`` at the first of each profiler event and name in ``moments``."""
    left = set(moments)

    def watch(frame: types.FrameType, event: str, called: object) -> None:
        name = getattr(called, "__name__", "") if event == "c_return" else frame.f_code.co_name
        if (event, name) in left:
            left.discard((event, name))
            signal.raise_signal(sig)

    sys.setprofile(watch)
    try:
        yield
    finally:
        sys.setprofile(None)
    assert not left


def assert_no_git_left() -> None:
    """No child of this process is running, or ended and not collected."""
    with pytest.raises(ChildProcessError):
        os.waitpid(-1, os.WNOHANG)


def commit_all(root: Path, own_git: Callable[..., None], message: str = "set up") -> None:
    own_git(root, "add", "-A")
    own_git(root, "commit", "-q", "-m", message)


def content(root: Path) -> dict[str, bytes]:
    """Every file in the tree but git's own, with its bytes."""
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(root).parts
    }


def tells_case_apart(root: Path) -> bool:
    return not (root / "LENS.md").exists()


class TestChanges:
    def test_a_clean_tree_has_none(self, alone):
        assert Git(alone).changes() == ()

    def test_each_path_is_listed_with_its_state(self, alone, own_git):
        (alone / "gone.md").write_text("x")
        (alone / "dropped.md").write_text("x")
        own_git(alone, "add", "-A")
        own_git(alone, "commit", "-q", "-m", "more")
        (alone / "lens.md").write_text("Changed.\n")
        (alone / "added.md").write_text("x")
        own_git(alone, "add", "added.md")
        (alone / "gone.md").unlink()
        own_git(alone, "rm", "-q", "dropped.md")
        (alone / "inbox").mkdir()
        (alone / "inbox" / "new.md").write_text("x")
        assert states(Git(alone)) == {
            "lens.md": PathState.MODIFIED,
            "added.md": PathState.ADDED,
            "gone.md": PathState.DELETED,
            "dropped.md": PathState.DELETED,
            "inbox/new.md": PathState.UNTRACKED,
        }

    def test_a_rename_is_a_deletion_and_an_addition(self, alone, own_git):
        own_git(alone, "config", "status.renames", "copies")
        own_git(alone, "mv", "corpus/call.md", "corpus/sales call.md")
        assert states(Git(alone)) == {
            "corpus/call.md": PathState.DELETED,
            "corpus/sales call.md": PathState.ADDED,
        }

    def test_a_file_dropped_from_the_index_and_still_on_disk_is_modified(self, alone, own_git):
        own_git(alone, "rm", "-q", "--cached", "lens.md")
        assert states(Git(alone)) == {"lens.md": PathState.MODIFIED}

    def test_an_added_file_gone_from_disk_is_deleted(self, alone, own_git):
        (alone / "brief.md").write_text("x")
        own_git(alone, "add", "brief.md")
        (alone / "brief.md").unlink()
        assert states(Git(alone)) == {"brief.md": PathState.DELETED}

    @pytest.mark.parametrize(
        "name",
        [
            pytest.param("two words.md", id="spaces"),
            pytest.param('a "quoted" name.md', id="quotes"),
            pytest.param("café.md", id="non-ASCII"),
            pytest.param("line\nbreak.md", id="a newline"),
            pytest.param("a -> b.md", id="an arrow"),
            pytest.param(" leading.md", id="a leading space"),
        ],
    )
    def test_an_odd_name_reads_back_whole(self, alone, name):
        (alone / name).write_text("x")
        assert states(Git(alone)) == {name: PathState.UNTRACKED}

    def test_an_ignored_file_is_not_listed(self, alone):
        (alone / ".gitignore").write_text("cache/\n")
        (alone / "cache").mkdir()
        (alone / "cache" / "run.json").write_text("{}")
        assert states(Git(alone)) == {".gitignore": PathState.UNTRACKED}

    def test_a_named_file_is_listed_whatever_ignores_it(self, alone, owner_ignores):
        owner_ignores("*.gz")
        (alone / ".gitignore").write_text("cache/\n")
        (alone / "cache").mkdir()
        for name in ("cache/run.json", "export.gz"):
            (alone / name).write_text("x")
        repo = Git(alone)
        listed = repo.changes(["cache/run.json", "export.gz", "corpus/none.gz"])
        assert {change.path for change in listed} == {"cache/run.json", "export.gz"}
        assert states(repo) == {".gitignore": PathState.UNTRACKED}

    def test_a_directory_is_read_by_the_instances_own_ignore_rules_alone(
        self, alone, owner_ignores
    ):
        owner_ignores("*.gz")
        (alone / ".git" / "info" / "exclude").write_text("*.zip\n")
        (alone / ".gitignore").write_text(".DS_Store\n")
        for name in ("a.gz", "b.zip", ".DS_Store"):
            (alone / "corpus" / name).write_text("x")
        listed = Git(alone).changes(["corpus"])
        assert {change.path for change in listed} == {"corpus/a.gz", "corpus/b.zip"}

    def test_a_repository_of_its_own_inside_is_never_listed(self, alone, own_git):
        embed(alone, own_git, "clone")
        embed(alone, own_git, "corpus/linked")
        (alone / "empty").mkdir()
        own_git(alone / "empty", "init", "-q")
        (alone / ".claude" / "worktrees").mkdir(parents=True)
        own_git(alone, "worktree", "add", "-q", ".claude/worktrees/agent", "-b", "agent")
        (alone / ".claude" / "worktrees" / "agent" / "note.md").write_text("x")
        # One an earlier session recorded a link to, and then worked in.
        own_git(alone, "add", "corpus/linked")
        own_git(alone, "commit", "-q", "-m", "link")
        (alone / "corpus" / "linked" / "note.md").write_text("changed")
        repo = Git(alone)
        assert repo.changes() == ()
        assert repo.changes(["clone", "clone/note.md", "corpus", "empty", ".claude"]) == ()

    def test_a_change_says_when_it_was_made_while_it_is_on_disk(self, alone):
        (alone / "lens.md").write_text("Changed.\n")
        (alone / "corpus" / "call.md").unlink()
        os.utime(alone / "lens.md", (0, 1_780_000_000))
        assert {change.path: change.changed_at for change in Git(alone).changes()} == {
            "lens.md": datetime.datetime.fromtimestamp(1_780_000_000, datetime.UTC),
            "corpus/call.md": None,
        }

    def test_a_deletion_whose_directory_became_a_file_has_no_time(self, alone):
        shutil.rmtree(alone / "corpus")
        (alone / "corpus").write_text("x")
        changed = {change.path: change.changed_at for change in Git(alone).changes()}
        assert changed["corpus/call.md"] is None

    def test_paths_narrow_it_to_what_is_at_or_under_them(self, alone):
        for name in ("corpus/a.md", "corpus/b.md", "lens.md", "notes.md"):
            (alone / name).write_text("changed")
        listed = Git(alone).changes(["corpus", "notes.md"])
        assert {change.path for change in listed} == {"corpus/a.md", "corpus/b.md", "notes.md"}

    def test_no_paths_is_nothing_and_not_everything(self, alone):
        (alone / "lens.md").write_text("Changed.\n")
        assert Git(alone).changes([]) == ()

    def test_more_paths_than_one_command_takes_are_all_listed(self, alone, monkeypatch):
        monkeypatch.setattr(run_git, "_PATHS_PER_CALL", 2)
        names = [f"note-{n}.md" for n in range(5)]
        for name in names:
            (alone / name).write_text("x")
        assert [change.path for change in Git(alone).changes(names)] == names

    def test_reading_never_writes_the_index_another_process_may_be_locking(
        self, alone, monkeypatch
    ):
        monkeypatch.delenv("GIT_OPTIONAL_LOCKS", raising=False)
        os.utime(alone / "lens.md", (0, 1_780_000_000))
        before = (alone / ".git" / "index").read_bytes()
        assert Git(alone).changes() == ()
        assert (alone / ".git" / "index").read_bytes() == before

    def test_outside_a_repository_it_raises_with_gits_words(self, tmp_path, own_git):
        del own_git
        with pytest.raises(GitError) as refused:
            Git(tmp_path).changes()
        assert "not a git repository" in refused.value.said


class TestCommitPaths:
    def test_it_returns_the_new_commit_with_its_message(self, alone):
        (alone / "lens.md").write_text("Changed.\n")
        commit = Git(alone).commit("Take the lens\n\n# not a comment", ["lens.md"])
        assert commit == said(alone, "rev-parse", "HEAD").strip()
        assert said(alone, "log", "-1", "--format=%B").strip() == (
            "Take the lens\n\n# not a comment"
        )
        assert Git(alone).changes() == ()

    def test_what_someone_else_staged_or_changed_is_left_as_it_was(self, alone, own_git):
        (alone / "lens.md").write_text("Theirs, staged.\n")
        (alone / "staged.md").write_text("Theirs, new.\n")
        own_git(alone, "add", "lens.md", "staged.md")
        (alone / "corpus" / "call.md").write_text("Theirs, not staged.\n")
        (alone / "ours.md").write_text("x")
        repo = Git(alone)
        commit = repo.commit("ours", ["ours.md"])
        assert files_in(alone, commit) == {"ours.md": "A"}
        assert states(repo) == {
            "lens.md": PathState.MODIFIED,
            "staged.md": PathState.ADDED,
            "corpus/call.md": PathState.MODIFIED,
        }
        assert said(alone, "diff", "--cached", "--name-only").split() == ["lens.md", "staged.md"]

    def test_deletions_are_committed_staged_or_not(self, alone, own_git):
        (alone / "capture.md").write_text("x")
        own_git(alone, "add", "-A")
        own_git(alone, "commit", "-q", "-m", "capture")
        (alone / "capture.md").unlink()
        own_git(alone, "rm", "-q", "corpus/call.md")
        commit = Git(alone).commit("drop both", ["capture.md", "corpus/call.md"])
        assert files_in(alone, commit) == {"capture.md": "D", "corpus/call.md": "D"}
        assert Git(alone).changes() == ()

    def test_a_rename_is_committed_by_its_two_paths(self, alone):
        (alone / "corpus" / "call.md").rename(alone / "corpus" / "sales.md")
        commit = Git(alone).commit("rename", ["corpus/call.md", "corpus/sales.md"])
        assert files_in(alone, commit) == {"corpus/call.md": "D", "corpus/sales.md": "A"}

    def test_a_directory_replaced_by_a_file_is_committed(self, alone):
        shutil.rmtree(alone / "corpus")
        (alone / "corpus").write_text("x")
        commit = Git(alone).commit("flatten", ["corpus/call.md", "corpus"])
        assert files_in(alone, commit) == {"corpus": "A", "corpus/call.md": "D"}

    def test_a_file_replaced_by_a_directory_is_committed(self, alone):
        (alone / "lens.md").unlink()
        (alone / "lens.md").mkdir()
        (alone / "lens.md" / "part.md").write_text("x")
        commit = Git(alone).commit("split", ["lens.md"])
        assert files_in(alone, commit) == {"lens.md": "D", "lens.md/part.md": "A"}

    def test_a_directory_commits_what_changed_under_it(self, alone):
        (alone / "corpus" / "call.md").unlink()
        (alone / "corpus" / "brief.md").write_text("x")
        (alone / "lens.md").write_text("Theirs.\n")
        commit = Git(alone).commit("items", ["corpus"])
        assert files_in(alone, commit) == {"corpus/brief.md": "A", "corpus/call.md": "D"}

    @pytest.mark.parametrize(
        ("name", "bystander"),
        [
            pytest.param("b*d.md", "bed.md", id="a star"),
            pytest.param("b[ae]d.md", "bed.md", id="brackets"),
            pytest.param(":(top)bed.md", "bed.md", id="pathspec magic"),
            pytest.param("-n.md", "n.md", id="a leading dash"),
            pytest.param('caf\u00e9 "au lait".md', "cafe.md", id="quotes and non-ASCII"),
            pytest.param("line\nbreak.md", "line", id="a newline"),
        ],
    )
    def test_an_odd_name_commits_itself_alone(self, alone, name, bystander):
        (alone / name).write_text("x")
        (alone / bystander).write_text("x")
        commit = Git(alone).commit("odd", [name])
        assert files_in(alone, commit) == {name: "A"}

    @pytest.mark.parametrize(
        "paths",
        [
            pytest.param([], id="no paths"),
            pytest.param(["lens.md"], id="an unchanged path"),
            pytest.param(["never-was.md"], id="a path git never knew"),
        ],
    )
    def test_nothing_to_commit_is_no_commit(self, alone, paths):
        (alone / "corpus" / "call.md").write_text("Theirs.\n")
        before = said(alone, "rev-parse", "HEAD")
        assert Git(alone).commit("nothing", paths) is None
        assert said(alone, "rev-parse", "HEAD") == before

    def test_an_addition_gone_again_is_no_commit_and_holds_back_no_other(self, alone, own_git):
        (alone / "brief.md").write_text("x")
        own_git(alone, "add", "brief.md")
        (alone / "brief.md").unlink()
        (alone / "lens.md").write_text("Changed.\n")
        commit = Git(alone).commit("both", ["brief.md", "lens.md"])
        assert files_in(alone, commit) == {"lens.md": "M"}
        assert Git(alone).changes() == ()

    def test_a_repository_inside_the_instance_is_passed_over(self, alone, own_git):
        embed(alone, own_git, "corpus/nested")
        (alone / "corpus" / "brief.md").write_text("x")
        commit = Git(alone).commit("items", ["corpus"])
        assert files_in(alone, commit) == {"corpus/brief.md": "A"}

    def test_what_the_owner_ignores_on_their_machine_is_committed(self, alone, owner_ignores):
        owner_ignores("*.gz")
        (alone / "media").mkdir()
        for name in ("media/export.gz", "corpus/clip.gz"):
            (alone / name).write_text("x")
        repo = Git(alone)
        commit = repo.commit("named and under a directory", ["media/export.gz", "corpus"])
        assert files_in(alone, commit) == {"corpus/clip.gz": "A", "media/export.gz": "A"}

    def test_a_rename_of_case_alone_is_committed(self, alone, own_git):
        if tells_case_apart(alone):
            pytest.skip("this disk tells names apart by case")
        own_git(alone, "mv", "lens.md", "Lens.md")
        repo = Git(alone)
        commit = repo.commit("rename", ["lens.md", "Lens.md"])
        assert files_in(alone, commit) == {"lens.md": "D", "Lens.md": "A"}
        assert repo.changes() == ()

    def test_a_file_no_longer_tracked_leaves_and_stays_on_disk(self, alone, own_git):
        (alone / ".gitignore").write_text("call.md\n")
        own_git(alone, "rm", "-q", "--cached", "corpus/call.md")
        commit = Git(alone).commit("untrack", ["corpus"])
        assert files_in(alone, commit) == {"corpus/call.md": "D"}
        assert (alone / "corpus" / "call.md").exists()

    def test_one_no_longer_tracked_waits_while_something_else_is_staged(self, alone, own_git):
        (alone / ".gitignore").write_text("call.md\n")
        (alone / "lens.md").write_text("Theirs, staged.\n")
        own_git(alone, "add", "lens.md")
        own_git(alone, "rm", "-q", "--cached", "corpus/call.md")
        before = said(alone, "rev-parse", "HEAD")
        with pytest.raises(GitError) as refused:
            Git(alone).commit("untrack", ["corpus"])
        assert "corpus/call.md" in refused.value.said
        assert "lens.md" in refused.value.said
        assert said(alone, "rev-parse", "HEAD") == before

    def test_the_first_commit_of_a_repository_is_made(self, tmp_path, alone, own_git):
        del alone  # for its configured identity
        root = tmp_path / "fresh"
        root.mkdir()
        own_git(root, "init", "-q")
        (root / "lens.md").write_text("x")
        assert Git(root).commit("first", ["lens.md"]) is not None

    def test_a_hook_that_refuses_is_an_error_with_its_words(self, alone):
        executable(alone / ".git" / "hooks" / "pre-commit", "echo 'not on a Tuesday'; exit 1")
        (alone / "lens.md").write_text("Changed.\n")
        with pytest.raises(GitError) as refused:
            Git(alone).commit("refused", ["lens.md"])
        assert refused.value.said == "not on a Tuesday"

    def test_a_path_in_conflict_with_no_merge_in_progress_is_refused(self, alone, own_git):
        (alone / "lens.md").write_text("Stashed.\n")
        own_git(alone, "stash")
        (alone / "lens.md").write_text("Committed.\n")
        repo = Git(alone)
        repo.commit("ours", ["lens.md"])
        with pytest.raises(subprocess.CalledProcessError):
            own_git(alone, "stash", "pop")
        for paths in (["lens.md"], None):
            with pytest.raises(GitError) as refused:
                repo.commit("too soon", paths)
            assert refused.value.said == "still unmerged: lens.md"

    def test_one_there_before_a_merge_is_not_taken_for_the_merges(self, instance, laptop, own_git):
        (instance / "lens.md").write_text("Stashed.\n")
        own_git(instance, "stash")
        publish(laptop, "lens.md", "Theirs.\n")
        repo = Git(instance)
        repo.fetch()
        repo.merge()
        publish(laptop, "from-laptop.md", "x")
        with pytest.raises(subprocess.CalledProcessError):
            own_git(instance, "stash", "pop")
        repo.fetch()
        with pytest.raises(GitError) as refused:
            repo.merge()
        assert refused.value.said == "still unmerged: lens.md"
        assert repo.unmerged() == ("lens.md",)
        assert not (instance / "from-laptop.md").exists()


class TestCommitEverything:
    def test_it_takes_all_of_the_tree(self, alone, own_git):
        (alone / "lens.md").write_text("Changed.\n")
        (alone / "staged.md").write_text("x")
        own_git(alone, "add", "staged.md")
        (alone / "corpus" / "call.md").unlink()
        (alone / "new.md").write_text("x")
        repo = Git(alone)
        commit = repo.commit("the session's work")
        assert files_in(alone, commit) == {
            "corpus/call.md": "D",
            "lens.md": "M",
            "new.md": "A",
            "staged.md": "A",
        }
        assert repo.changes() == ()

    def test_what_the_owner_ignores_is_left_out(self, alone, owner_ignores):
        owner_ignores("*.gz")
        (alone / "export.gz").write_text("x")
        assert Git(alone).commit("nothing") is None

    def test_a_file_no_longer_tracked_leaves_and_stays_on_disk(self, alone, own_git):
        (alone / ".gitignore").write_text("lens.md\n")
        own_git(alone, "rm", "-q", "--cached", "lens.md")
        commit = Git(alone).commit("untrack")
        assert files_in(alone, commit) == {".gitignore": "A", "lens.md": "D"}
        assert (alone / "lens.md").exists()

    def test_no_link_to_a_repository_inside_is_recorded(self, alone, own_git):
        embed(alone, own_git, "clone")
        embed(alone, own_git, "staged clone")
        own_git(alone, "add", "staged clone")
        repo = Git(alone)
        assert repo.commit("only a clone") is None
        (alone / "lens.md").write_text("Changed.\n")
        assert files_in(alone, repo.commit("the rest")) == {"lens.md": "M"}
        assert repo.changes() == ()

    def test_a_clean_tree_is_no_commit(self, alone):
        assert Git(alone).commit("nothing") is None


class TestFinishingAMerge:
    def test_the_paths_resolved_on_disk_finish_it(self, instance, laptop):
        repo = conflicted(instance, laptop)
        assert repo.merging()
        (instance / "lens.md").write_text("Both.\n")
        (instance / "corpus" / "call.md").write_text("Theirs, not staged.\n")
        commit = repo.finish_merge("Merge the laptop", ["lens.md"])
        assert said(instance, "rev-parse", "HEAD").strip() == commit
        assert len(said(instance, "log", "-1", "--format=%P").split()) == 2
        assert not repo.merging()
        assert states(repo) == {"corpus/call.md": PathState.MODIFIED}
        assert said(instance, "show", "HEAD:lens.md") == "Both.\n"
        assert repo.push().outcome is PushOutcome.PUSHED

    def test_one_already_staged_needs_no_naming(self, instance, laptop, own_git):
        repo = conflicted(instance, laptop)
        (instance / "lens.md").write_text("Both.\n")
        own_git(instance, "add", "lens.md")
        repo.finish_merge("Merge the laptop", [])
        assert repo.changes() == ()

    def test_one_resolved_to_what_we_had_is_still_finished(self, instance, laptop):
        repo = conflicted(instance, laptop)
        (instance / "lens.md").write_text("Ours.\n")
        repo.finish_merge("Keep ours", ["lens.md"])
        assert repo.merge().outcome is MergeOutcome.CURRENT

    def test_one_resolved_by_deleting_it_is_deleted(self, instance, laptop):
        repo = conflicted(instance, laptop)
        (instance / "lens.md").unlink()
        repo.finish_merge("Drop it", ["lens.md"])
        assert said(instance, "ls-files").split() == ["corpus/call.md"]

    def test_a_path_still_in_conflict_refuses_it(self, instance, laptop):
        repo = conflicted(instance, laptop)
        with pytest.raises(GitError) as refused:
            repo.finish_merge("too soon", ["corpus/call.md"])
        assert refused.value.said == "still unmerged: lens.md"

    def test_one_called_resolved_with_its_markers_in_stays_unmerged(self, instance, laptop):
        repo = conflicted(instance, laptop)
        with pytest.raises(GitError) as refused:
            repo.finish_merge("too soon", ["lens.md"])
        assert refused.value.said == "still holds conflict markers: lens.md"
        assert repo.unmerged() == ("lens.md",)

    def test_one_staged_with_its_markers_in_refuses_it(self, instance, laptop, own_git):
        repo = conflicted(instance, laptop)
        own_git(instance, "add", "lens.md")
        with pytest.raises(GitError) as refused:
            repo.finish_merge("too soon", [])
        assert refused.value.said == "still holds conflict markers: lens.md"
        assert repo.merging()

    def test_a_page_that_quotes_a_conflict_does_not_hold_the_merge(self, instance, laptop):
        publish(laptop, "how to merge.md", OPENED + CLOSED)
        repo = conflicted(instance, laptop)
        (instance / "lens.md").write_text("Both.\n")
        repo.finish_merge("Merge the laptop", ["lens.md"])
        assert not repo.merging()

    @pytest.mark.parametrize("staged", [False, True], ids=["named", "staged"])
    @pytest.mark.parametrize("quoter", ["instance", "laptop"])
    def test_a_conflicted_page_that_quotes_a_conflict_can_be_finished(
        self, instance, laptop, own_git, quoter, staged
    ):
        def page(end: str, *, quotes: bool) -> str:
            return "Merging.\n" + (OPENED + CLOSED if quotes else "") + "Middle.\n" * 9 + end

        publish(laptop, "how to.md", page("End.\n", quotes=False))
        repo = Git(instance)
        repo.fetch()
        repo.merge()
        publish(laptop, "how to.md", page("Their end.\n", quotes=quoter == "laptop"))
        (instance / "how to.md").write_text(page("Our end.\n", quotes=quoter == "instance"))
        repo.commit("ours", ["how to.md"])
        repo.fetch()
        assert repo.merge().conflicts == ("how to.md",)
        with pytest.raises(GitError) as refused:
            repo.finish_merge("too soon", ["how to.md"])
        assert refused.value.said == "still holds conflict markers: how to.md"
        (instance / "how to.md").write_text(page("Both ends.\n", quotes=True))
        if staged:
            own_git(instance, "add", "how to.md")
        repo.finish_merge("Merge the laptop", [] if staged else ["how to.md"])
        assert not repo.merging()

    def test_a_conflicted_page_renamed_here_quotes_what_it_did_under_its_old_name(
        self, instance, laptop, own_git
    ):
        middle = "Middle.\n" * 9
        publish(laptop, "how to.md", f"Merging.\n{middle}End.\n")
        repo = Git(instance)
        repo.fetch()
        repo.merge()
        quoting = f"Merging.\n{OPENED}{CLOSED}{middle}"
        publish(laptop, "how to.md", f"{quoting}Their end.\n")
        own_git(instance, "mv", "how to.md", "guide.md")
        (instance / "guide.md").write_text(f"Merging.\n{middle}Our end.\n")
        repo.commit("rename")
        repo.fetch()
        assert repo.merge().conflicts == ("guide.md",)
        (instance / "guide.md").write_text(f"{quoting}Both ends.\n")
        repo.finish_merge("Merge the laptop", ["guide.md"])
        assert not repo.merging()

    def test_what_still_holds_it_is_told_a_path_at_a_time(self, instance, laptop):
        repo = conflicted(instance, laptop)
        assert repo.unsettled([]) == {"lens.md": "still unmerged"}
        assert repo.unsettled(["lens.md"]) == {"lens.md": "still holds conflict markers"}
        (instance / "lens.md").write_text("Both.\n")
        assert repo.unsettled(["lens.md"]) == {}

    def test_what_is_unmerged_and_what_is_marked_are_told_apart(self, instance, laptop):
        (laptop / "corpus" / "call.md").write_text("Theirs.\n")
        Git(laptop).commit("theirs", ["corpus"])
        (instance / "corpus" / "call.md").write_text("Ours.\n")
        Git(instance).commit("ours", ["corpus"])
        publish(laptop, "lens.md", "Theirs.\n")
        (instance / "lens.md").write_text("Ours.\n")
        repo = Git(instance)
        repo.commit("ours", ["lens.md"])
        repo.fetch()
        assert repo.merge().conflicts == ("corpus/call.md", "lens.md")
        with pytest.raises(GitError) as refused:
            repo.finish_merge("too soon", ["lens.md"])
        assert refused.value.said == (
            "still unmerged: corpus/call.md; still holds conflict markers: lens.md"
        )

    def test_with_no_merge_in_progress_it_raises(self, alone):
        with pytest.raises(GitError):
            Git(alone).finish_merge("nothing", [])

    def test_no_other_commit_finishes_it(self, instance, laptop, own_git):
        repo = conflicted(instance, laptop)
        own_git(instance, "add", "lens.md")
        (instance / "capture.md").write_text("x")
        for paths in (["capture.md"], None):
            with pytest.raises(GitError):
                repo.commit("capture", paths)
        assert repo.merging()

    def test_no_other_merge_starts_over_it(self, instance, laptop, own_git):
        repo = conflicted(instance, laptop)
        own_git(instance, "add", "lens.md")
        with pytest.raises(GitError) as refused:
            repo.merge()
        assert refused.value.said == "an earlier merge is not finished"
        assert repo.merging()


class TestFetchAndMerge:
    def test_nothing_new_is_already_current(self, instance):
        repo = Git(instance)
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.CURRENT

    def test_the_other_machines_commits_come_in(self, instance, laptop):
        publish(laptop, "from-laptop.md", "x")
        repo = Git(instance)
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert (instance / "from-laptop.md").exists()
        assert not repo.unpushed()

    @pytest.mark.parametrize(
        ("setting", "value"),
        [
            pytest.param("pull.rebase", "true", id="pull rebases"),
            pytest.param("merge.ff", "only", id="only fast-forwards"),
            pytest.param("branch.main.mergeOptions", "--squash", id="the branch squashes"),
            pytest.param("branch.main.mergeOptions", "--no-commit", id="the branch stops short"),
            pytest.param("branch.main.mergeOptions", "-s ours", id="the branch keeps its own"),
            pytest.param("merge.verifySignatures", "true", id="only signed commits"),
        ],
    )
    def test_diverged_histories_merge_whatever_the_owner_set(
        self, instance, laptop, own_git, setting, value
    ):
        own_git(instance, "config", setting, value)
        publish(laptop, "from-laptop.md", "x")
        (instance / "ours.md").write_text("x")
        repo = Git(instance)
        ours = repo.commit("ours", ["ours.md"])
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.MERGED
        parents = said(instance, "log", "-1", "--format=%P").split()
        assert parents == [ours, said(laptop, "rev-parse", "HEAD").strip()]
        assert said(instance, "log", "-1", "--format=%s") == (
            "Merge remote-tracking branch 'origin/main'\n"
        )

    def test_a_fast_forward_makes_no_merge_commit_whatever_the_owner_set(
        self, instance, laptop, own_git
    ):
        own_git(instance, "config", "merge.ff", "false")
        publish(laptop, "from-laptop.md", "x")
        repo = Git(instance)
        repo.fetch()
        repo.merge()
        assert said(instance, "rev-parse", "HEAD") == said(laptop, "rev-parse", "HEAD")

    def test_what_each_side_added_to_a_union_file_is_kept(self, instance, laptop):
        (laptop / ".gitattributes").write_text("*.jsonl merge=union\n")
        (laptop / "log.jsonl").write_text("1\n")
        Git(laptop).commit("log")
        Git(laptop).push()
        repo = Git(instance)
        repo.fetch()
        repo.merge()
        publish(laptop, "log.jsonl", "1\n2\n")
        (instance / "log.jsonl").write_text("1\n3\n")
        repo.commit("ours")
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert (instance / "log.jsonl").read_text() == "1\n3\n2\n"

    @pytest.mark.parametrize("diverged", [False, True], ids=["fast-forward", "diverged"])
    def test_what_is_uncommitted_elsewhere_stays_as_it_is(
        self, instance, laptop, own_git, diverged
    ):
        publish(laptop, "from-laptop.md", "x")
        repo = Git(instance)
        if diverged:
            (instance / "ours.md").write_text("x")
            repo.commit("ours", ["ours.md"])
        (instance / "lens.md").write_text("Staged.\n")
        own_git(instance, "add", "lens.md")
        (instance / "corpus" / "call.md").write_text("Not staged.\n")
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert said(instance, "status", "--porcelain") == " M corpus/call.md\nM  lens.md\n"

    def test_a_hook_that_refuses_merge_commits_is_not_asked(self, instance, laptop):
        publish(laptop, "from-laptop.md", "x")
        (instance / "ours.md").write_text("x")
        repo = Git(instance)
        repo.commit("ours", ["ours.md"])
        repo.fetch()
        executable(instance / ".git" / "hooks" / "pre-merge-commit", "exit 1")
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert repo.changes() == ()

    def test_a_conflict_names_its_paths(self, instance, laptop):
        repo = conflicted(instance, laptop)
        assert repo.unmerged() == ("lens.md",)
        assert states(repo) == {"lens.md": PathState.UNMERGED}

    def test_a_conflict_is_a_persons_to_settle_whatever_the_owner_set(
        self, instance, laptop, own_git
    ):
        own_git(instance, "config", "branch.main.mergeOptions", "-X theirs")
        conflicted(instance, laptop)

    def test_no_hook_stops_a_conflict_short(self, instance, laptop):
        publish(laptop, "lens.md", "Theirs.\n")
        (instance / "lens.md").write_text("Ours.\n")
        repo = Git(instance)
        repo.commit("ours", ["lens.md"])
        repo.fetch()
        executable(instance / ".git" / "hooks" / "reference-transaction", "exit 1")
        assert repo.merge().conflicts == ("lens.md",)
        assert repo.merging()

    def test_a_page_deleted_here_that_both_sides_changed_is_in_conflict(self, instance, laptop):
        publish(laptop, "lens.md", "Theirs.\n")
        (instance / "lens.md").write_text("Ours.\n")
        repo = Git(instance)
        repo.commit("ours", ["lens.md"])
        (instance / "lens.md").unlink()
        repo.fetch()
        merge = repo.merge()
        assert merge.outcome is MergeOutcome.CONFLICTED
        assert merge.conflicts == ("lens.md",)
        assert repo.merging()

    def test_a_conflict_keeps_an_edit_that_is_not_in_its_way(self, instance, laptop):
        (instance / "corpus" / "call.md").write_text("Being written.\n")
        conflicted(instance, laptop)
        assert (instance / "corpus" / "call.md").read_text() == "Being written.\n"

    @pytest.mark.parametrize("staged", [False, True], ids=["in the way", "staged elsewhere"])
    def test_a_conflict_over_uncommitted_changes_is_refused_without_touching_them(
        self, instance, laptop, own_git, staged
    ):
        publish(laptop, "lens.md", "Theirs.\n")
        (instance / "lens.md").write_text("Ours.\n")
        repo = Git(instance)
        repo.commit("ours", ["lens.md"])
        path = "corpus/call.md" if staged else "lens.md"
        (instance / path).write_text("Being written.\n")
        if staged:
            own_git(instance, "add", path)
        written, listed = (instance / path).stat(), repo.changes()
        repo.fetch()
        with pytest.raises(GitError) as refused:
            repo.merge()
        assert refused.value.said.endswith(f"uncommitted: {path}")
        # Git's own refusal writes such a file again, by way of what was committed.
        assert (instance / path).stat() == written
        assert repo.changes() == listed
        assert not repo.merging()

    def test_a_conflict_git_remembers_resolving_is_still_a_conflict(
        self, instance, laptop, own_git
    ):
        own_git(instance, "config", "rerere.enabled", "true")
        own_git(instance, "config", "rerere.autoUpdate", "true")
        repo = conflicted(instance, laptop)
        (instance / "lens.md").write_text("Both.\n")
        repo.finish_merge("resolve it", ["lens.md"])
        own_git(instance, "reset", "-q", "--hard", "HEAD~1")
        assert repo.merge().conflicts == ("lens.md",)

    def test_an_edit_in_the_way_is_an_error_and_is_kept(self, instance, laptop, own_git):
        own_git(instance, "config", "merge.autoStash", "true")
        publish(laptop, "lens.md", "Theirs.\n")
        (instance / "lens.md").write_text("Being written.\n")
        repo = Git(instance)
        repo.fetch()
        with pytest.raises(GitError) as refused:
            repo.merge()
        assert "lens.md" in refused.value.said
        assert "left as they are" not in refused.value.said
        assert (instance / "lens.md").read_text() == "Being written.\n"

    def test_a_branch_with_no_upstream_set_uses_the_origins(self, instance, laptop, own_git):
        own_git(instance, "branch", "--unset-upstream")
        publish(laptop, "from-laptop.md", "x")
        repo = Git(instance)
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.MERGED
        (instance / "ours.md").write_text("x")
        repo.commit("ours", ["ours.md"])
        assert repo.push().outcome is PushOutcome.PUSHED
        assert not repo.unpushed()

    def test_a_tag_named_like_the_branch_changes_nothing(self, instance, laptop, own_git):
        own_git(instance, "tag", "main")
        own_git(instance, "tag", "origin/main")
        publish(laptop, "from-laptop.md", "x")
        (instance / "ours.md").write_text("x")
        repo = Git(instance)
        repo.commit("ours", ["ours.md"])
        assert repo.push().outcome is PushOutcome.MOVED
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert repo.unpushed()
        assert repo.push().outcome is PushOutcome.PUSHED
        assert not repo.unpushed()
        assert said(instance.parent / "origin.git", "for-each-ref", "--format=%(refname)") == (
            "refs/heads/main\n"
        )

    def test_a_file_added_to_a_directory_renamed_here_lands_where_it_was_put(
        self, instance, laptop, own_git
    ):
        publish(laptop, "corpus/new.md", "x")
        own_git(instance, "mv", "corpus", "items")
        own_git(instance, "commit", "-q", "-m", "rename")
        repo = Git(instance)
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert (instance / "corpus" / "new.md").exists()

    def test_an_origin_with_no_branch_yet_is_current(self, tmp_path, alone, own_git):
        own_git(tmp_path, "init", "-q", "--bare", "empty.git")
        own_git(alone, "remote", "add", "origin", str(tmp_path / "empty.git"))
        repo = Git(alone)
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.CURRENT
        assert repo.unpushed()
        assert repo.push().outcome is PushOutcome.PUSHED
        assert not repo.unpushed()

    def test_a_repository_with_no_commit_has_nothing_to_merge_into(
        self, tmp_path, instance, own_git
    ):
        fresh = tmp_path / "fresh"
        fresh.mkdir()
        own_git(fresh, "init", "-q", "-b", "main")
        own_git(fresh, "remote", "add", "origin", str(instance.parent / "origin.git"))
        repo = Git(fresh)
        repo.fetch()
        with pytest.raises(GitError):
            repo.merge()


class TestCheckBranch:
    def test_a_branch_that_follows_itself_or_nothing_is_fine(self, instance, alone):
        Git(instance).check_branch()
        Git(alone).check_branch()

    @pytest.mark.parametrize("follows", ["origin/main", "main"], ids=["the origin's", "a local"])
    def test_a_branch_that_follows_another_is_refused_and_never_pushed(
        self, instance, own_git, follows
    ):
        own_git(instance, "checkout", "-q", "--track", "-b", "draft", follows)
        own_git(instance, "commit", "-q", "--allow-empty", "-m", "draft")
        repo = Git(instance)
        for call in (repo.check_branch, repo.push, repo.merge, repo.fetch, repo.unpushed):
            with pytest.raises(GitError) as refused:
                call()
            assert "draft is checked out and follows main" in refused.value.said
        assert said(instance.parent / "origin.git", "log", "--all", "--format=%s") == "first\n"

    def test_no_branch_checked_out_is_refused(self, instance, own_git):
        own_git(instance, "checkout", "-q", "--detach")
        with pytest.raises(GitError) as refused:
            Git(instance).check_branch()
        assert refused.value.said == "no branch is checked out"


@pytest.fixture
def shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], None]:
    """Run a script in the instance each time git is asked for one of its commands."""

    def before(command: str, script: str) -> None:
        executable(
            tmp_path / "bin" / "git",
            f'for arg in "$@"; do if [ "$arg" = "{command}" ]; then ( cd "$2" && {script} )'
            f' || exit $?; fi; done\nexec "$REAL_GIT" "$@"',
        )
        monkeypatch.setenv("REAL_GIT", str(shutil.which("git")))
        monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")

    return before


NOW = datetime.datetime(2026, 12, 22, 5, 41, tzinfo=datetime.UTC)


class TestSettingAside:
    """What git ignores it takes for a file nobody wants, and a merge writes over it."""

    ASIDE = "cache/set-aside/2026-12-22T054100.000000Z"

    def test_an_ignored_file_the_merge_has_another_for_is_kept(
        self, instance, laptop, owner_ignores
    ):
        owner_ignores("*.gz")
        publish(laptop, "export.gz", "Theirs.\n")
        (instance / "export.gz").write_text("Ours, ignored.\n")
        repo = Git(instance, now=lambda: NOW)
        repo.fetch()
        merge = repo.merge()
        assert merge.outcome is MergeOutcome.MERGED
        assert merge.set_aside == (f"{self.ASIDE}/export.gz",)
        assert (instance / self.ASIDE / "export.gz").read_text() == "Ours, ignored.\n"
        assert (instance / "export.gz").read_text() == "Theirs.\n"

    def test_a_conflict_says_what_was_set_aside_too(self, instance, laptop, owner_ignores):
        owner_ignores("*.gz")
        publish(laptop, "export.gz", "Theirs.\n")
        publish(laptop, "lens.md", "Theirs.\n")
        (instance / "lens.md").write_text("Ours.\n")
        (instance / "export.gz").write_text("Ours, ignored.\n")
        repo = Git(instance, now=lambda: NOW)
        repo.commit("ours", ["lens.md"])
        repo.fetch()
        merge = repo.merge()
        assert merge.outcome is MergeOutcome.CONFLICTED
        assert merge.set_aside == (f"{self.ASIDE}/export.gz",)

    def test_one_the_same_as_the_merges_stays(self, instance, laptop, owner_ignores):
        owner_ignores("*.gz")
        publish(laptop, "export.gz", "The same.\n")
        (instance / "export.gz").write_text("The same.\n")
        repo = Git(instance)
        repo.fetch()
        assert repo.merge().set_aside == ()
        assert not (instance / "cache").exists()

    def test_one_the_same_as_a_conflicting_merges_does_not_hold_it_up(
        self, instance, laptop, owner_ignores
    ):
        owner_ignores("*.gz")
        publish(laptop, "export.gz", "The same.\n")
        (instance / "export.gz").write_text("The same.\n")
        conflicted(instance, laptop)

    @pytest.mark.parametrize("theirs", ["Theirs.\n", "Ours, ignored.\n"], ids=["other", "same"])
    def test_one_whose_name_differs_in_case_alone_is_kept(
        self, instance, laptop, owner_ignores, theirs
    ):
        if tells_case_apart(instance):
            pytest.skip("this disk tells names apart by case")
        owner_ignores("export.gz")
        publish(laptop, "Export.gz", theirs)
        (instance / "export.gz").write_text("Ours, ignored.\n")
        repo = Git(instance, now=lambda: NOW)
        repo.fetch()
        assert repo.merge().set_aside == (f"{self.ASIDE}/export.gz",)
        assert (instance / self.ASIDE / "export.gz").read_text() == "Ours, ignored.\n"
        assert (instance / "Export.gz").read_text() == theirs

    def test_one_where_the_merge_needs_a_directory_is_kept(self, instance, laptop, owner_ignores):
        owner_ignores("exports")
        (laptop / "exports").mkdir()
        (laptop / "exports" / "may.md").write_text("x")
        Git(laptop).commit("exports", ["exports/may.md"])
        Git(laptop).push()
        (instance / "exports").write_text("Ours, ignored.\n")
        repo = Git(instance, now=lambda: NOW)
        repo.fetch()
        assert repo.merge().set_aside == (f"{self.ASIDE}/exports",)
        assert (instance / self.ASIDE / "exports").read_text() == "Ours, ignored.\n"
        assert (instance / "exports" / "may.md").exists()

    def test_those_in_a_directory_where_the_merge_has_a_file_are_kept(
        self, instance, laptop, owner_ignores
    ):
        owner_ignores("*.gz")
        publish(laptop, "exports", "x")
        (instance / "exports" / "old").mkdir(parents=True)
        for name in ("a.gz", "old/b.gz"):
            (instance / "exports" / name).write_text("Ours, ignored.\n")
        repo = Git(instance, now=lambda: NOW)
        repo.fetch()
        assert repo.merge().set_aside == (
            f"{self.ASIDE}/exports/a.gz",
            f"{self.ASIDE}/exports/old/b.gz",
        )
        assert (instance / "exports").read_text() == "x"

    def test_an_ignored_repository_where_the_merge_has_a_file_is_kept_whole(
        self, instance, laptop, own_git, owner_ignores
    ):
        owner_ignores("clone/")
        publish(laptop, "clone", "x")
        embed(instance, own_git, "clone")
        repo = Git(instance, now=lambda: NOW)
        repo.fetch()
        assert repo.merge().set_aside == (f"{self.ASIDE}/clone",)
        kept = instance / self.ASIDE / "clone"
        assert (kept / "note.md").read_text() == "x"
        assert said(kept, "log", "--format=%s") == "set up\n"

    def test_any_other_repository_there_refuses_the_merge(self, instance, laptop, own_git):
        publish(laptop, "clone", "x")
        embed(instance, own_git, "clone")
        repo = Git(instance)
        repo.fetch()
        with pytest.raises(GitError):
            repo.merge()
        assert said(instance / "clone", "log", "--format=%s") == "set up\n"
        assert (instance / "clone" / "note.md").exists()

    def test_one_the_merge_does_not_touch_stays(self, instance, laptop, owner_ignores):
        owner_ignores("*.gz")
        publish(laptop, "from-laptop.md", "x")
        (instance / "export.gz").write_text("Ours, ignored.\n")
        repo = Git(instance)
        repo.fetch()
        assert repo.merge().set_aside == ()
        assert (instance / "export.gz").exists()

    def test_one_whose_place_is_taken_when_the_merge_fails_is_named_where_it_is(
        self, instance, laptop, owner_ignores, shim
    ):
        owner_ignores("*.gz")
        publish(laptop, "export.gz", "Theirs.\n")
        (instance / "export.gz").write_text("Ours, ignored.\n")
        repo = Git(instance, now=lambda: NOW)
        repo.fetch()
        shim("merge", "echo Session. > export.gz && exit 1")
        with pytest.raises(GitError) as failed:
            repo.merge()
        assert f"{self.ASIDE}/export.gz" in failed.value.said
        assert (instance / "export.gz").read_text() == "Session.\n"
        assert (instance / self.ASIDE / "export.gz").read_text() == "Ours, ignored.\n"

    def test_one_that_cannot_be_moved_stops_the_merge(self, instance, laptop, owner_ignores):
        owner_ignores("*.gz")
        publish(laptop, "export.gz", "Theirs.\n")
        (instance / "export.gz").write_text("Ours, ignored.\n")
        (instance / "cache").write_text("a file where the directory belongs")
        repo = Git(instance)
        repo.fetch()
        with pytest.raises(GitError):
            repo.merge()
        assert (instance / "export.gz").read_text() == "Ours, ignored.\n"


# A stand-in for LFS: a file whose content the machine can't get fails to
# check out while `offline` exists beside the repositories.
SMUDGE = """
content=$(cat)
case "$content" in *"not here"*) if [ -e "$ROOT/offline" ]; then exit 1; fi;; esac
printf '%s\\n' "$content"
"""


@pytest.fixture
def offline(tmp_path: Path, instance: Path, laptop: Path, own_git, monkeypatch) -> Path:
    """The instance fetched up to a laptop whose newest media it can't get, and its switch.

    The laptop changed ``corpus/call.md`` and ``media/item/a.mp4``, deleted
    ``old.md``, and added the rest of what it holds.
    """
    monkeypatch.setenv("ROOT", str(tmp_path))
    executable(tmp_path / "smudge", SMUDGE)
    own_git(tmp_path, "config", "--global", "filter.media.smudge", str(tmp_path / "smudge"))
    own_git(tmp_path, "config", "--global", "filter.media.clean", "cat")
    own_git(tmp_path, "config", "--global", "filter.media.required", "true")
    (laptop / ".gitattributes").write_text("media/** filter=media\n")
    (laptop / "media" / "item").mkdir(parents=True)
    (laptop / "media" / "item" / "a.mp4").write_text("a video\n")
    (laptop / "old.md").write_text("Old.\n")
    ours = Git(laptop)
    ours.commit("before")
    ours.push()
    Git(instance).fetch()
    Git(instance).merge()

    (laptop / "corpus" / "call.md").write_text("Theirs.\n")
    (laptop / "corpus" / "new.md").write_text("Theirs, new.\n")
    (laptop / "aside").mkdir()
    (laptop / "aside" / "export.gz").write_text("Theirs, new.\n")
    (laptop / "old.md").unlink()
    (laptop / "media" / "item" / "a.mp4").write_text("a video not here\n")
    (laptop / "media" / "later").mkdir()
    (laptop / "media" / "later" / "b.mp4").write_text("another not here\n")
    ours.commit("after")
    ours.push()
    Git(instance).fetch()
    switch = tmp_path / "offline"
    switch.touch()
    return switch


STOPS = "kill -INT $TESTS; sleep 60"


@pytest.fixture
def moments(
    tmp_path: Path, monkeypatch, shim: Callable[[str, str], None], signer: Callable[[str], None]
) -> dict[str, Callable[[str], None]]:
    """Each moment of the instance's merge, with how to have a script run at it, once."""
    monkeypatch.setenv("TESTS", str(os.getpid()))
    once = "[ -e .git/once ] || {{ touch .git/once; {}; }}".format
    hooks = tmp_path / "instance" / ".git" / "hooks"
    # Asked about every reference git changes, before and after it does.
    moving = '[ "$1" = prepared ] && grep -q refs/heads/main || exit 0\n'
    return {
        "while it is worked out": lambda script: shim("merge-tree", once(script)),
        "while it is signed": lambda script: signer(f"{once(script)}\n{SIGNS}"),
        "as git starts": lambda script: shim("merge", once(script)),
        "among the files": lambda script: executable(tmp_path / "smudge", f"{once(script)}\ncat"),
        "as HEAD moves": lambda script: executable(
            hooks / "reference-transaction", moving + once(script)
        ),
        "once it has": lambda script: executable(hooks / "post-merge", once(script)),
    }


class TestAMergeThatDies:
    @pytest.mark.parametrize("diverged", [False, True], ids=["fast-forward", "diverged"])
    def test_what_it_wrote_is_put_back_and_it_goes_through_later(
        self, instance, offline, owner_ignores, diverged
    ):
        owner_ignores("*.gz")
        repo = Git(instance)
        if diverged:
            (instance / "ours.md").write_text("x")
            repo.commit("ours", ["ours.md"])
        (instance / "lens.md").write_text("Being written.\n")
        (instance / "notes").mkdir()
        (instance / "notes" / "draft.md").write_text("Being written.\n")
        before, listed = content(instance), repo.changes()
        with pytest.raises(GitError) as failed:
            repo.merge()
        assert "smudge filter media failed" in failed.value.said
        assert content(instance) == before
        assert repo.changes() == listed
        assert not (instance / "aside").exists()
        offline.unlink()
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert (instance / "media" / "later" / "b.mp4").read_text() == "another not here\n"
        assert repo.changes() == listed

    def test_a_staged_edit_is_kept_staged(self, instance, offline, own_git):
        del offline
        (instance / "lens.md").write_text("Staged.\n")
        own_git(instance, "add", "lens.md")
        repo = Git(instance)
        with pytest.raises(GitError):
            repo.merge()
        assert states(repo) == {"lens.md": PathState.MODIFIED}
        assert said(instance, "diff", "--cached", "--name-only") == "lens.md\n"

    @pytest.mark.parametrize("written", ["Ours, ignored.\n", "Theirs, new.\n"])
    def test_a_file_the_owner_ignores_is_as_it_was(self, instance, offline, owner_ignores, written):
        del offline
        owner_ignores("*.gz")
        (instance / "aside").mkdir()
        (instance / "aside" / "export.gz").write_text(written)
        before = content(instance)
        with pytest.raises(GitError):
            Git(instance).merge()
        assert content(instance) == before

    @pytest.mark.parametrize("ignored", [True, False], ids=["ignored", "untracked"])
    def test_a_file_where_the_merge_needs_a_directory_is_as_it_was(
        self, instance, offline, owner_ignores, ignored
    ):
        del offline
        owner_ignores("aside" if ignored else "*.zip")
        (instance / "aside").write_text("")
        before = content(instance)
        with pytest.raises(GitError) as failed:
            Git(instance).merge()
        assert "put back" not in failed.value.said
        assert content(instance) == before

    def test_a_page_deleted_here_and_not_committed_is_still_deleted(self, instance, offline):
        del offline
        (instance / "corpus" / "call.md").unlink()
        before = content(instance)
        repo = Git(instance)
        with pytest.raises(GitError):
            repo.merge()
        assert content(instance) == before
        assert states(repo) == {"corpus/call.md": PathState.DELETED}

    def test_a_file_someone_untracked_meanwhile_stays_untracked(self, instance, laptop, shim):
        publish(laptop, "lens.md", "Theirs.\n")
        repo = Git(instance)
        repo.fetch()
        before = content(instance)
        shim("merge", "git rm -q --cached lens.md")
        with pytest.raises(GitError):
            repo.merge()
        assert content(instance) == before
        assert said(instance, "ls-files") == "corpus/call.md\n"

    def test_a_file_someone_deleted_and_staged_meanwhile_stays_deleted(
        self, instance, laptop, shim
    ):
        publish(laptop, "lens.md", "Theirs.\n")
        repo = Git(instance)
        repo.fetch()
        shim("merge", "git rm -q lens.md")
        with pytest.raises(GitError):
            repo.merge()
        assert states(repo) == {"lens.md": PathState.DELETED}

    def test_a_link_to_a_repository_the_other_machine_recorded_is_no_hindrance(
        self, instance, laptop, offline, own_git
    ):
        embed(laptop, own_git, "clone")
        own_git(laptop, "add", "clone")
        own_git(laptop, "commit", "-q", "-m", "link")
        own_git(laptop, "push", "-q")
        repo = Git(instance)
        repo.fetch()
        before = content(instance)
        with pytest.raises(GitError) as failed:
            repo.merge()
        assert "left as they are" not in failed.value.said
        assert content(instance) == before
        assert said(instance, "status", "--porcelain") == ""
        offline.unlink()
        assert repo.merge().outcome is MergeOutcome.MERGED

    @pytest.mark.parametrize("edited", [False, True], ids=["moved alone", "edited too"])
    def test_a_rename_of_case_alone_is_undone(self, instance, laptop, offline, own_git, edited):
        if tells_case_apart(instance):
            pytest.skip("this disk tells names apart by case")
        own_git(laptop, "mv", "lens.md", "Lens.md")
        if edited:
            (laptop / "Lens.md").write_text("Theirs.\n")
        own_git(laptop, "commit", "-q", "-a", "-m", "rename")
        own_git(laptop, "push", "-q")
        repo = Git(instance)
        repo.fetch()
        before = content(instance)
        with pytest.raises(GitError) as failed:
            repo.merge()
        assert "left as they are" not in failed.value.said
        assert content(instance) == before
        assert repo.changes() == ()
        offline.unlink()
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert content(instance)["Lens.md"] == (laptop / "Lens.md").read_bytes()

    def test_a_rename_of_case_alone_git_refuses_leaves_the_page(self, instance, laptop, own_git):
        if tells_case_apart(instance):
            pytest.skip("this disk tells names apart by case")
        own_git(laptop, "mv", "lens.md", "Lens.md")
        (laptop / "Lens.md").write_text("Theirs.\n")
        own_git(laptop, "commit", "-q", "-a", "-m", "rename")
        publish(laptop, "corpus/call.md", "Theirs.\n")
        (instance / "corpus" / "call.md").write_text("Being written.\n")
        before = content(instance)
        repo = Git(instance)
        repo.fetch()
        with pytest.raises(GitError) as failed:
            repo.merge()
        assert "left as they are" not in failed.value.said
        assert content(instance) == before

    def test_an_ignored_file_whose_name_differs_in_case_alone_is_put_back(
        self, instance, offline, owner_ignores
    ):
        del offline
        if tells_case_apart(instance):
            pytest.skip("this disk tells names apart by case")
        owner_ignores("Export.gz")
        (instance / "aside").mkdir()
        (instance / "aside" / "Export.gz").write_text("Ours, ignored.\n")
        before = content(instance)
        with pytest.raises(GitError):
            Git(instance).merge()
        assert content(instance) == before

    @pytest.mark.usefixtures("offline")
    @pytest.mark.parametrize("ends", ["exit 1", STOPS], ids=["fails", "is stopped"])
    @pytest.mark.parametrize("style", ["merge", "zdiff3"])
    def test_one_that_would_conflict_is_put_back_until_it_has(
        self, instance, own_git, moments, ends, style
    ):
        own_git(instance, "config", "merge.conflictStyle", style)
        (instance / "corpus" / "call.md").write_text("Ours.\n")
        repo = Git(instance)
        repo.commit("ours", ["corpus"])
        before = content(instance)
        moments["among the files"](ends)
        with pytest.raises((GitError, KeyboardInterrupt)) as failed:
            repo.merge()
        assert "left as they are" not in str(failed.value)
        assert content(instance) == before
        assert repo.changes() == ()
        assert not repo.merging()
        assert repo.merge().conflicts == ("corpus/call.md",)

    def test_one_stopped_once_it_was_in_conflict_stays_in_conflict(
        self, instance, laptop, shim, monkeypatch
    ):
        monkeypatch.setenv("TESTS", str(os.getpid()))
        publish(laptop, "lens.md", "Theirs.\n")
        (instance / "lens.md").write_text("Ours.\n")
        repo = Git(instance)
        repo.commit("ours", ["lens.md"])
        repo.fetch()
        shim(
            "merge",
            "[ -e .git/once ] || { touch .git/once;"
            ' "$REAL_GIT" merge -q origin/main; kill -INT $TESTS; sleep 60; }',
        )
        with pytest.raises(KeyboardInterrupt):
            repo.merge()
        assert repo.merging()
        assert repo.unmerged() == ("lens.md",)

    @pytest.mark.usefixtures("offline")
    @pytest.mark.parametrize("ends", ["exit 1", STOPS], ids=["fails", "is stopped"])
    @pytest.mark.parametrize("written", ["", "Thei"], ids=["nothing", "a part"])
    def test_a_file_git_had_not_finished_writing_is_put_back(
        self, instance, moments, ends, written
    ):
        before = content(instance)
        moments["among the files"](
            f"printf '{written}' | tee corpus/call.md > corpus/new.md; {ends}"
        )
        with pytest.raises((GitError, KeyboardInterrupt)) as failed:
            Git(instance).merge()
        assert "left as they are" not in str(failed.value)
        assert content(instance) == before
        assert Git(instance).changes() == ()

    def test_one_stopped_before_it_said_whose_merge_it_is_can_be_finished(
        self, instance, laptop, moments
    ):
        publish(laptop, "lens.md", "Theirs.\n")
        (instance / "lens.md").write_text("Ours.\n")
        repo = Git(instance)
        repo.commit("ours", ["lens.md"])
        repo.fetch()
        # Git writes the index first, then these.
        moments["as git starts"](f'"$REAL_GIT" "$@"; rm .git/MERGE_HEAD .git/MERGE_MODE; {STOPS}')
        with pytest.raises(KeyboardInterrupt):
            repo.merge()
        (instance / "lens.md").write_text("Both.\n")
        repo.finish_merge("Merge the laptop", ["lens.md"])
        assert said(instance, "rev-parse", "HEAD^2") == said(laptop, "rev-parse", "HEAD")

    def test_somebody_elses_conflict_is_not_taken_for_the_merges(
        self, instance, laptop, own_git, moments
    ):
        (instance / "corpus" / "call.md").write_text("Stashed.\n")
        own_git(instance, "stash")
        (instance / "corpus" / "call.md").write_text("Ours.\n")
        (instance / "lens.md").write_text("Ours.\n")
        repo = Git(instance)
        repo.commit("ours")
        publish(laptop, "lens.md", "Theirs.\n")
        repo.fetch()
        moments["as git starts"]("git stash pop -q")
        with pytest.raises(GitError):
            repo.merge()
        assert repo.unmerged() == ("corpus/call.md",)
        assert not repo.merging()

    @pytest.mark.parametrize("ends", ["exit 1", "kill -INT $TESTS; sleep 60"])
    def test_what_a_session_saves_meanwhile_is_kept(
        self, tmp_path, instance, offline, monkeypatch, ends
    ):
        del offline
        monkeypatch.setenv("TESTS", str(os.getpid()))
        saved = ["corpus/call.md", "corpus/new.md", "media/later/b.mp4"]
        saves = "mkdir -p media/later; " + "".join(f"echo Session. > {path}; " for path in saved)
        executable(tmp_path / "smudge", SMUDGE.replace("exit 1", saves + ends))
        before = content(instance)
        with pytest.raises((GitError, KeyboardInterrupt)) as failed:
            Git(instance).merge()
        assert content(instance) == before | dict.fromkeys(saved, b"Session.\n")
        if isinstance(failed.value, GitError):
            assert failed.value.said.endswith(
                "left as they are: corpus/call.md, corpus/new.md\n"
                "left as they are, as what the merge writes there could not be read: "
                "media/later/b.mp4"
            )

    @pytest.mark.parametrize("diverged", [False, True], ids=["fast-forward", "diverged"])
    @pytest.mark.parametrize("path", ["corpus/call.md", "corpus/new.md"])
    def test_one_refused_for_a_file_saved_since_it_was_worked_out_changes_nothing(
        self, instance, offline, shim, diverged, path
    ):
        offline.unlink()
        repo = Git(instance)
        if diverged:
            (instance / "ours.md").write_text("x")
            repo.commit("ours", ["ours.md"])
        before = content(instance)
        shim("merge", f"echo Session. > {path}")
        with pytest.raises(GitError) as failed:
            repo.merge()
        assert f"would be overwritten by merge:\n\t{path}\n" in failed.value.said
        assert content(instance) == before | {path: b"Session.\n"}

    @pytest.mark.usefixtures("offline")
    @pytest.mark.parametrize("diverged", [False, True], ids=["fast-forward", "diverged"])
    @pytest.mark.parametrize(
        ("path", "saved"),
        [
            pytest.param("corpus/call.md", "Thei", id="the start of a changed page"),
            pytest.param("corpus/new.md", "Thei", id="the start of a new page"),
            pytest.param("corpus/new.md", "", id="an empty new page"),
            pytest.param("corpus/call.md", "Theirs.\n", id="all of a changed page"),
        ],
    )
    def test_one_saved_since_that_is_part_of_what_comes_in_is_still_the_sessions(
        self, instance, shim, path, saved, diverged
    ):
        repo = Git(instance)
        if diverged:
            (instance / "ours.md").write_text("x")
            repo.commit("ours", ["ours.md"])
        before = content(instance)
        shim("merge", f"rm lens.md; echo Session. > old.md; printf '{saved}' > {path}")
        with pytest.raises(GitError):
            repo.merge()
        del before["lens.md"]
        assert content(instance) == before | {path: saved.encode(), "old.md": b"Session.\n"}

    @pytest.mark.usefixtures("offline")
    @pytest.mark.parametrize(
        "meanwhile",
        [
            "git commit -q --allow-empty -m Another.",
            "git rev-parse origin/main > .git/MERGE_HEAD",
            """git ls-files -s lens.md | sed 's/ 0/ 1/' | git update-index --index-info""",
            "touch .git/index.lock",
        ],
        ids=["HEAD has moved", "another merge has begun", "a file is in conflict", "it is locked"],
    )
    def test_one_saved_since_is_kept_however_git_refuses(
        self, instance, moments, monkeypatch, meanwhile
    ):
        monkeypatch.setattr(run_git, "_LOCK_RETRIES", 1)
        before = content(instance)
        moments["as git starts"](f"printf Theirs > corpus/new.md; {meanwhile}")
        with pytest.raises(GitError):
            Git(instance).merge()
        assert content(instance) == before | {"corpus/new.md": b"Theirs"}

    @pytest.mark.parametrize("more", ["", "git add corpus/call.md"], ids=["", "one is staged"])
    def test_one_saved_since_a_merge_that_conflicts_was_worked_out_is_kept(
        self, instance, laptop, shim, more
    ):
        publish(laptop, "lens.md", "Theirs.\n")
        publish(laptop, "corpus/new.md", "Theirs, new.\n")
        (instance / "lens.md").write_text("Ours.\n")
        repo = Git(instance)
        repo.commit("ours", ["lens.md"])
        repo.fetch()
        before = content(instance)
        saves = "printf Theirs > corpus/new.md; echo Session. > corpus/call.md"
        shim("merge", f"{saves}; {more}")
        with pytest.raises(GitError):
            repo.merge()
        saved = {"corpus/new.md": b"Theirs", "corpus/call.md": b"Session.\n"}
        assert content(instance) == before | saved
        assert not repo.merging()

    @pytest.mark.parametrize("path", ["corpus/call.md", "corpus/new.md"])
    def test_a_file_saved_while_it_waits_for_the_index_is_kept(self, instance, offline, path):
        offline.unlink()
        before = content(instance)
        lock = instance / ".git" / "index.lock"
        lock.touch()

        def session(_: float) -> None:
            (instance / path).write_text("Session.\n")
            lock.unlink()

        with pytest.raises(GitError):
            Git(instance, sleep=session).merge()
        assert content(instance) == before | {path: b"Session.\n"}

    @pytest.mark.parametrize("diverged", [False, True], ids=["fast-forward", "diverged"])
    def test_one_out_of_time_is_put_back_too(
        self, tmp_path, instance, offline, monkeypatch, diverged
    ):
        del offline
        repo = Git(instance)
        if diverged:
            (instance / "ours.md").write_text("x")
            repo.commit("ours", ["ours.md"])
        script = SMUDGE.replace("exit 1", "sleep 60")
        executable(tmp_path / "smudge", script)
        monkeypatch.setattr(run_git, "_LONG_LIMIT", 2)
        before = content(instance)
        with pytest.raises(GitError) as failed:
            repo.merge()
        assert failed.value.said == "stopped after 2 seconds"
        assert content(instance) == before
        assert repo.changes() == ()

    def test_one_the_process_is_stopped_in_is_put_back_too(self, tmp_path, instance, offline):
        del offline
        executable(
            tmp_path / "smudge", SMUDGE.replace("exit 1", f"kill -INT {os.getpid()}; sleep 60")
        )
        before = content(instance)
        with pytest.raises(KeyboardInterrupt):
            Git(instance).merge()
        assert content(instance) == before
        assert Git(instance).changes() == ()

    def test_what_a_diverged_merge_wrote_is_put_back_around_a_session(
        self, tmp_path, instance, laptop, offline
    ):
        offline.unlink()
        (laptop / ".gitattributes").write_text("media/** filter=media\n*.jsonl merge=union\n")
        (laptop / "log.jsonl").write_text("1\n")
        (laptop / "renamed.md").write_text("x")
        Git(laptop).commit("log")
        Git(laptop).push()
        repo = Git(instance)
        repo.fetch()
        repo.merge()
        (laptop / "log.jsonl").write_text("1\n2\n")
        (laptop / "renamed.md").unlink()
        (laptop / "edited.md").write_text("x")
        (laptop / "media" / "item" / "c.mp4").write_text("a third not here\n")
        Git(laptop).commit("theirs")
        Git(laptop).push()
        (instance / "log.jsonl").write_text("1\n3\n")
        (instance / "ours.md").write_text("x")
        repo.commit("ours")
        repo.fetch()
        before = content(instance)
        saves = (
            "cat log.jsonl > .git/merged; for f in ours.md edited.md; do echo Session. > $f; done"
        )
        executable(tmp_path / "smudge", SMUDGE.replace("exit 1", f"{saves}; exit 1"))
        offline.touch()
        with pytest.raises(GitError) as failed:
            repo.merge()
        assert failed.value.said.endswith("left as they are: edited.md")
        assert (instance / ".git" / "merged").read_text() == "1\n3\n2\n"
        assert content(instance) == before | dict.fromkeys(("ours.md", "edited.md"), b"Session.\n")
        assert states(repo) == {"ours.md": PathState.MODIFIED, "edited.md": PathState.UNTRACKED}

    @pytest.mark.usefixtures("offline")
    @pytest.mark.parametrize("ends", ["true", STOPS], ids=["git refuses it", "is stopped"])
    def test_a_file_someone_staged_meanwhile_stays_staged(self, instance, moments, ends):
        repo = Git(instance)
        # The start of what the merge has there, which does not make it the merge's.
        moments["as git starts"](f"printf Theirs > corpus/new.md; git add corpus/new.md; {ends}")
        with pytest.raises((GitError, KeyboardInterrupt)):
            repo.merge()
        assert states(repo) == {"corpus/new.md": PathState.ADDED}
        assert (instance / "corpus" / "new.md").read_text() == "Theirs"

    @pytest.mark.usefixtures("offline")
    def test_a_file_that_may_be_the_merges_is_named_when_that_cannot_be_read(
        self, tmp_path, instance
    ):
        executable(tmp_path / "smudge", "mkdir -p media/later; echo a > media/later/b.mp4; exit 1")
        with pytest.raises(GitError) as failed:
            Git(instance).merge()
        assert (
            "\nleft as they are, as what the merge writes there could not be read: "
            "media/later/b.mp4\nwhat it wrote could not all be put back: "
        ) in failed.value.said
        assert "left as they are: " not in failed.value.said
        assert (instance / "media" / "later" / "b.mp4").read_text() == "a\n"

    @pytest.mark.usefixtures("offline")
    def test_a_directory_made_where_a_file_was_to_come_stops_none_being_put_back(
        self, instance, moments
    ):
        before = content(instance)
        moments["among the files"](
            "mkdir -p media/later/b.mp4; echo Session. > media/later/b.mp4/notes.md; exit 1"
        )
        with pytest.raises(GitError) as failed:
            Git(instance).merge()
        assert "put back" not in failed.value.said
        assert content(instance) == before | {"media/later/b.mp4/notes.md": b"Session.\n"}

    @pytest.mark.usefixtures("offline")
    @pytest.mark.parametrize("read", ["exit 1", "sleep 60"], ids=["fails", "never ends"])
    def test_one_file_that_cannot_be_read_stops_no_other_being_put_back(
        self, instance, shim, moments, monkeypatch, read
    ):
        monkeypatch.setattr(run_git, "_FETCH_LIMIT", 1)
        before = content(instance)
        moments["among the files"]("printf Thei > corpus/new.md; exit 1")
        shim("cat-file", read)
        with pytest.raises(GitError) as failed:
            Git(instance).merge()
        assert failed.value.said.endswith(" could not be read: corpus/new.md")
        assert content(instance) == before | {"corpus/new.md": b"Thei"}

    def test_what_cannot_be_put_back_is_named_and_the_rest_is(
        self, tmp_path, instance, offline, owner_ignores
    ):
        del offline
        owner_ignores("*.gz")
        (instance / "aside").mkdir()
        (instance / "aside" / "export.gz").write_text("Ours, ignored.\n")
        executable(tmp_path / "smudge", "exit 1")
        before = content(instance)
        with pytest.raises(GitError) as failed:
            Git(instance).merge()
        assert "could not all be put back" in failed.value.said
        assert failed.value.said.endswith("still missing: media/item/a.mp4")
        del before["media/item/a.mp4"]
        assert content(instance) == before

    def test_with_a_git_too_old_to_work_it_out_a_fast_forward_is_the_same(
        self, instance, offline, shim
    ):
        shim("merge-tree", "exit 129")
        before = content(instance)
        repo = Git(instance)
        with pytest.raises(GitError):
            repo.merge()
        assert content(instance) == before
        offline.unlink()
        assert repo.merge().outcome is MergeOutcome.MERGED

    def test_with_a_git_too_old_to_work_it_out_what_diverged_merges_in_the_tree(
        self, instance, laptop, shim, signer
    ):
        publish(laptop, "from-laptop.md", "x")
        (instance / "ours.md").write_text("x")
        repo = Git(instance)
        ours = repo.commit("ours", ["ours.md"])
        repo.fetch()
        signer(SIGNS)
        shim("merge-tree", "exit 129")
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert said(instance, "log", "-1", "--format=%P|%s") == (
            f"{ours} {said(laptop, 'rev-parse', 'HEAD').strip()}"
            "|Merge remote-tracking branch 'origin/main'\n"
        )
        assert signed(instance, "HEAD")
        assert repo.changes() == ()

    def test_with_a_git_too_old_to_work_it_out_a_conflict_is_still_one(
        self, instance, laptop, shim
    ):
        shim("merge-tree", "exit 129")
        conflicted(instance, laptop)

    def test_with_a_git_too_old_to_work_it_out_nothing_is_put_back_and_it_says_so(
        self, instance, offline, shim
    ):
        del offline
        (instance / "ours.md").write_text("x")
        repo = Git(instance)
        repo.commit("ours", ["ours.md"])
        shim("merge-tree", "exit 129")
        with pytest.raises(GitError) as failed:
            repo.merge()
        assert "smudge filter media failed" in failed.value.said
        assert failed.value.said.endswith("so nothing was put back")
        assert (instance / "corpus" / "call.md").read_text() == "Theirs.\n"

    def test_what_git_cannot_merge_at_all_is_an_error(self, instance, own_git):
        own_git(instance, "checkout", "-q", "--orphan", "fresh")
        own_git(instance, "commit", "-q", "-m", "a history of its own")
        own_git(instance, "branch", "-M", "main")
        before = content(instance)
        with pytest.raises(GitError) as failed:
            Git(instance).merge()
        assert "unrelated histories" in failed.value.said
        assert content(instance) == before

    def test_lfs_media_that_cannot_be_downloaded_comes_in_as_its_pointer(
        self, tmp_path, instance, laptop, own_git
    ):
        if shutil.which("git-lfs") is None:
            pytest.skip("git-lfs is not installed")
        own_git(tmp_path, "lfs", "install", "--skip-repo")
        origin = tmp_path / "origin.git"
        own_git(laptop, "remote", "set-url", "origin", origin.as_uri())
        own_git(instance, "remote", "set-url", "origin", origin.as_uri())
        own_git(laptop, "lfs", "install", "--local")
        shutil.copy(GITATTRIBUTES, laptop / ".gitattributes")
        (laptop / "media").mkdir()
        (laptop / "media" / "clip.mp4").write_bytes(b"\x00\xff video")
        theirs = Git(laptop)
        theirs.commit("clip")
        assert theirs.push().outcome is PushOutcome.PUSHED
        shutil.rmtree(origin / "lfs")
        repo = Git(instance)
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert (instance / "media" / "clip.mp4").read_bytes().startswith(b"version https://git-lfs")
        assert repo.changes() == ()
        os.utime(instance / "media" / "clip.mp4", (0, 0))
        assert repo.changes() == ()
        assert repo.commit("nothing of it", ["media"]) is None


def merged_alone(root: Path) -> int:
    """Merge in a process that leads a group of its own, and say how it exited."""
    merge = (
        "import os, sys; from pathlib import Path; from dex_engine.run.git import Git; "
        "os.environ['TESTS'] = str(os.getpid()); Git(Path(sys.argv[1])).merge()"
    )
    return subprocess.run(  # noqa: S603 — test-built args, no shell
        [sys.executable, "-c", merge, str(root)], check=False, start_new_session=True
    ).returncode


def stopped_again(smudge: Path, kill: str) -> None:
    """Have the first file a stopped merge reads as it is put right send another stop."""
    again = f"[ ! -e .git/once ] || [ -e .git/twice ] || {{ touch .git/twice; {kill}; sleep 1; }}"
    executable(smudge, f"{again}\n{smudge.read_text()}")


class TestAMergeStoppedOrOvertaken:
    @pytest.mark.usefixtures("offline")
    @pytest.mark.parametrize(
        ("moment", "diverged"),
        [
            pytest.param("while it is worked out", True, id="while it is worked out"),
            pytest.param("while it is signed", True, id="while it is signed"),
            pytest.param("as git starts", False, id="as git starts, fast-forward"),
            pytest.param("as git starts", True, id="as git starts, diverged"),
            pytest.param("among the files", False, id="among the files, fast-forward"),
            pytest.param("among the files", True, id="among the files, diverged"),
        ],
    )
    def test_a_stop_before_head_moves_leaves_the_tree_as_it_was(
        self, instance, moments, moment, diverged
    ):
        repo = Git(instance)
        if diverged:
            (instance / "ours.md").write_text("x")
            repo.commit("ours", ["ours.md"])
        before, head = content(instance), said(instance, "rev-parse", "HEAD")
        moments[moment](STOPS)
        with pytest.raises(KeyboardInterrupt):
            repo.merge()
        assert content(instance) == before
        assert said(instance, "rev-parse", "HEAD") == head
        assert said(instance, "status", "--porcelain") == ""
        assert not repo.merging()

    @pytest.mark.usefixtures("offline")
    @pytest.mark.parametrize("diverged", [False, True], ids=["fast-forward", "diverged"])
    def test_a_second_stop_before_git_is_stopped_leaves_it_no_time(
        self, instance, moments, diverged
    ):
        repo = Git(instance)
        if diverged:
            (instance / "ours.md").write_text("x")
            repo.commit("ours", ["ours.md"])
        before = content(instance)
        moments["among the files"](STOPS)
        with pytest.raises(KeyboardInterrupt), stops_at(("call", "_stop")):
            repo.merge()
        assert_no_git_left()
        assert content(instance) == before
        assert said(instance, "status", "--porcelain") == ""

    @pytest.mark.usefixtures("offline")
    @pytest.mark.parametrize("where", ["_move", "_ended", "_put_right", "_undo", "_restore"])
    def test_a_stop_at_any_step_leaves_the_tree_as_it_was(
        self, instance, owner_ignores, moments, where
    ):
        owner_ignores("*.gz")
        (instance / "aside").mkdir()
        (instance / "aside" / "export.gz").write_text("Ours, ignored.\n")
        before = content(instance)
        moments["among the files"]("exit 1")
        with pytest.raises(KeyboardInterrupt), stops_at(("call", where)):
            Git(instance).merge()
        assert content(instance) == before
        assert said(instance, "status", "--porcelain") == ""

    def test_a_handler_that_goes_on_is_told_the_merge_was_stopped(
        self, instance, laptop, moments, stop_handler
    ):
        asked = stop_handler(signal.SIGTERM)
        publish(laptop, "from-laptop.md", "x")
        repo = Git(instance)
        repo.fetch()
        before = content(instance)
        moments["as git starts"]("kill -TERM $TESTS; kill -TERM $TESTS; sleep 60")
        with pytest.raises(GitError) as stopped:
            repo.merge()
        assert stopped.value.said == "stopped by a signal"
        assert asked == [signal.SIGTERM]
        assert content(instance) == before
        assert repo.merge().outcome is MergeOutcome.MERGED

    @pytest.mark.usefixtures("offline")
    def test_a_signal_nobody_handles_ends_the_process_once_the_tree_is_right(
        self, instance, moments
    ):
        before = content(instance)
        moments["among the files"]("kill -TERM $TESTS; kill -TERM $TESTS; sleep 60")
        assert merged_alone(instance) == -signal.SIGTERM
        assert content(instance) == before
        assert said(instance, "status", "--porcelain") == ""

    @pytest.mark.usefixtures("offline")
    def test_a_second_stop_to_the_whole_group_stops_no_git_that_puts_it_right(
        self, tmp_path, instance, moments
    ):
        before = content(instance)
        moments["among the files"]("printf 'a vid' > media/item/a.mp4; kill -TERM $TESTS; sleep 60")
        stopped_again(tmp_path / "smudge", "kill -s TERM -- -$TESTS")
        merged_alone(instance)
        assert (instance / ".git" / "twice").exists()
        assert content(instance) == before
        assert said(instance, "status", "--porcelain") == ""

    def test_no_git_of_a_merge_is_in_this_processs_group(
        self, tmp_path, instance, laptop, offline, moments
    ):
        offline.unlink()
        ours = tmp_path / "in our group"
        found = f'[ "$(ps -o pgid= -p $$ | tr -d " ")" != {os.getpgrp()} ]'
        repo = Git(instance)
        (instance / "ours.md").write_text("x")
        repo.commit("ours", ["ours.md"])
        moments["among the files"]("printf Thei > corpus/new.md; exit 1")
        moments["as git starts"]("true")
        git = tmp_path / "bin" / "git"
        git.write_text(f'#!/bin/sh\n{found} || echo "$@" >> "{ours}"\nexec "$REAL_GIT" "$@"\n')
        with pytest.raises(GitError):
            repo.merge()
        assert repo.merge().outcome is MergeOutcome.MERGED
        repo.push()
        Git(laptop).fetch()
        Git(laptop).merge()
        conflicted(instance, laptop)
        assert not ours.exists(), ours.read_text()

    @pytest.mark.usefixtures("offline")
    def test_a_second_stop_waits_until_the_first_has_been_put_right(
        self, tmp_path, instance, moments
    ):
        before = content(instance)
        moments["among the files"](STOPS)
        stopped_again(tmp_path / "smudge", "kill -INT $TESTS")
        with pytest.raises(KeyboardInterrupt):
            Git(instance).merge()
        assert (instance / ".git" / "twice").exists()
        assert content(instance) == before
        assert said(instance, "status", "--porcelain") == ""

    @pytest.mark.usefixtures("offline")
    @pytest.mark.parametrize("diverged", [False, True], ids=["fast-forward", "diverged"])
    @pytest.mark.parametrize("moment", ["as HEAD moves", "once it has"])
    def test_a_stop_from_then_on_leaves_all_of_the_merge(
        self, instance, laptop, moments, moment, diverged
    ):
        repo = Git(instance)
        ours = {}
        if diverged:
            ours = {"ours.md": b"x"}
            (instance / "ours.md").write_text("x")
            repo.commit("ours", ["ours.md"])
        (instance.parent / "offline").unlink()
        moments[moment](STOPS)
        with pytest.raises(KeyboardInterrupt):
            repo.merge()
        assert content(instance) == content(laptop) | ours
        assert said(instance, "status", "--porcelain") == ""
        assert repo.merge().outcome is MergeOutcome.CURRENT

    @pytest.mark.parametrize("diverged", [False, True], ids=["fast-forward", "diverged"])
    def test_one_out_of_time_once_it_was_in_has_merged(
        self, instance, laptop, monkeypatch, moments, diverged
    ):
        publish(laptop, "from-laptop.md", "x")
        (instance / "ours.md").write_text("x")
        repo = Git(instance)
        if diverged:
            repo.commit("ours", ["ours.md"])
        repo.fetch()
        moments["once it has"]("sleep 60")
        monkeypatch.setattr(run_git, "_LONG_LIMIT", 2)
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert (instance / "from-laptop.md").exists()

    def test_nothing_is_put_back_when_where_head_is_cannot_be_read(self, instance, laptop, shim):
        publish(laptop, "lens.md", "Theirs.\n")
        repo = Git(instance)
        repo.fetch()
        executable(instance / ".git" / "hooks" / "post-merge", "touch .git/merged")
        shim("merge-base", "[ ! -e .git/merged ] || exit 128")
        with pytest.raises(GitError) as failed:
            repo.merge()
        assert "git merge-base" in str(failed.value)
        assert (instance / "lens.md").read_text() == "Theirs.\n"
        assert said(instance, "status", "--porcelain") == ""

    @pytest.mark.parametrize("diverged", [False, True], ids=["fast-forward", "diverged"])
    @pytest.mark.parametrize("name", ["capture.md", "from-laptop.md"], ids=["its own", "the same"])
    def test_a_commit_that_lands_first_is_merged_with(
        self, instance, laptop, moments, diverged, name
    ):
        publish(laptop, "from-laptop.md", "x\n")
        (instance / "ours.md").write_text("x")
        repo = Git(instance)
        if diverged:
            repo.commit("ours", ["ours.md"])
        repo.fetch()
        moments["as git starts"](f"echo x > {name}; git add {name}; git commit -q -m capture")
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert said(instance, "log", "-1", "--format=%s", "HEAD^1") == "capture\n"
        assert said(instance, "rev-parse", "HEAD^2") == said(laptop, "rev-parse", "HEAD")
        assert {name, "from-laptop.md"} <= content(instance).keys()
        assert states(repo) == ({} if diverged else {"ours.md": PathState.UNTRACKED})

    def test_a_merge_somebody_else_makes_first_is_current(
        self, instance, laptop, owner_ignores, moments
    ):
        owner_ignores("*.gz")
        publish(laptop, "export.gz", "Theirs.\n")
        (instance / "export.gz").write_text("Ours, ignored.\n")
        (instance / "ours.md").write_text("x")
        repo = Git(instance, now=lambda: NOW)
        repo.commit("ours", ["ours.md"])
        repo.fetch()
        moments["as git starts"]('"$REAL_GIT" merge -q --no-edit origin/main')
        merge = repo.merge()
        assert merge.outcome is MergeOutcome.CURRENT
        assert merge.set_aside == (f"{TestSettingAside.ASIDE}/export.gz",)
        assert (instance / merge.set_aside[0]).read_text() == "Ours, ignored.\n"

    def test_one_overtaken_every_time_gives_up_and_leaves_nothing(self, instance, laptop, shim):
        publish(laptop, "from-laptop.md", "x")
        repo = Git(instance)
        repo.fetch()
        shim("merge", "git commit -q --allow-empty -m capture")
        with pytest.raises(GitError) as failed:
            repo.merge()
        assert "another commit landed" in failed.value.said
        assert said(instance, "log", "--format=%s") == "capture\ncapture\ncapture\nfirst\n"
        assert said(instance, "status", "--porcelain") == ""
        assert not (instance / "from-laptop.md").exists()

    @pytest.mark.parametrize("diverged", [False, True], ids=["fast-forward", "diverged"])
    def test_one_that_could_not_move_head_is_finished_by_the_next(
        self, instance, laptop, monkeypatch, diverged
    ):
        monkeypatch.setattr(run_git, "_LOCK_RETRIES", 2)
        publish(laptop, "lens.md", "Theirs.\n")
        publish(laptop, "from-laptop.md", "x")
        ours = {}
        repo = Git(instance, sleep=lambda _: None)
        if diverged:
            ours = {"ours.md": b"x"}
            (instance / "ours.md").write_text("x")
            repo.commit("ours", ["ours.md"])
        repo.fetch()
        # What a git killed as it moved a branch leaves behind.
        lock = instance / ".git" / "refs" / "heads" / "main.lock"
        lock.touch()
        with pytest.raises(GitError) as failed:
            repo.merge()
        assert "main.lock" in failed.value.said
        assert failed.value.said.endswith("so the next merge has only HEAD to move")
        assert content(instance) == content(laptop) | ours
        lock.unlink()
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert content(instance) == content(laptop) | ours
        assert repo.changes() == ()


class TestPush:
    def test_a_push_the_remote_moved_past_lands_after_a_merge(self, instance, laptop):
        publish(laptop, "from-laptop.md", "x")
        (instance / "ours.md").write_text("x")
        repo = Git(instance)
        repo.commit("ours", ["ours.md"])
        refused = repo.push()
        assert refused.outcome is PushOutcome.MOVED
        assert "rejected" in refused.said
        repo.fetch()
        assert repo.push().outcome is PushOutcome.MOVED
        repo.merge()
        assert repo.push().outcome is PushOutcome.PUSHED

    def test_a_remote_that_moves_during_the_push_has_moved(self, instance, own_git):
        own_git(instance, "commit", "-q", "--allow-empty", "-m", "theirs")
        own_git(instance, "push", "-q", "origin", "HEAD:refs/heads/other")
        executable(
            instance.parent / "origin.git" / "hooks" / "pre-receive",
            "unset GIT_QUARANTINE_PATH; git update-ref refs/heads/main refs/heads/other",
        )
        own_git(instance, "commit", "-q", "--allow-empty", "-m", "ours")
        assert Git(instance).push().outcome is PushOutcome.MOVED

    def test_a_remote_that_is_not_there_is_unreachable_in_gits_words(self, instance):
        shutil.rmtree(instance.parent / "origin.git")
        (instance / "ours.md").write_text("x")
        repo = Git(instance)
        repo.commit("ours", ["ours.md"])
        push = repo.push()
        assert push.outcome is PushOutcome.UNREACHABLE
        assert "Could not read from remote repository" in push.said
        assert repo.unpushed()
        with pytest.raises(GitError) as refused:
            repo.fetch()
        assert "Could not read from remote repository" in refused.value.said

    def test_a_push_a_rule_refuses_is_an_error_with_its_words(self, instance):
        executable(
            instance.parent / "origin.git" / "hooks" / "pre-receive",
            "echo 'main is protected' >&2; exit 1",
        )
        (instance / "ours.md").write_text("x")
        repo = Git(instance)
        repo.commit("ours", ["ours.md"])
        with pytest.raises(GitError) as refused:
            repo.push()
        assert "main is protected" in refused.value.said

    @pytest.mark.parametrize("answer", [401, 403, 413, 500, None], ids=str)
    def test_a_push_that_fails_part_way_over_http_is_unreachable(
        self, instance, own_git, monkeypatch, answer
    ):
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        own_git(instance, "commit", "-q", "--allow-empty", "-m", "ours")
        with served(instance.parent / "origin.git", answer) as url:
            own_git(instance, "remote", "set-url", "origin", url)
            push = Git(instance).push()
        assert push.outcome is PushOutcome.UNREACHABLE
        assert push.said

    def test_an_upload_that_fails_before_the_push_is_unreachable_in_its_words(
        self, instance, own_git
    ):
        # Where LFS uploads.
        executable(
            instance / ".git" / "hooks" / "pre-push", "echo 'LFS: storage quota' >&2; exit 1"
        )
        own_git(instance, "commit", "-q", "--allow-empty", "-m", "ours")
        push = Git(instance).push()
        assert push.outcome is PushOutcome.UNREACHABLE
        assert "LFS: storage quota" in push.said

    def test_a_push_out_of_time_is_unreachable(self, instance, own_git, monkeypatch):
        monkeypatch.setattr(run_git, "_LONG_LIMIT", 1)
        executable(instance / ".git" / "hooks" / "pre-push", "sleep 60")
        own_git(instance, "commit", "-q", "--allow-empty", "-m", "ours")
        assert Git(instance).push().outcome is PushOutcome.UNREACHABLE

    def test_the_owners_tags_stay_here(self, instance, own_git):
        own_git(instance, "config", "push.followTags", "true")
        own_git(instance, "commit", "-q", "--allow-empty", "-m", "ours")
        own_git(instance, "tag", "-a", "-m", "mine", "private")
        assert Git(instance).push().outcome is PushOutcome.PUSHED
        assert said(instance.parent / "origin.git", "tag") == ""

    def test_commits_wait_until_they_are_pushed(self, instance):
        repo = Git(instance)
        assert not repo.unpushed()
        (instance / "ours.md").write_text("x")
        repo.commit("ours", ["ours.md"])
        assert repo.unpushed()
        repo.push()
        assert not repo.unpushed()

    def test_an_instance_with_no_origin_has_nowhere_to_push(self, alone):
        assert not Git(alone).has_origin()
        assert not Git(alone).unpushed()

    def test_an_instance_with_an_origin_has(self, instance):
        assert Git(instance).has_origin()


@contextmanager
def served(origin: Path, answer: int | None) -> Iterator[str]:
    """``origin`` over HTTP on loopback, whose pushes are answered ``answer``, or dropped."""
    refs = subprocess.run(  # noqa: S603 — test-built args, no shell
        ["git", "receive-pack", "--stateless-rpc", "--advertise-refs", str(origin)],  # noqa: S607 — PATH resolution is the dependency contract
        check=True,
        capture_output=True,
    ).stdout

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/x-git-receive-pack-advertisement")
            self.end_headers()
            self.wfile.write(b"001f# service=git-receive-pack\n0000" + refs)

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if answer is not None:
                self.send_error(answer)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — the base's name
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}/origin.git"
        server.shutdown()


class TestCommittedInConflict:
    @staticmethod
    def committed(instance, laptop, own_git, text: str | None = None) -> Git:
        """The instance, with its conflicted merge committed by hand."""
        repo = conflicted(instance, laptop)
        if text is not None:
            (instance / "lens.md").write_text(text)
        own_git(instance, "commit", "-q", "-a", "--no-edit")
        return repo

    def test_one_the_merge_was_committed_with_is_found_until_it_is_settled(
        self, instance, laptop, own_git
    ):
        repo = self.committed(instance, laptop, own_git)
        assert repo.committed_in_conflict(["lens.md", "corpus/call.md"]) == ("lens.md",)
        (instance / "corpus/call.md").write_text("Since.\n")
        repo.commit("since", ["corpus/call.md"])
        assert repo.committed_in_conflict(["lens.md"]) == ("lens.md",)
        (instance / "lens.md").write_text("Both.\n")
        assert repo.committed_in_conflict(["lens.md"]) == ()

    def test_a_merge_committed_whole_has_none(self, instance, laptop, own_git):
        repo = self.committed(instance, laptop, own_git, "Both.\n")
        # Written since, by someone who was writing about one.
        (instance / "lens.md").write_text(OPENED + CLOSED)
        assert repo.committed_in_conflict(["lens.md"]) == ()

    def test_one_quoted_in_either_sides_page_is_none(self, instance, laptop, own_git):
        publish(laptop, "how to.md", OPENED + CLOSED)
        repo = self.committed(instance, laptop, own_git, "Both.\n")
        assert repo.committed_in_conflict(["how to.md", "gone.md"]) == ()

    def test_with_no_merge_there_is_none(self, alone):
        assert Git(alone).committed_in_conflict(["lens.md"]) == ()


OPENED = "<<<<<<< HEAD\nOurs.\n"
CLOSED = "=======\nTheirs.\n>>>>>>> origin/main\n"


class TestStillMarked:
    def test_what_git_left_in_a_conflict_is_marked(self, instance, laptop):
        repo = conflicted(instance, laptop)
        assert repo.still_marked({"corpus/call.md": (), "lens.md": ()}) == ("lens.md",)

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param(OPENED + CLOSED, id="whole"),
            pytest.param("Before.\n" + OPENED + CLOSED + "After.\n", id="amid text"),
            pytest.param((OPENED + CLOSED).replace("\n", "\r\n"), id="Windows line ends"),
            pytest.param("<<<<<<<\nOurs.\n=======\n>>>>>>>", id="no labels, no last newline"),
            pytest.param("x\n" * 8000 + OPENED + CLOSED, id="far down a long file"),
        ],
    )
    def test_the_opening_and_closing_pair_is_a_marker(self, alone, text):
        (alone / "page.md").write_bytes(text.encode())
        assert Git(alone).still_marked({"page.md": ()}) == ("page.md",)

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("A heading\n=======\n\nText.\n", id="a heading's underline"),
            pytest.param(OPENED, id="opening alone"),
            pytest.param(CLOSED, id="closing alone"),
            pytest.param(CLOSED + OPENED, id="closing before opening"),
            pytest.param(
                "".join(f"    {line}\n" for line in (OPENED + CLOSED).splitlines()), id="indented"
            ),
            pytest.param("<<<<<<<< a\n>>>>>>>> b\n", id="eight of each"),
        ],
    )
    def test_anything_less_is_text(self, alone, text):
        (alone / "page.md").write_text(text)
        assert Git(alone).still_marked({"page.md": ()}) == ()

    def test_a_binary_a_directory_and_a_missing_file_hold_none(self, alone):
        (alone / "clip.mp4").write_bytes(b"\x00\n" + (OPENED + CLOSED).encode())
        named = dict.fromkeys(["clip.mp4", "corpus", "gone.md", "lens.md/x"], ())
        assert Git(alone).still_marked(named) == ()

    def test_a_conflict_either_side_quoted_is_not_the_one_git_left(self, instance, laptop):
        """Known by a mark of each, taken while git still has both sides."""
        quote = "<<<<<<< HEAD\nleft\n=======\nright\n>>>>>>> main\n"
        publish(laptop, "lens.md", f"Theirs.\n\n{quote}")
        (instance / "lens.md").write_text("Ours.\n")
        repo = Git(instance)
        repo.commit("ours", ["lens.md"])
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.CONFLICTED
        in_conflict = repo.in_conflict()
        [(path, [_])] = in_conflict.items()
        assert path == "lens.md"
        assert repo.still_marked(in_conflict) == ("lens.md",)
        (instance / "lens.md").write_text(f"Both.\n\n{quote}")
        repo.finish_merge("settled", ["lens.md"])
        assert repo.still_marked(in_conflict) == ()

    def test_with_nothing_in_conflict_there_is_none(self, alone):
        assert Git(alone).in_conflict() == {}


POINTER = "version https://git-lfs.github.com/spec/v1\n"


class TestGitLfs:
    """A clone holding a clip git-lfs is to hold, on a machine that has it or not."""

    @pytest.fixture(autouse=True)
    def clip(self, instance: Path) -> None:
        shutil.copy(GITATTRIBUTES, instance / ".gitattributes")
        Git(instance).commit("attributes", [".gitattributes"])
        (instance / "media").mkdir()
        (instance / "media/clip.mp4").write_bytes(b"\x00\xff video")

    @pytest.fixture
    def on_the_machine(self) -> None:
        if shutil.which("git-lfs") is None:
            pytest.skip("git-lfs is not installed")

    @pytest.fixture
    def set_up(self, on_the_machine: None, instance: Path, own_git) -> None:  # noqa: ARG002 — ordered after it
        own_git(instance, "lfs", "install", "--local")
        # git-lfs copies its files straight to an origin on disk, where it is one by its URL.
        origin = (instance.parent / "origin.git").as_uri()
        own_git(instance, "remote", "set-url", "origin", origin)

    @pytest.fixture
    def taken_away(self, set_up: None, no_git_lfs: None) -> None:
        """Set up in the clone, and since gone from the PATH, as a scheduled run's may be."""

    @pytest.fixture
    def no_git_lfs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        git = shutil.which("git")
        assert git is not None
        (tmp_path / "bin").mkdir()
        (tmp_path / "bin/git").symlink_to(git)
        monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")

    @pytest.mark.usefixtures("on_the_machine")
    def test_it_is_set_up_once_the_clone_has_its_filter_and_requires_it(self, instance, own_git):
        repo = Git(instance)
        assert repo.lfs() is Lfs.UNSET
        repo.set_up_lfs()
        assert repo.lfs() is Lfs.SET_UP
        own_git(instance, "config", "--local", "filter.lfs.required", "false")
        assert repo.lfs() is Lfs.UNSET

    @pytest.mark.usefixtures("taken_away")
    def test_a_filter_with_no_program_is_no_git_lfs(self, instance):
        assert Git(instance).lfs() is Lfs.ABSENT

    @pytest.mark.usefixtures("on_the_machine")
    def test_only_a_file_with_content_of_its_own_would_go_in_whole(self, instance):
        (instance / "media/shot.jpg").write_text(f"{POINTER}oid sha256:0\nsize 1\n")
        (instance / "media/empty").touch()
        (instance / "media/link").symlink_to("clip.mp4")
        repo = Git(instance)
        asked = ["media/clip.mp4", "media/shot.jpg", "media/empty", "media/link", "media/gone"]
        assert repo.stored_whole([*asked, "lens.md"]) == {"media/clip.mp4"}
        assert repo.stored_whole([]) == frozenset()
        repo.commit("the rest", asked[1:])
        repo.set_up_lfs()
        assert repo.stored_whole(asked) == frozenset()

    @pytest.mark.usefixtures("on_the_machine")
    def test_no_commit_takes_one_in_whole(self, instance):
        (instance / "lens.md").write_text("More.\n")
        repo = Git(instance)
        head = said(instance, "rev-parse", "HEAD")
        for paths in (None, ["media", "lens.md"]):
            with pytest.raises(GitError, match=r"for git-lfs, .*: media/clip\.mp4"):
                repo.commit("all of it", paths)
        assert said(instance, "rev-parse", "HEAD") == head
        assert said(instance, "diff", "--cached", "--name-only") == ""
        repo.set_up_lfs()
        repo.commit("all of it")
        assert said(instance, "cat-file", "blob", "HEAD:media/clip.mp4").startswith(POINTER)

    @pytest.mark.usefixtures("on_the_machine")
    @pytest.mark.parametrize("paths", [None, ["media"]])
    def test_nor_one_that_was_staged_whole_before_it_was_set_up(self, instance, own_git, paths):
        """Git keeps what it has staged of a file that has not changed on disk since."""
        os.utime(instance / "media/clip.mp4", (0, 0))
        own_git(instance, "add", "media/clip.mp4")
        repo = Git(instance)
        repo.set_up_lfs()
        repo.commit("a clip", paths)
        assert said(instance, "cat-file", "blob", "HEAD:media/clip.mp4").startswith(POINTER)
        assert repo.changes() == ()

    @pytest.mark.usefixtures("on_the_machine")
    def test_nor_does_a_merge_whose_conflict_was_settled_with_one(self, instance, laptop):
        (laptop / "media").mkdir()
        publish(laptop, "media/clip.mp4", f"{POINTER}oid sha256:1\nsize 1\n")
        (instance / "media/clip.mp4").write_text(f"{POINTER}oid sha256:2\nsize 2\n")
        repo = Git(instance)
        repo.commit("ours", ["media"])
        repo.fetch()
        assert repo.merge().conflicts == ("media/clip.mp4",)
        (instance / "media/clip.mp4").write_bytes(b"\x00\xff video")
        [why] = repo.unsettled(["media/clip.mp4"]).values()
        assert "for git-lfs" in why
        with pytest.raises(GitError, match="for git-lfs"):
            repo.finish_merge("settled", ["media/clip.mp4"])
        repo.set_up_lfs()
        repo.finish_merge("settled", ["media/clip.mp4"])
        assert repo.changes() == ()

    @pytest.mark.usefixtures("on_the_machine")
    @pytest.mark.parametrize("since", [True, False])
    def test_nor_one_staged_beside_the_conflict_while_it_was_settled(
        self, instance, laptop, own_git, since
    ):
        """Which `git add -A` does, and a merge is committed with all that is staged."""
        shutil.rmtree(instance / "media")
        repo = conflicted(instance, laptop)
        (instance / "lens.md").write_text("Both.\n")
        (instance / "media").mkdir()
        (instance / "media/clip.mp4").write_bytes(b"\x00\xff video")
        os.utime(instance / "media/clip.mp4", (0, 0))
        own_git(instance, "add", "-A")
        if since:
            repo.set_up_lfs()
        repo.finish_merge("settled", ["lens.md"])
        assert said(instance, "show", "HEAD:lens.md") == "Both.\n"
        if since:
            assert said(instance, "cat-file", "blob", "HEAD:media/clip.mp4").startswith(POINTER)
            assert repo.changes() == ()
        else:
            assert "media" not in said(instance, "ls-tree", "--name-only", "HEAD")
            assert states(repo) == {"media/clip.mp4": PathState.UNTRACKED}

    @pytest.mark.usefixtures("taken_away")
    def test_a_machine_without_it_commits_and_pushes_all_else(self, instance):
        """The clone's filter and its hooks each name a program that is not there."""
        (instance / "lens.md").write_text("More.\n")
        repo = Git(instance).without_lfs()
        assert repo.stored_whole(["media/clip.mp4"]) == {"media/clip.mp4"}
        repo.commit("more", ["lens.md"])
        assert repo.push().outcome is PushOutcome.PUSHED
        assert states(repo) == {"media/clip.mp4": PathState.UNTRACKED}

    @pytest.mark.usefixtures("set_up")
    def test_it_looks_at_and_leaves_one_that_changed_there(self, instance, request):
        Git(instance).commit("a clip")
        request.getfixturevalue("no_git_lfs")
        # Of the length it was, so git has to read it to tell that it changed.
        (instance / "media/clip.mp4").write_bytes(b"\x00\xff VIDEO")
        with pytest.raises(GitError):
            Git(instance).changes()
        repo = Git(instance).without_lfs()
        assert states(repo) == {"media/clip.mp4": PathState.MODIFIED}
        (instance / "lens.md").write_text("More.\n")
        repo.commit("more", ["lens.md"])
        assert states(repo) == {"media/clip.mp4": PathState.MODIFIED}

    @pytest.mark.usefixtures("set_up")
    def test_it_pushes_no_pointer_to_a_file_the_origin_was_never_sent(self, instance, request):
        Git(instance).commit("a clip")
        request.getfixturevalue("no_git_lfs")
        push = Git(instance).without_lfs().push()
        assert push.outcome is PushOutcome.UNREACHABLE
        assert "git-lfs" in push.said

    @pytest.mark.usefixtures("no_git_lfs")
    def test_a_hook_of_the_owners_own_still_has_its_say(self, instance):
        executable(instance / ".git/hooks/pre-push", "echo 'not today' >&2\nexit 1")
        (instance / "lens.md").write_text("More.\n")
        repo = Git(instance).without_lfs()
        repo.commit("more", ["lens.md"])
        assert "not today" in repo.push().said

    @pytest.mark.usefixtures("taken_away")
    def test_what_git_was_told_from_the_environment_stands(self, instance, monkeypatch):
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "Margaret Ellis")
        (instance / "lens.md").write_text("More.\n")
        Git(instance).without_lfs().commit("more", ["lens.md"])
        assert said(instance, "log", "-1", "--format=%an") == "Margaret Ellis\n"


class TestAddedBy:
    def test_it_is_the_author_of_the_commit_that_added_the_file(self, alone, own_git):
        (alone / "note [1].md").write_text("x")
        own_git(alone, "add", "-A")
        own_git(alone, "commit", "-q", "-m", "note", "--author=James Carter <james@example.com>")
        (alone / "note [1].md").write_text("y")
        repo = Git(alone)
        repo.commit("edited by Sarah", ["note [1].md"])
        assert repo.added_by("note [1].md") == "James Carter"

    def test_a_file_moved_here_was_added_by_whoever_moved_it(self, alone, own_git):
        own_git(alone, "config", "log.follow", "true")
        own_git(alone, "mv", "corpus/call.md", "corpus/sales.md")
        own_git(alone, "commit", "-q", "-m", "mv", "--author=James Carter <james@example.com>")
        assert Git(alone).added_by("corpus/sales.md") == "James Carter"

    def test_a_file_no_commit_added_is_the_configured_users(self, alone):
        (alone / "new.md").write_text("x")
        assert Git(alone).added_by("new.md") == "Sarah Collins"

    def test_with_nobody_configured_it_is_nobody(self, tmp_path, own_git):
        own_git(tmp_path, "init", "-q")
        assert Git(tmp_path).added_by("new.md") is None


@pytest.fixture
def stop_handler() -> Iterator[Callable[[signal.Signals], list[int]]]:
    """Handle a stop signal as a caller may: noting it, and going on. All are put back after."""
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, ())
    handlers = {}

    def note(sig: signal.Signals) -> list[int]:
        asked: list[int] = []
        handlers[sig] = lambda number, _: asked.append(number)
        signal.signal(sig, handlers[sig])
        return asked

    yield note
    after = {sig: signal.getsignal(sig) for sig in handlers}
    blocked = signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    for sig, handler in before.items():
        signal.signal(sig, handler)
    assert after == handlers
    assert blocked == mask


class TestUnattended:
    def test_a_write_waits_for_the_index_lock_and_goes_through(self, alone):
        lock = alone / ".git" / "index.lock"
        lock.touch()
        waits: list[float] = []

        def sleep(seconds: float) -> None:
            waits.append(seconds)
            if len(waits) == 3:
                lock.unlink()

        (alone / "lens.md").write_text("Changed.\n")
        assert Git(alone, sleep=sleep).commit("waited", ["lens.md"]) is not None
        assert len(waits) == 3

    def test_a_lock_never_released_fails_after_half_a_minute(self, alone):
        (alone / ".git" / "index.lock").touch()
        waits: list[float] = []
        (alone / "lens.md").write_text("Changed.\n")
        with pytest.raises(GitError) as refused:
            Git(alone, sleep=waits.append).commit("never", ["lens.md"])
        assert "index.lock" in refused.value.said
        assert sum(waits) == 30

    @pytest.mark.parametrize("diverged", [False, True], ids=["fast-forward", "diverged"])
    def test_a_merge_waits_for_the_index_lock_too(self, instance, laptop, diverged):
        publish(laptop, "from-laptop.md", "x")
        (instance / "ours.md").write_text("x")
        if diverged:
            Git(instance).commit("ours", ["ours.md"])
        lock = instance / ".git" / "index.lock"
        repo = Git(instance, sleep=lambda _: lock.unlink())
        repo.fetch()
        lock.touch()
        assert repo.merge().outcome is MergeOutcome.MERGED

    def test_any_other_failure_is_not_tried_again(self, alone):
        executable(alone / ".git" / "hooks" / "pre-commit", "exit 1")
        (alone / "lens.md").write_text("Changed.\n")
        with pytest.raises(GitError):
            Git(alone, sleep=never_waits).commit("refused", ["lens.md"])

    def test_git_answers_in_the_english_its_messages_are_read_in(self, alone, monkeypatch):
        monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
        executable(alone / ".git" / "hooks" / "pre-commit", 'echo "$LC_ALL"; exit 1')
        (alone / "lens.md").write_text("Changed.\n")
        with pytest.raises(GitError) as refused:
            Git(alone).commit("asks", ["lens.md"])
        assert refused.value.said == "C"

    def test_git_and_what_it_starts_can_ask_nobody(self, alone, monkeypatch):
        monkeypatch.setenv("GIT_ASKPASS", "/opt/askpass-window")
        monkeypatch.setenv("GIT_EDITOR", "vim")
        executable(
            alone / ".git" / "hooks" / "pre-commit",
            'echo "$GIT_TERMINAL_PROMPT|$GIT_ASKPASS|$SSH_ASKPASS_REQUIRE"\n'
            "if (: </dev/tty) 2>/dev/null; then echo a terminal; fi\n"
            "cat; exit 1",
        )
        (alone / "lens.md").write_text("Changed.\n")
        with pytest.raises(GitError) as refused:
            Git(alone).commit("asks", ["lens.md"])
        assert refused.value.said == "0||never"

    def test_a_call_out_of_time_is_stopped_whole_and_leaves_no_lock(self, alone, monkeypatch):
        monkeypatch.setattr(run_git, "_LONG_LIMIT", 3)
        hook = alone / ".git" / "hooks" / "pre-commit"
        executable(hook, "echo $$ > .git/hook-pid; exec sleep 60")
        (alone / "lens.md").write_text("Changed.\n")
        with pytest.raises(GitError) as stopped:
            Git(alone).commit("slow", ["lens.md"])
        assert "3 seconds" in stopped.value.said
        assert not list((alone / ".git").glob("*.lock"))
        assert ends(int((alone / ".git" / "hook-pid").read_text()))
        hook.unlink()
        assert Git(alone, sleep=never_waits).commit("now", ["lens.md"]) is not None

    def test_what_a_stopped_git_leaves_running_is_killed(self, alone, monkeypatch):
        monkeypatch.setattr(run_git, "_LONG_LIMIT", 3)
        monkeypatch.setattr(run_git, "_STOP_GRACE", 0.5)
        executable(
            alone / ".git" / "hooks" / "pre-commit",
            "trap '' TERM; echo $$ > .git/hook-pid; sleep 60",
        )
        (alone / "lens.md").write_text("Changed.\n")
        with pytest.raises(GitError):
            Git(alone).commit("slow", ["lens.md"])
        assert ends(int((alone / ".git" / "hook-pid").read_text()))

    @pytest.mark.parametrize(
        "moments",
        [
            pytest.param([("c_return", "fork_exec")], id="as it starts"),
            pytest.param([("c_return", "acquire")], id="as it is waited for"),
            pytest.param([("c_return", "fork_exec"), ("call", "_stop")], id="as it is stopped"),
        ],
    )
    def test_a_stop_at_any_moment_of_a_git_ends_it_first(self, alone, moments):
        with pytest.raises(KeyboardInterrupt), stops_at(*moments):
            Git(alone).changes()
        assert_no_git_left()

    def test_a_handler_is_asked_once_and_is_the_callers_again(self, alone, stop_handler):
        asked = stop_handler(signal.SIGTERM)
        twice = [("c_return", "fork_exec"), ("call", "_stop")]
        with pytest.raises(GitError) as stopped, stops_at(*twice, sig=signal.SIGTERM):
            Git(alone).changes()
        assert stopped.value.said == "stopped by a signal"
        assert asked == [signal.SIGTERM]
        assert_no_git_left()

    def test_a_signal_the_caller_ignores_stops_nothing(self, alone, monkeypatch, stop_handler):
        del stop_handler
        monkeypatch.setenv("TESTS", str(os.getpid()))
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        executable(alone / ".git" / "hooks" / "pre-commit", "kill -HUP $TESTS; sleep 0.2")
        (alone / "lens.md").write_text("Changed.\n")
        assert Git(alone).commit("kept", ["lens.md"]) is not None
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN

    def test_off_the_main_thread_a_stop_is_the_main_threads(self, alone, monkeypatch):
        monkeypatch.setenv("TESTS", str(os.getpid()))
        executable(alone / ".git" / "hooks" / "pre-commit", "kill -INT $TESTS; sleep 0.5")
        (alone / "lens.md").write_text("Changed.\n")
        made: list[str | None] = []
        working = threading.Thread(target=lambda: made.append(Git(alone).commit("on", ["lens.md"])))
        working.start()
        with pytest.raises(KeyboardInterrupt):
            working.join()
        working.join()
        assert made == [said(alone, "rev-parse", "HEAD").strip()]

    def test_what_a_hook_leaves_running_is_not_waited_for(self, alone, monkeypatch):
        monkeypatch.setattr(run_git, "_LONG_LIMIT", 10)
        executable(
            alone / ".git" / "hooks" / "post-commit", "sleep 60 & echo $! > .git/left-running"
        )
        (alone / "lens.md").write_text("Changed.\n")
        assert Git(alone).commit("quick", ["lens.md"]) is not None
        os.kill(int((alone / ".git" / "left-running").read_text()), signal.SIGKILL)

    def test_with_no_git_at_all_it_raises(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PATH", str(tmp_path))
        with pytest.raises(GitError):
            Git(tmp_path).changes()


# What gpg prints when it has signed.
SIGNS = (
    'cat >/dev/null; echo "[GNUPG:] SIG_CREATED " >&2\n'
    "printf -- '-----BEGIN PGP SIGNATURE-----\\n\\nx\\n-----END PGP SIGNATURE-----\\n'"
)


@pytest.fixture
def signer(tmp_path: Path, own_git: Callable[..., None]) -> Callable[[str], None]:
    """Have the owner sign every commit, with a script in gpg's place."""

    def signs_with(script: str) -> None:
        executable(tmp_path / "gpg", script)
        own_git(tmp_path, "config", "--global", "gpg.program", str(tmp_path / "gpg"))
        own_git(tmp_path, "config", "--global", "commit.gpgSign", "true")

    return signs_with


def signed(root: Path, commit: str | None) -> bool:
    return "\ngpgsig " in said(root, "cat-file", "commit", str(commit)).partition("\n\n")[0]


class TestSigning:
    def test_a_commit_is_signed_as_the_owner_asks_and_is_otherwise_the_same(self, alone, signer):
        signer(SIGNS)
        before = said(alone, "rev-parse", "HEAD").strip()
        (alone / "lens.md").write_text("Changed.\n")
        commit = Git(alone).commit("Take it\n\nWhole.", ["lens.md"])
        assert signed(alone, commit)
        assert said(alone, "rev-parse", "HEAD", "HEAD^").split() == [commit, before]
        assert said(alone, "log", "-1", "--format=%an|%B").strip() == (
            "Sarah Collins|Take it\n\nWhole."
        )
        assert files_in(alone, commit) == {"lens.md": "M"}
        assert Git(alone).changes() == ()

    def test_an_owner_who_does_not_sign_is_not_signed_for(self, alone, signer, own_git):
        signer(SIGNS)
        own_git(alone, "config", "commit.gpgSign", "false")
        (alone / "lens.md").write_text("Changed.\n")
        assert not signed(alone, Git(alone).commit("plain", ["lens.md"]))

    def test_a_merge_is_signed_and_keeps_both_sides(self, instance, laptop, signer):
        publish(laptop, "from-laptop.md", "x")
        (instance / "ours.md").write_text("x")
        repo = Git(instance)
        ours = repo.commit("ours", ["ours.md"])
        signer(SIGNS)
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert signed(instance, "HEAD")
        parents = said(instance, "log", "-1", "--format=%P").split()
        assert parents == [ours, said(laptop, "rev-parse", "HEAD").strip()]

    def test_a_merge_finished_by_hand_is_signed(self, instance, laptop, signer):
        repo = conflicted(instance, laptop)
        signer(SIGNS)
        (instance / "lens.md").write_text("Both.\n")
        assert signed(instance, repo.finish_merge("Merge the laptop", ["lens.md"]))

    def test_a_fast_forward_leaves_the_other_machines_commit_alone(self, instance, laptop, signer):
        publish(laptop, "from-laptop.md", "x")
        signer(SIGNS)
        repo = Git(instance)
        repo.fetch()
        repo.merge()
        assert said(instance, "rev-parse", "HEAD") == said(laptop, "rev-parse", "HEAD")

    @pytest.mark.parametrize(
        "script",
        [
            pytest.param("exit 1", id="fails"),
            pytest.param("sleep 60; touch .git/waited", id="waits for someone"),
        ],
    )
    def test_signing_that_does_not_work_leaves_commits_and_merges_whole(
        self, instance, laptop, signer, monkeypatch, script
    ):
        monkeypatch.setattr(run_git, "_SIGN_LIMIT", 1)
        publish(laptop, "from-laptop.md", "x")
        signer(script)
        (instance / "ours.md").write_text("x")
        repo = Git(instance, sleep=never_waits)
        commit = repo.commit("ours", ["ours.md"])
        assert commit == said(instance, "rev-parse", "HEAD").strip()
        assert not signed(instance, commit)
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert not signed(instance, "HEAD")
        assert not repo.merging()
        assert repo.changes() == ()
        assert not list((instance / ".git").rglob("*.lock"))
        assert not (instance / ".git" / "waited").exists()
        assert repo.push().outcome is PushOutcome.PUSHED

    def test_a_hook_that_refuses_is_not_taken_for_the_signing(self, alone, signer):
        signer(SIGNS)
        executable(alone / ".git" / "hooks" / "pre-commit", "echo x >> .git/runs; exit 1")
        (alone / "lens.md").write_text("Changed.\n")
        with pytest.raises(GitError):
            Git(alone).commit("refused", ["lens.md"])
        assert (alone / ".git" / "runs").read_text() == "x\n"

    def test_a_commit_made_on_top_while_signing_is_kept(self, alone, signer):
        signer(f"git commit -q --allow-empty --no-gpg-sign -m capture\n{SIGNS}")
        (alone / "lens.md").write_text("Changed.\n")
        commit = Git(alone).commit("ours", ["lens.md"])
        assert said(alone, "log", "-2", "--format=%s").split() == ["capture", "ours"]
        assert said(alone, "rev-parse", "HEAD^").strip() == commit

    def test_signing_changes_nothing_else_about_the_commit(self, alone, signer):
        signer(SIGNS)
        # So that the signing starts in a later second than the commit.
        executable(alone / ".git" / "hooks" / "post-commit", "sleep 1.1")
        (alone / "lens.md").write_text("Changed.\n")
        commit = Git(alone).commit("ours", ["lens.md"])
        assert signed(alone, commit)
        shown = ("log", "-1", "--date=raw", "--format=%an|%ae|%ad|%cn|%ce|%cd|%T|%P|%B")
        assert said(alone, *shown) == said(alone, *shown, "HEAD@{1}")

    def test_a_commit_that_lands_before_the_signing_is_left_alone(self, alone, signer):
        signer(SIGNS)
        executable(alone / ".git" / "hooks" / "post-commit", LANDS)
        (alone / "lens.md").write_text("Changed.\n")
        commit = Git(alone).commit("ours", ["lens.md"])
        assert said(alone, "log", "--format=%an|%s").split("\n")[:2] == [
            "James Carter|capture",
            "Sarah Collins|ours",
        ]
        assert said(alone, "rev-parse", "HEAD^").strip() == commit
        assert not signed(alone, "HEAD")

    def test_one_that_lands_on_a_merge_is_left_alone(self, instance, laptop, signer):
        publish(laptop, "from-laptop.md", "x")
        (instance / "ours.md").write_text("x")
        repo = Git(instance)
        repo.commit("ours", ["ours.md"])
        signer(SIGNS)
        repo.fetch()
        executable(instance / ".git" / "hooks" / "post-merge", LANDS)
        assert repo.merge().outcome is MergeOutcome.MERGED
        assert said(instance, "log", "-1", "--format=%an|%s") == "James Carter|capture\n"
        assert not signed(instance, "HEAD")
        assert signed(instance, "HEAD^")


# Another process's commit, made while the hook runs.
LANDS = """
[ -e .git/landed ] && exit 0
touch .git/landed
unset GIT_INDEX_FILE
git commit -q --allow-empty --no-gpg-sign --author 'James Carter <james@example.com>' -m capture
"""
