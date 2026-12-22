"""Tests for run/health.py: the ops log's lint lines, and an unreadable one among them."""

import datetime

import pytest

from dex_engine.run import health

TODAY = datetime.date(2026, 12, 22)


@pytest.mark.parametrize(
    ("log", "day"),
    [
        ("# Ops log\n", None),
        (
            "## [2026-12-02] lint | one\n## [2026-12-15] lint | two\n## [2026-12-09] lint | x\n",
            datetime.date(2026, 12, 15),
        ),
        ("## [2026-12-15] ingest | lint | x\n", None),
        ("said ## [2026-12-15] lint | x\n", None),
        ("## [2026-02-30] lint | x\n## [2026-02-03] lint | y\n", datetime.date(2026, 2, 3)),
        ("## [2026-12-22] lint | x\n", datetime.date(2026, 12, 22)),
        (
            "## [2027-12-15] lint | x\n## [2026-12-15] lint | y\n",
            datetime.date(2026, 12, 15),
        ),
    ],
    ids=["none", "newest", "another op", "not a heading", "no such day", "today", "not yet"],
)
def test_the_last_judged_check_is_the_newest_lint_line(instance, log, day):
    instance.wiki_dir.mkdir()
    (instance.wiki_dir / "log.md").write_text(log)
    assert health.last_judged(instance, today=TODAY) == day


def test_no_log_is_no_check(instance):
    assert health.last_judged(instance, today=TODAY) is None


def test_an_instance_never_checked_is_due_and_any_item_is_new(instance):
    assert health.due(None, None, today=TODAY)
    assert not health.items_added_since(instance, None)
    (instance.corpus_dir / "2026").mkdir()
    (instance.corpus_dir / "2026" / "an-item.md").write_text("x")
    assert health.items_added_since(instance, None)


@pytest.mark.parametrize(("day", "new"), [("2026-12-20", True), ("2026-12-21", False)])
def test_an_item_is_new_from_the_day_after(instance, own_git, monkeypatch, day, new):
    def commit(on: str) -> None:
        monkeypatch.setenv("GIT_COMMITTER_DATE", f"{on}T05:41:00+00:00")
        own_git(instance.root, "add", "-A")
        own_git(instance.root, "commit", "-q", "-m", "a commit")

    own_git(instance.root, "init", "-q")
    item = instance.corpus_dir / "2026" / "2026-12-20-renewals-ab12cd.md"
    item.parent.mkdir()
    item.write_text("Renewals slip when the invoice is late.\n")
    commit("2026-12-21")
    # Renamed later, which adds no item.
    item.rename(item.with_name("2026-12-20-late-invoices-ab12cd.md"))
    commit("2026-12-22")
    assert health.items_added_since(instance, datetime.date.fromisoformat(day)) == new
