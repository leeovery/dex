"""Tests for run/tree.py: telling what changed between two looks at the same paths."""

import pytest

from dex_engine.run import tree
from dex_engine.run.git import Git


def test_a_path_is_changed_when_its_content_is(tmp_path):
    for name in ("same.md", "edited.md", "removed.md", "made-executable"):
        (tmp_path / name).write_text("as it was\n")
    (tmp_path / "relinked").symlink_to("same.md")
    names = ["same.md", "edited.md", "removed.md", "made-executable", "relinked", "never.md"]
    before = tree.marks(tmp_path, names)
    (tmp_path / "edited.md").write_text("as it is\n")
    (tmp_path / "removed.md").unlink()
    (tmp_path / "made-executable").chmod(0o755)
    (tmp_path / "relinked").unlink()
    (tmp_path / "relinked").symlink_to("edited.md")
    after = tree.marks(tmp_path, names)
    assert tree.changed(before, after) == {
        "edited.md",
        "removed.md",
        "made-executable",
        "relinked",
    }


def test_a_path_no_file_can_be_read_at_is_the_same_until_one_can(tmp_path):
    (tmp_path / "folder").mkdir()
    (tmp_path / "closed.md").write_text("closed\n")
    (tmp_path / "closed.md").chmod(0)
    names = ["folder", "closed.md"]
    before = tree.marks(tmp_path, names)
    assert tree.marks(tmp_path, names) == before
    (tmp_path / "folder").rmdir()
    (tmp_path / "closed.md").chmod(0o600)
    assert tree.changed(before, tree.marks(tmp_path, names)) == {*names}


def test_a_path_only_the_second_look_found_is_changed(tmp_path):
    (tmp_path / "new.md").write_text("new\n")
    assert tree.changed({}, tree.marks(tmp_path, ["new.md"])) == {"new.md"}


def test_a_path_that_left_the_second_look_has_nothing_to_commit():
    assert tree.changed({"settled.md": "abc"}, {}) == set()


HIDDEN = [
    "corpus/2026/2026-12-20-renewals-ab12cd.md",
    "inbox/20261222-050000.md",
    "media/ab12cd/Signed renewal (2).zip",
    "enrichment/2026-12-20-renewals-ab12cd/web-9f3c1a.md",
    "enrichment/2026-12-20-renewals-ab12cd/media-1.jpg",
    "enrichment/2026-12-20-renewals-ab12cd/media-1.md",
    "enrichment/2026-12-20-renewals-ab12cd/9f3c1a-asset-2.png",
    "state/enrichment-ledger.jsonl",
    "state/issue-reports.jsonl",
    "state/taxonomy.json",
    "state/exclusions.tsv",
    "state/digests/2026-12-20-renewals-ab12cd.md",
    "wiki/index.md",
    "wiki/topics/renewals.md",
]
LITTER = [
    "corpus/2026/2026-12-20-renewals-ab12cd.md~",
    "corpus/Thumbs.db",
    "inbox/20261222-050000.md.orig",
    "inbox/.20261222-050000.md.swp",
    "media/ab12cd/Thumbs.db",
    "media/ab12cd/renewal.pdf~",
    "media/ab12cd/renewal.pdf.orig",
    "media/ab12cd/renewal.pdf.x1y2z3.tmp",
    "media/ab12cd/.DS_Store",
    "enrichment/2026-12-20-renewals-ab12cd/web-9f3c1a.md.orig",
    "enrichment/2026-12-20-renewals-ab12cd/media-1.jpg.x1y2z3.tmp",
    "state/taxonomy.json.x1y2z3.tmp",
    "state/passes.jsonl~",
    "wiki/pins.md~",
    "wiki/topics/renewals.md.orig",
    "wiki/.obsidian/workspace.json",
]


@pytest.fixture
def ignoring(tmp_path, own_git):
    """An instance on a machine whose owner ignores everything, and one file git does show."""
    root = tmp_path / "notes"
    own_git(tmp_path, "init", "-q", str(root))
    (tmp_path / "excludes").write_text("*\n!*/\n!lens.md\n")
    own_git(root, "config", "core.excludesFile", str(tmp_path / "excludes"))
    for path in [*HIDDEN, *LITTER, "lens.md"]:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("x")
    return Git(root)


def test_what_the_owners_rules_hide_is_found_only_by_a_name_the_instance_gives(ignoring):
    assert set(tree.uncommitted(ignoring)) == {"lens.md", *HIDDEN}


def test_what_git_add_would_refuse_is_told_apart(ignoring):
    assert tree.hidden(ignoring, tree.uncommitted(ignoring)) == set(HIDDEN)
