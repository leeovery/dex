"""Tests for run/state.py: every line at fault in a state file, each by its number."""

import pytest

from dex_engine.run.state import Unreadable, unreadable, unreadable_among


def test_an_instance_with_no_state_yet_has_none_that_will_not_read(instance):
    assert unreadable(instance) == ()


def test_every_line_at_fault_is_named_and_a_blank_one_is_not(instance):
    instance.passes_path.write_bytes(b'{"stage": "digest"}\n\n{torn\n[1]\n\xff\xfe\n{}\n')
    [found] = unreadable(instance)
    assert found.path == "state/passes.jsonl"
    assert [fault.partition(":")[0] for fault in found.faults] == ["line 3", "line 4", "line 5"]


def test_each_file_that_will_not_read_is_found(instance):
    logs = ("migrations", "directives", "enrichment-ledger", "issue-reports")
    for name in logs:
        (instance.state_dir / f"{name}.jsonl").write_text("{torn\n")
    (instance.state_dir / "exclusions.tsv").write_text("<<<<<<< HEAD\n")
    (instance.root / ".dex-engine-pin").write_text("half a l")
    instance.config_path.write_text('{"media_fetch": "leed"}')
    instance.taxonomy_path.write_text("[]")
    instance.entity_members_path.write_text('{"acme": ["one"]}')
    assert [found.path for found in unreadable(instance)] == [
        "state/migrations.jsonl",
        "state/directives.jsonl",
        "state/enrichment-ledger.jsonl",
        "state/issue-reports.jsonl",
        "state/exclusions.tsv",
        ".dex-engine-pin",
        "state/config.json",
        "state/taxonomy.json",
    ]


def test_only_a_conflicts_markers_are_a_fault_in_the_exclusions(instance):
    """Any other line reads as one, so a marker would be taken for the id of an item."""
    (instance.state_dir / "exclusions.tsv").write_text(
        "a-ab12cd\tgone\n<<<<<<< HEAD\nb-cd34ef\tgone\n=======\nb-cd34ef\tspam\n"
        ">>>>>>> origin/main\nan old line with no reason\n========\n"
    )
    [found] = unreadable(instance)
    assert [fault.partition(":")[0] for fault in found.faults] == ["line 2", "line 4", "line 6"]


@pytest.mark.parametrize("written", [b"\xff\xfe", b"{"])
def test_a_whole_file_that_is_not_json_is_one_fault(instance, written):
    instance.taxonomy_path.write_bytes(written)
    [found] = unreadable(instance)
    assert found == Unreadable(path="state/taxonomy.json", faults=(found.faults[0],))


@pytest.mark.parametrize(
    ("written", "fault"),
    [
        ('{"media_fetch": "none"', "invalid JSON: Expecting ',' delimiter: line 1 column 23"),
        ('{"media": "none"}', "unknown"),
    ],
)
def test_a_configs_fault_is_as_the_config_gives_it(instance, written, fault):
    instance.config_path.write_text(written)
    [found] = unreadable(instance)
    [said] = found.faults
    assert said.startswith(fault)


class TestAmongThePathsASessionWrote:
    ITEM = "corpus/2026/2026-12-20-a-call-ab12cd.md"
    DIGEST = "state/digests/2026-12-20-a-call-ab12cd.md"

    @pytest.mark.parametrize("path", [ITEM, DIGEST])
    def test_an_item_or_a_digest_that_will_not_read_is_found(self, instance, path):
        (instance.root / path).parent.mkdir(parents=True)
        (instance.root / path).write_text("no frontmatter\n")
        [found] = unreadable_among(instance, [path])
        assert found.path == path
        assert found.faults

    @pytest.mark.parametrize(
        "path",
        [ITEM, DIGEST, "corpus/2026/.draft.md", "state/digests/notes.txt", "wiki/topics/a.md"],
    )
    def test_one_that_is_gone_and_any_other_file_is_not(self, instance, path):
        if path not in {self.ITEM, self.DIGEST}:
            (instance.root / path).parent.mkdir(parents=True, exist_ok=True)
            (instance.root / path).write_text("no frontmatter\n")
        assert unreadable_among(instance, [path]) == ()
