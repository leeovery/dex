"""Tests for run/tree.py: telling what changed between two looks at the same paths."""

from dex_engine.run import tree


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


def test_a_path_only_the_second_look_found_is_changed(tmp_path):
    (tmp_path / "new.md").write_text("new\n")
    assert tree.changed({}, tree.marks(tmp_path, ["new.md"])) == {"new.md"}


def test_a_path_that_left_the_second_look_has_nothing_to_commit():
    assert tree.changed({"settled.md": "abc"}, {}) == set()
