"""Tests for run/lock.py: one holder at a time, and none left behind by a dead process."""

import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dex_engine.run.lock import LOCK_FILE, Holder, LockHeldError, PassLock

STARTED = datetime(2026, 12, 22, 5, 41, tzinfo=UTC)
LATER = datetime(2026, 12, 22, 6, 0, tzinfo=UTC)

CHILD = """
import sys
from datetime import datetime
from pathlib import Path

from dex_engine.run.lock import PassLock

lock = PassLock.take(Path(sys.argv[1]), now=datetime.fromisoformat(sys.argv[2]), doing="syncing")
print("held", flush=True)
sys.stdin.read()
"""


@contextmanager
def another_process_holding(cache: Path) -> Iterator[subprocess.Popen[str]]:
    child = subprocess.Popen(  # noqa: S603 — this interpreter, test-built args
        [sys.executable, "-c", CHILD, str(cache), STARTED.isoformat()],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    with child:
        try:
            assert child.stdout is not None
            assert child.stdout.readline() == "held\n"
            yield child
        finally:
            child.kill()


def test_a_second_process_is_told_who_holds_it(tmp_path):
    with another_process_holding(tmp_path), pytest.raises(LockHeldError) as held:
        PassLock.take(tmp_path, now=LATER, doing="syncing")
    assert held.value.holder == Holder(since=STARTED, doing="syncing")


def test_killing_the_holder_frees_it(tmp_path):
    with another_process_holding(tmp_path) as child:
        child.kill()
        child.wait()
        with PassLock.take(tmp_path, now=LATER, doing="syncing"):
            pass


def test_the_holder_says_what_it_is_doing_now(tmp_path):
    with PassLock.take(tmp_path, now=STARTED, doing="fetching every source it holds") as lock:
        lock.doing("pushing")
        with pytest.raises(LockHeldError) as held:
            PassLock.take(tmp_path, now=LATER, doing="syncing")
    assert held.value.holder == Holder(since=STARTED, doing="pushing")


def test_being_refused_leaves_the_holder_in_place(tmp_path):
    with PassLock.take(tmp_path, now=STARTED, doing="syncing"):
        for _ in range(2):
            with pytest.raises(LockHeldError):
                PassLock.take(tmp_path, now=LATER, doing="syncing")


@pytest.mark.parametrize(
    "written",
    [
        pytest.param(b"", id="nothing yet"),
        pytest.param(b'{"since": "2026-12', id="half a line"),
        pytest.param(b"[]\n", id="not a holder"),
        pytest.param(b'{"since": "2026-12-22T05:41:00+00:00"}\n', id="a holder doing nothing"),
        pytest.param(b"\xff\n", id="not text"),
    ],
)
def test_a_holder_that_cannot_be_read_still_holds_it(tmp_path, written):
    with PassLock.take(tmp_path, now=STARTED, doing="syncing"):
        (tmp_path / LOCK_FILE).write_bytes(written)
        with pytest.raises(LockHeldError) as held:
            PassLock.take(tmp_path, now=LATER, doing="syncing")
    assert held.value.holder is None


def test_a_file_left_behind_stops_nobody(tmp_path):
    (tmp_path / "cache").mkdir()
    (tmp_path / LOCK_FILE).write_text('{"since": "2026-12-01T00:00:00+00:00", "doing": "x"}\n')
    with PassLock.take(tmp_path, now=STARTED, doing="syncing"):
        with pytest.raises(LockHeldError) as held:
            PassLock.take(tmp_path, now=LATER, doing="syncing")
        assert held.value.holder == Holder(since=STARTED, doing="syncing")


def test_releasing_lets_the_next_pass_in_and_forgets_this_one(tmp_path):
    lock = PassLock.take(tmp_path, now=STARTED, doing="syncing")
    lock.release()
    lock.release()
    assert not (tmp_path / LOCK_FILE).exists()
    with PassLock.take(tmp_path, now=LATER, doing="syncing"):
        pass


def test_a_pass_that_fails_releases_it(tmp_path):
    with pytest.raises(ZeroDivisionError), PassLock.take(tmp_path, now=STARTED, doing="syncing"):
        raise ZeroDivisionError
    with PassLock.take(tmp_path, now=LATER, doing="syncing"):
        pass


def test_a_released_lock_has_nothing_to_say(tmp_path):
    lock = PassLock.take(tmp_path, now=STARTED, doing="syncing")
    lock.release()
    with pytest.raises(ValueError, match="released"):
        lock.doing("pushing")


def test_emptying_the_cache_lets_no_second_pass_in(tmp_path):
    with PassLock.take(tmp_path, now=STARTED, doing="syncing") as lock:
        shutil.rmtree(tmp_path / "cache")
        with pytest.raises(LockHeldError) as held:
            PassLock.take(tmp_path, now=LATER, doing="syncing")
        assert held.value.holder is None
        lock.doing("pushing")
        with pytest.raises(LockHeldError) as held:
            PassLock.take(tmp_path, now=LATER, doing="syncing")
        assert held.value.holder == Holder(since=STARTED, doing="pushing")


def test_a_pass_that_cannot_say_what_it_is_doing_still_holds_it(tmp_path):
    (tmp_path / "cache").write_text("a file where the directory belongs")
    with PassLock.take(tmp_path, now=STARTED, doing="syncing"), pytest.raises(LockHeldError):
        PassLock.take(tmp_path, now=LATER, doing="syncing")
    with PassLock.take(tmp_path, now=LATER, doing="syncing"):
        pass
