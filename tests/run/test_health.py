"""Tests for run/health.py: the ops log's lint lines, and when a check is due or waits."""

import datetime

import pytest

from dex_engine.run import health

TODAY = datetime.date(2026, 12, 22)


@pytest.mark.parametrize(
    ("log", "days"),
    [
        ("# Ops log\n", ()),
        (
            "## [2026-12-02] lint | one\n## [2026-12-15] lint | two\n## [2026-12-09] lint | x\n",
            (
                datetime.date(2026, 12, 2),
                datetime.date(2026, 12, 15),
                datetime.date(2026, 12, 9),
            ),
        ),
        (
            "## [2026-12-15] lint | x\n## [2026-12-15] lint | y\n",
            (datetime.date(2026, 12, 15),) * 2,
        ),
        ("## [2026-12-15] ingest | lint | x\n", ()),
        ("said ## [2026-12-15] lint | x\n", ()),
        ("## [2026-02-30] lint | x\n## [2026-02-03] lint | y\n", (datetime.date(2026, 2, 3),)),
        ("## [2026-12-22] lint | x\n", (datetime.date(2026, 12, 22),)),
        ("## [2027-12-15] lint | x\n## [2026-12-15] lint | y\n", (datetime.date(2026, 12, 15),)),
    ],
    ids=[
        "none",
        "each",
        "two in a day",
        "another op",
        "not a heading",
        "no such day",
        "today",
        "not yet",
    ],
)
def test_each_lint_line_is_a_check_a_session_judged(instance, log, days):
    instance.wiki_dir.mkdir()
    (instance.wiki_dir / "log.md").write_text(log)
    assert health.lint_days(instance, today=TODAY) == days


def test_no_log_is_no_check(instance):
    assert health.lint_days(instance, today=TODAY) == ()


@pytest.mark.parametrize(
    ("mechanical", "judged", "due"),
    [
        (datetime.date(2026, 12, 23), None, True),
        (None, datetime.date(2027, 12, 1), True),
        (datetime.date(2027, 12, 1), datetime.date(2026, 12, 15), True),
        (datetime.date(2027, 12, 1), datetime.date(2026, 12, 16), False),
        (datetime.date(2026, 12, 22), None, False),
    ],
)
def test_a_check_dated_after_today_is_none(mechanical, judged, due):
    assert health.due(mechanical, judged, today=TODAY) == due


@pytest.mark.parametrize(
    ("item", "digested", "taxonomy", "waits"),
    [
        (True, False, False, True),
        (True, True, False, False),
        (True, False, True, False),
        (False, False, False, False),
    ],
    ids=["none written up", "one written up", "a taxonomy", "no item"],
)
def test_it_waits_for_a_first_write_up_while_there_is_no_taxonomy(
    instance, item, digested, taxonomy, waits
):
    name = "2026-12-20-renewals-ab12cd.md"
    if item:
        (instance.corpus_dir / "2026").mkdir()
        (instance.corpus_dir / "2026" / name).write_text("x")
    if digested:
        instance.digests_dir.mkdir()
        (instance.digests_dir / name).write_text("- Slips.\n")
    if taxonomy:
        instance.taxonomy_path.write_text("{}")
    assert health.waits_for_a_first_item(instance) == waits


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
