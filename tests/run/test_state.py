"""Tests for run/state.py: every line at fault in a state file, each by its number."""

import pytest

from dex_engine.run.state import Unreadable, unreadable


def test_an_instance_with_no_state_yet_has_none_that_will_not_read(instance):
    assert unreadable(instance) == ()


def test_every_line_at_fault_is_named_and_a_blank_one_is_not(instance):
    instance.passes_path.write_bytes(b'{"stage": "digest"}\n\n{torn\n[1]\n\xff\xfe\n{}\n')
    [found] = unreadable(instance)
    assert found.path == "state/passes.jsonl"
    assert [fault.partition(":")[0] for fault in found.faults] == ["line 3", "line 4", "line 5"]


def test_each_file_that_will_not_read_is_found(instance):
    for name in ("migrations.jsonl", "directives.jsonl", "enrichment-ledger.jsonl"):
        (instance.state_dir / name).write_text("{torn\n")
    (instance.root / ".dex-engine-pin").write_text("half a l")
    instance.config_path.write_text('{"media_fetch": "leed"}')
    instance.taxonomy_path.write_text("[]")
    instance.entity_members_path.write_text('{"acme": ["one"]}')
    assert [found.path for found in unreadable(instance)] == [
        "state/migrations.jsonl",
        "state/directives.jsonl",
        "state/enrichment-ledger.jsonl",
        ".dex-engine-pin",
        "state/config.json",
        "state/taxonomy.json",
    ]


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
