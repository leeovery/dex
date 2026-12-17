"""Tests for pin.py's mtime reader; the line's own readers are tested through sync."""

import os

from dex_engine.pin import PIN_FILE, pin_written, write_pin


def test_a_pin_is_dated_by_when_it_was_written(tmp_path):
    write_pin(tmp_path, "v0.2.0", "abc")
    os.utime(tmp_path / PIN_FILE, (1_800_000_000.0, 1_800_000_000.0))
    assert pin_written(tmp_path) == 1_800_000_000.0


def test_no_pin_has_no_date(tmp_path):
    assert pin_written(tmp_path) is None
