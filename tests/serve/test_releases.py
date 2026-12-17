"""Tests for release notices: a result flags each instance it draws on that is pinned elsewhere.

Instances sync on their own schedules, so one this server reads can be on
another release than the server runs. A result says so, naming the instance,
and never refuses it.
"""

from pathlib import Path

import pytest

from dex_engine.pin import PIN_FILE, write_pin
from dex_engine.serve import steering
from dex_engine.serve.roster import build_roster
from dex_engine.serve.server import build_server
from dex_engine.version import engine_version

from .conftest import BOOKS, COFFEE, RELEASE, TEMPLATE, V60, record

FILMS = "dex-films"
OTHER = "v0.1.0"

# Every tool that names one instance, called against dex-coffee, the one
# instance the fixtures give a compiled map and a wiki.
SINGLE = [
    ("fetch", {"id": f"{COFFEE}/{V60}"}),
    ("page", {"name": "pour-over", "instance": COFFEE}),
    ("topics", {"instance": COFFEE}),
    ("entities", {"instance": COFFEE}),
    ("graph", {"instance": COFFEE}),
    ("capture", {"instance": COFFEE, "note": "a standing thought"}),
]


def other(name: str) -> str:
    return steering.release_notice(name, pinned=OTHER, release=RELEASE)


def unpinned(name: str) -> str:
    return steering.release_notice(name, pinned=None, release=RELEASE)


@pytest.fixture
def mixed(repos: list[Path], tmp_path: Path):
    """Three instances: coffee on another release, books with no pin, films on the server's."""
    films = tmp_path / FILMS
    (films / "corpus").mkdir(parents=True)
    (films / "state").mkdir()
    write_pin(repos[0], OTHER, "0" * 40)
    write_pin(films, RELEASE, "1" * 40)
    return build_server(build_roster([*repos, films]), template=TEMPLATE, release=RELEASE)


class TestTheNotice:
    def test_names_the_instance_its_release_and_the_servers(self):
        notice = steering.release_notice(COFFEE, pinned=OTHER, release=RELEASE)
        assert COFFEE in notice
        assert OTHER in notice
        assert RELEASE in notice
        assert "next scheduled run syncs it" in notice

    def test_an_unpinned_instance_says_it_has_no_release(self):
        notice = steering.release_notice(COFFEE, pinned=None, release=RELEASE)
        assert COFFEE in notice
        assert "no pinned release" in notice
        assert RELEASE in notice
        assert "next scheduled run syncs it" in notice


class TestSearch:
    def test_across_all_names_exactly_the_instances_on_another_release(self, mixed):
        result = record(mixed, "search", {"query": "the"})
        assert result["notices"] == [other(COFFEE), unpinned(BOOKS)]

    def test_an_instance_with_no_hits_is_still_checked(self, mixed):
        result = record(mixed, "search", {"query": "no such words anywhere"})
        assert result["total"] == 0
        assert result["notices"] == [other(COFFEE), unpinned(BOOKS)]

    def test_naming_one_instance_checks_only_that_one(self, mixed):
        assert record(mixed, "search", {"query": "Borges", "instance": BOOKS})["notices"] == [
            unpinned(BOOKS)
        ]
        assert record(mixed, "search", {"query": "x", "instance": FILMS})["notices"] == []

    def test_the_instance_on_another_release_is_still_read(self, mixed):
        found = record(mixed, "search", {"query": "V60"})["hits"]
        assert {hit["instance"] for hit in found} == {COFFEE}


class TestSingleInstanceTools:
    @pytest.mark.parametrize(("tool", "arguments"), SINGLE, ids=[tool for tool, _ in SINGLE])
    def test_another_release_is_named(self, mixed, tool, arguments):
        assert record(mixed, tool, arguments)["notices"] == [other(COFFEE)]

    @pytest.mark.parametrize(("tool", "arguments"), SINGLE, ids=[tool for tool, _ in SINGLE])
    def test_no_pin_is_named(self, mixed, repos, tool, arguments):
        (repos[0] / PIN_FILE).unlink()
        assert record(mixed, tool, arguments)["notices"] == [unpinned(COFFEE)]

    @pytest.mark.parametrize(("tool", "arguments"), SINGLE, ids=[tool for tool, _ in SINGLE])
    def test_the_servers_own_release_is_no_notice(self, mixed, repos, tool, arguments):
        write_pin(repos[0], RELEASE, "2" * 40)
        assert record(mixed, tool, arguments)["notices"] == []


class TestEveryPinMatching:
    def test_no_result_carries_a_notice(self, repos):
        for root in repos:
            write_pin(root, RELEASE, "3" * 40)
        server = build_server(build_roster(repos), template=TEMPLATE, release=RELEASE)
        assert record(server, "search", {"query": "the"})["notices"] == []
        for tool, arguments in SINGLE:
            assert record(server, tool, arguments)["notices"] == [], tool


class TestPinsAreReadAtEveryCall:
    def test_a_sync_between_two_calls_clears_the_notice(self, mixed, repos):
        assert record(mixed, "topics", {"instance": COFFEE})["notices"] == [other(COFFEE)]
        write_pin(repos[0], RELEASE, "4" * 40)
        assert record(mixed, "topics", {"instance": COFFEE})["notices"] == []

    def test_a_pin_moving_away_raises_one(self, mixed, tmp_path):
        assert record(mixed, "search", {"query": "x", "instance": FILMS})["notices"] == []
        write_pin(tmp_path / FILMS, OTHER, "5" * 40)
        assert record(mixed, "search", {"query": "x", "instance": FILMS})["notices"] == [
            other(FILMS)
        ]


class TestTheRunningRelease:
    def test_defaults_to_the_installed_engine(self, repos):
        write_pin(repos[0], f"v{engine_version()}", "6" * 40)
        server = build_server(build_roster(repos), template=TEMPLATE)
        assert record(server, "topics", {"instance": COFFEE})["notices"] == []
