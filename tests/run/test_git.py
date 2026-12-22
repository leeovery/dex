"""Tests for run/git.py, over real git in temporary repositories.

``instance`` here is a clone with one commit, on ``main``, whose origin is a
bare repository beside it; ``laptop`` is a second clone of the same origin,
the other machine that moves it.
"""

import datetime
import os
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from dex_engine.gitread import git_output
from dex_engine.run import git as run_git
from dex_engine.run.git import Git, GitError, MergeOutcome, PathState, PushOutcome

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
        (alone / "corpus" / "nested").mkdir()
        own_git(alone / "corpus" / "nested", "init", "-q")
        (alone / "corpus" / "brief.md").write_text("x")
        commit = Git(alone).commit("items", ["corpus"])
        assert files_in(alone, commit) == {"corpus/brief.md": "A"}

    def test_media_the_attributes_give_to_lfs_commits_without_git_lfs(self, alone):
        shutil.copy(GITATTRIBUTES, alone / ".gitattributes")
        (alone / "media" / "item").mkdir(parents=True)
        (alone / "media" / "item" / "clip.mp4").write_bytes(b"\x00\xff video")
        commit = Git(alone).commit("media", ["media/item/clip.mp4"])
        assert files_in(alone, commit) == {"media/item/clip.mp4": "A"}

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

    def test_an_owner_who_signs_commits_is_never_asked_to(self, alone, own_git):
        own_git(alone, "config", "commit.gpgSign", "true")
        own_git(alone, "config", "gpg.program", "/usr/bin/false")
        (alone / "lens.md").write_text("Changed.\n")
        assert Git(alone).commit("unsigned", ["lens.md"]) is not None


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

    def test_a_clean_tree_is_no_commit(self, alone):
        assert Git(alone).commit("nothing") is None


class TestFinishingAMerge:
    def test_committing_the_resolved_paths_finishes_it(self, instance, laptop):
        repo = conflicted(instance, laptop)
        (instance / "lens.md").write_text("Both.\n")
        (instance / "corpus" / "call.md").write_text("Theirs, not staged.\n")
        repo.commit("Merge the laptop", ["lens.md"])
        assert len(said(instance, "log", "-1", "--format=%P").split()) == 2
        assert states(repo) == {"corpus/call.md": PathState.MODIFIED}
        assert said(instance, "show", "HEAD:lens.md") == "Both.\n"
        assert repo.push().outcome is PushOutcome.PUSHED

    def test_committing_everything_finishes_it(self, instance, laptop):
        repo = conflicted(instance, laptop)
        (instance / "lens.md").write_text("Both.\n")
        repo.commit("Merge the laptop")
        assert len(said(instance, "log", "-1", "--format=%P").split()) == 2
        assert repo.changes() == ()

    def test_one_resolved_to_what_we_had_is_still_finished(self, instance, laptop):
        repo = conflicted(instance, laptop)
        (instance / "lens.md").write_text("Ours.\n")
        assert repo.commit("Keep ours", ["lens.md"]) is not None
        assert repo.merge().outcome is MergeOutcome.CURRENT

    def test_a_path_still_in_conflict_refuses_the_commit(self, instance, laptop):
        repo = conflicted(instance, laptop)
        with pytest.raises(GitError) as refused:
            repo.commit("too soon", ["corpus/call.md"])
        assert "unmerged" in refused.value.said
        assert repo.unmerged() == ("lens.md",)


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

    def test_a_conflict_names_its_paths(self, instance, laptop):
        repo = conflicted(instance, laptop)
        assert repo.unmerged() == ("lens.md",)
        assert states(repo) == {"lens.md": PathState.UNMERGED}

    def test_a_conflict_git_remembers_resolving_is_still_a_conflict(
        self, instance, laptop, own_git
    ):
        own_git(instance, "config", "rerere.enabled", "true")
        own_git(instance, "config", "rerere.autoUpdate", "true")
        repo = conflicted(instance, laptop)
        (instance / "lens.md").write_text("Both.\n")
        repo.commit("resolve it", ["lens.md"])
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

    def test_a_branch_tracking_a_local_one_uses_the_origins(self, instance, laptop, own_git):
        own_git(instance, "branch", "side")
        own_git(instance, "branch", "--set-upstream-to=side")
        publish(laptop, "from-laptop.md", "x")
        repo = Git(instance)
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.MERGED

    def test_an_upstream_of_another_name_is_the_one_used(self, instance, own_git):
        own_git(instance, "push", "-q", "origin", "HEAD:refs/heads/trunk")
        own_git(instance, "fetch", "-q")
        own_git(instance, "branch", "--set-upstream-to=origin/trunk")
        (instance / "ours.md").write_text("x")
        repo = Git(instance)
        commit = repo.commit("ours", ["ours.md"])
        repo.push()
        assert said(instance.parent / "origin.git", "rev-parse", "trunk").strip() == commit
        assert not repo.unpushed()

    def test_an_origin_with_no_branch_yet_is_current(self, tmp_path, alone, own_git):
        own_git(tmp_path, "init", "-q", "--bare", "empty.git")
        own_git(alone, "remote", "add", "origin", str(tmp_path / "empty.git"))
        repo = Git(alone)
        repo.fetch()
        assert repo.merge().outcome is MergeOutcome.CURRENT
        assert repo.unpushed()
        assert repo.push().outcome is PushOutcome.PUSHED
        assert not repo.unpushed()

    def test_with_no_branch_checked_out_it_raises(self, instance, own_git):
        own_git(instance, "checkout", "-q", "--detach")
        with pytest.raises(GitError):
            Git(instance).merge()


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


OPENED = "<<<<<<< HEAD\nOurs.\n"
CLOSED = "=======\nTheirs.\n>>>>>>> origin/main\n"


class TestConflictMarked:
    def test_what_git_left_in_a_conflict_is_marked(self, instance, laptop):
        repo = conflicted(instance, laptop)
        assert repo.conflict_marked(["corpus/call.md", "lens.md"]) == ("lens.md",)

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
        assert Git(alone).conflict_marked(["page.md"]) == ("page.md",)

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
        assert Git(alone).conflict_marked(["page.md"]) == ()

    def test_a_binary_a_directory_and_a_missing_file_hold_none(self, alone):
        (alone / "clip.mp4").write_bytes(b"\x00\n" + (OPENED + CLOSED).encode())
        assert Git(alone).conflict_marked(["clip.mp4", "corpus", "gone.md", "lens.md/x"]) == ()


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
        monkeypatch.setattr(run_git, "_LONG_LIMIT", 1)
        hook = alone / ".git" / "hooks" / "pre-commit"
        executable(hook, "echo $$ > .git/hook-pid; exec sleep 60")
        (alone / "lens.md").write_text("Changed.\n")
        with pytest.raises(GitError) as stopped:
            Git(alone).commit("slow", ["lens.md"])
        assert "1 second" in stopped.value.said
        assert not list((alone / ".git").glob("*.lock"))
        with pytest.raises(ProcessLookupError):
            os.kill(int((alone / ".git" / "hook-pid").read_text()), 0)
        hook.unlink()
        assert Git(alone, sleep=never_waits).commit("now", ["lens.md"]) is not None

    def test_with_no_git_at_all_it_raises(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PATH", str(tmp_path))
        with pytest.raises(GitError):
            Git(tmp_path).changes()
