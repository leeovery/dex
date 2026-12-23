"""Tests for run/memory.py: what is written reads back, and what can't be read is empty."""

import json
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from hypothesis import given
from hypothesis import strategies as st

from dex_engine.run import memory
from dex_engine.run.memory import (
    MEMORY_FILE,
    HandedCheck,
    HandedItem,
    Handover,
    InConflict,
    Job,
    Memory,
    MissingFile,
    Recalled,
    Tries,
    Unfinished,
    Unread,
)

WRITE_UP = Job(kind="write-up", subject="2026-12-21-sales-call", fingerprint="a1b2")
PARKED = Job(kind="parked", subject="9f3c", fingerprint="manual: paywall")
FULL = Memory(
    handover=Handover(at=datetime(2026, 12, 22, 5, 41, tzinfo=UTC), jobs=(WRITE_UP, PARKED)),
    carried=(
        Handover(
            at=datetime(2026, 12, 21, 5, 41, tzinfo=UTC), jobs=(PARKED,), back=True, moved=True
        ),
    ),
    tries=(Tries(job=WRITE_UP, count=2),),
    left=(PARKED,),
    set_aside=(WRITE_UP,),
    unfiled=(Unfinished(kind="write-up", missing=("a digest", "a wiki pass")),),
    writing=(HandedItem(item="2026-12-21-sales-call", digests=1, wikis=0),),
    anomalies=("migration 20 skipped raw/export.json",),
    last_mechanical_check=date(2026, 12, 20),
    check_asked=True,
    check_handed=HandedCheck(day=date(2026, 12, 21), lines=1),
    missing=(MissingFile(capture="20261221-050000.md", since=date(2026, 12, 21)),),
    in_conflict=(InConflict(path="lens.md", quoted=("a1b2c3d4e5f6",)),),
    engine="0.3.0",
    begun=date(2026, 12, 1),
)
STORED = {
    "version": 1,
    "handover": {
        "at": "2026-12-22T05:41:00+00:00",
        "jobs": [
            {"kind": "write-up", "subject": "2026-12-21-sales-call", "fingerprint": "a1b2"},
            {"kind": "parked", "subject": "9f3c", "fingerprint": "manual: paywall"},
        ],
        "back": False,
        "moved": False,
    },
    "carried": [
        {
            "at": "2026-12-21T05:41:00+00:00",
            "jobs": [{"kind": "parked", "subject": "9f3c", "fingerprint": "manual: paywall"}],
            "back": True,
            "moved": True,
        }
    ],
    "tries": [
        {
            "job": {
                "kind": "write-up",
                "subject": "2026-12-21-sales-call",
                "fingerprint": "a1b2",
            },
            "count": 2,
        }
    ],
    "left": [{"kind": "parked", "subject": "9f3c", "fingerprint": "manual: paywall"}],
    "set_aside": [{"kind": "write-up", "subject": "2026-12-21-sales-call", "fingerprint": "a1b2"}],
    "unfiled": [{"kind": "write-up", "missing": ["a digest", "a wiki pass"]}],
    "writing": [{"item": "2026-12-21-sales-call", "digests": 1, "wikis": 0}],
    "anomalies": ["migration 20 skipped raw/export.json"],
    "last_mechanical_check": "2026-12-20",
    "check_asked": True,
    "check_handed": {"day": "2026-12-21", "lines": 1},
    "missing": [{"capture": "20261221-050000.md", "since": "2026-12-21"}],
    "in_conflict": [{"path": "lens.md", "quoted": ["a1b2c3d4e5f6"]}],
    "engine": "0.3.0",
    "begun": "2026-12-01",
}


def test_it_is_written_in_the_shape_other_releases_read(tmp_path):
    memory.write(tmp_path, FULL)
    assert json.loads((tmp_path / MEMORY_FILE).read_text()) == STORED


def test_the_stored_shape_reads_back(tmp_path):
    (tmp_path / MEMORY_FILE).write_text(json.dumps(STORED))
    assert memory.read(tmp_path) == Recalled(memory=FULL)


def test_an_empty_memory_reads_back_as_one_that_was_kept(tmp_path):
    memory.write(tmp_path, Memory())
    assert memory.read(tmp_path) == Recalled(memory=Memory())


TEXT = st.text(st.characters())  # lone surrogates too: how a name that isn't UTF-8 reads
JOBS = st.builds(Job, kind=TEXT, subject=TEXT, fingerprint=TEXT)
ZONES = st.sampled_from([UTC, timezone(timedelta(hours=-5, minutes=-30))])
HANDOVERS = st.builds(
    Handover,
    at=st.datetimes(timezones=ZONES),
    jobs=st.lists(JOBS, max_size=3).map(tuple),
    back=st.booleans(),
    moved=st.booleans(),
)
UNFINISHED = st.builds(Unfinished, kind=TEXT, missing=st.lists(TEXT, max_size=3).map(tuple))
WRITING = st.builds(HandedItem, item=TEXT, digests=st.integers(0, 9), wikis=st.integers(0, 9))
MEMORIES = st.builds(
    Memory,
    handover=st.none() | HANDOVERS,
    carried=st.lists(HANDOVERS, max_size=2).map(tuple),
    set_aside=st.lists(JOBS, max_size=3).map(tuple),
    unfiled=st.lists(UNFINISHED, max_size=3).map(tuple),
    writing=st.lists(WRITING, max_size=3).map(tuple),
    tries=st.lists(st.builds(Tries, job=JOBS, count=st.integers(0, 9)), max_size=3).map(tuple),
    left=st.lists(JOBS, max_size=3).map(tuple),
    anomalies=st.lists(TEXT, max_size=3).map(tuple),
    last_mechanical_check=st.none() | st.dates(),
    check_asked=st.booleans(),
    check_handed=st.none() | st.builds(HandedCheck, day=st.dates(), lines=st.integers(0, 9)),
    missing=st.lists(st.builds(MissingFile, capture=TEXT, since=st.dates()), max_size=3).map(tuple),
    in_conflict=st.lists(
        st.builds(InConflict, path=TEXT, quoted=st.lists(TEXT, max_size=2).map(tuple)), max_size=3
    ).map(tuple),
    engine=st.none() | TEXT,
    begun=st.none() | st.dates(),
)


@given(kept=MEMORIES)
def test_whatever_is_kept_reads_back(tmp_path_factory, kept):
    cache = tmp_path_factory.mktemp("cache")
    memory.write(cache, kept)
    assert memory.read(cache) == Recalled(memory=kept)


def test_no_file_reads_as_empty_and_missing(tmp_path):
    assert memory.read(tmp_path / "cache") == Recalled(memory=Memory(), unread=Unread.MISSING)


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"version": 2, "shape": "nobody has thought of yet"}, id="newer"),
        pytest.param(STORED | {"version": 0}, id="older"),
    ],
)
def test_another_versions_file_reads_as_empty(tmp_path, fields):
    (tmp_path / MEMORY_FILE).write_text(json.dumps(fields))
    assert memory.read(tmp_path) == Recalled(memory=Memory(), unread=Unread.UNKNOWN_VERSION)


@pytest.mark.parametrize(
    "written",
    [
        pytest.param(b"", id="empty"),
        pytest.param(json.dumps(STORED)[:200].encode(), id="cut short"),
        pytest.param(b"\xff\xfe", id="not text"),
        pytest.param(b"[]", id="not an object"),
        pytest.param(b"[" * 200_000, id="nested past reading"),
        pytest.param(json.dumps({"version": 1}).encode(), id="nothing but a version"),
        pytest.param(json.dumps(STORED | {"version": True}).encode(), id="a version of true"),
        pytest.param(json.dumps(STORED | {"handover": "open"}).encode(), id="a word for a list"),
        pytest.param(json.dumps(STORED | {"left": {}}).encode(), id="an object for a list"),
        pytest.param(json.dumps(STORED | {"anomalies": [3]}).encode(), id="a number for text"),
        pytest.param(
            json.dumps(STORED | {"tries": [{"job": STORED["left"][0], "count": "2"}]}).encode(),
            id="text for a number",
        ),
        pytest.param(json.dumps(STORED | {"last_mechanical_check": "soon"}).encode(), id="no date"),
        pytest.param(json.dumps(STORED | {"check_asked": "yes"}).encode(), id="text for a flag"),
        pytest.param(json.dumps(STORED | {"check_handed": "2026-12-21"}).encode(), id="a bare day"),
        pytest.param(json.dumps(STORED | {"missing": [{"capture": "a.md"}]}).encode(), id="no day"),
        pytest.param(json.dumps(STORED | {"unfiled": ["write-up"]}).encode(), id="a bare kind"),
        pytest.param(json.dumps(STORED | {"writing": [{"item": "a"}]}).encode(), id="no counts"),
        pytest.param(json.dumps(STORED | {"in_conflict": ["a.md"]}).encode(), id="a bare path"),
        pytest.param(json.dumps(STORED | {"engine": 3}).encode(), id="a number for a release"),
    ],
)
def test_a_torn_file_reads_as_empty(tmp_path, written):
    (tmp_path / MEMORY_FILE).write_bytes(written)
    assert memory.read(tmp_path) == Recalled(memory=Memory(), unread=Unread.TORN)


def test_a_file_that_cannot_be_opened_reads_as_empty(tmp_path):
    (tmp_path / MEMORY_FILE).mkdir()
    assert memory.read(tmp_path) == Recalled(memory=Memory(), unread=Unread.TORN)


def test_writing_makes_the_cache_and_leaves_nothing_else_in_it(tmp_path):
    memory.write(tmp_path / "cache", FULL)
    memory.write(tmp_path / "cache", Memory())
    assert [path.name for path in (tmp_path / "cache").iterdir()] == [MEMORY_FILE]


def test_a_file_that_cannot_be_written_is_an_error(tmp_path):
    (tmp_path / "cache").write_text("a file where the directory belongs")
    with pytest.raises(OSError):  # noqa: PT011 — any of the ways a disk refuses
        memory.write(tmp_path / "cache", FULL)
