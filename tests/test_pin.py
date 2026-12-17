"""Tests for pin.py's mtime reader and release check; the line's readers are tested through sync."""

import os

import pytest

from dex_engine.pin import PIN_FILE, pin_written, pins_release, write_pin


def test_a_pin_is_dated_by_when_it_was_written(tmp_path):
    write_pin(tmp_path, "v0.2.0", "abc")
    os.utime(tmp_path / PIN_FILE, (1_800_000_000.0, 1_800_000_000.0))
    assert pin_written(tmp_path) == 1_800_000_000.0


def test_no_pin_has_no_date(tmp_path):
    assert pin_written(tmp_path) is None


@pytest.mark.parametrize(
    ("tag", "version"),
    [
        pytest.param("v0.3.0", "0.3.0", id="a tag with its v"),
        pytest.param("0.3.0", "0.3.0", id="a tag without one"),
        pytest.param("v0.3.0", "v0.3.0", id="a version given as a tag"),
    ],
)
def test_a_pin_names_its_release_however_the_tag_is_written(tmp_path, tag, version):
    write_pin(tmp_path, tag, "abc")
    assert pins_release(tmp_path, version)


def test_a_pin_on_another_release_names_not_this_one(tmp_path):
    write_pin(tmp_path, "v0.2.9", "abc")
    assert not pins_release(tmp_path, "0.3.0")


def test_no_pin_names_no_release(tmp_path):
    assert not pins_release(tmp_path, "0.3.0")


def test_a_pin_that_will_not_read_names_no_release(tmp_path):
    (tmp_path / PIN_FILE).write_bytes(b"v0.3.0 \xff\xfe\n")
    assert not pins_release(tmp_path, "0.3.0")
