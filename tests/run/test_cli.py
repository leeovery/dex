"""Tests for run/cli.py: where it refuses to run, what it hands on, and being stopped."""

import os
import signal
import time

import pytest

from dex_engine.run import cli
from dex_engine.run.run_pass import PassResult


@pytest.fixture(autouse=True)
def at_an_instance(instance, own_git, monkeypatch):
    (instance.root / "bin").mkdir()
    (instance.root / "bin" / "dex").write_text("#!/bin/sh\n")
    own_git(instance.root, "init", "-q")
    monkeypatch.chdir(instance.root)
    held = {one: signal.getsignal(one) for one in (signal.SIGTERM, signal.SIGHUP)}
    yield instance
    for one, handler in held.items():
        signal.signal(one, handler)


def passes(monkeypatch, outcome) -> list[dict]:
    """Stand a fake in for the pass, and record what the command hands it."""
    handed: list[dict] = []

    def run_pass(instance, seams, **how):
        handed.append({"instance": instance, "seams": seams, **how})
        return outcome() if callable(outcome) else outcome

    monkeypatch.setattr(cli, "run_pass", run_pass)
    return handed


class TestWhereItRuns:
    def test_a_directory_that_is_no_instance_is_refused(self, tmp_path, monkeypatch):
        handed = passes(monkeypatch, None)
        monkeypatch.chdir(tmp_path / "corpus")
        with pytest.raises(SystemExit) as refused:
            cli.main([])
        assert "corpus is not an instance's root" in str(refused.value.code)
        assert handed == []

    def test_an_instances_shape_inside_another_repository_is_refused(self, tmp_path, monkeypatch):
        handed = passes(monkeypatch, None)
        inner = tmp_path / "example"
        (inner / "bin").mkdir(parents=True)
        (inner / "bin" / "dex").write_text("")
        (inner / "state").mkdir()
        monkeypatch.chdir(inner)
        with pytest.raises(SystemExit) as refused:
            cli.main([])
        assert "not the top of a git repository" in str(refused.value.code)
        assert handed == []


class TestMain:
    def test_the_report_goes_to_stdout_and_a_clean_pass_exits_0(
        self, at_an_instance, monkeypatch, capsys
    ):
        handed = passes(monkeypatch, PassResult(report="Nothing left to do.\n", exit_code=0))
        cli.main([])
        assert capsys.readouterr().out == "Nothing left to do.\n"
        [how] = handed
        assert (how["instance"].root, how["asked_to_check"], how["back"]) == (
            at_an_instance.root,
            False,
            False,
        )

    def test_done_is_a_session_back_from_its_list(self, monkeypatch):
        handed = passes(monkeypatch, None)
        cli.main(["--done"])
        assert [how["back"] for how in handed] == [True]

    def test_a_failed_pass_prints_its_report_and_exits_1(self, monkeypatch, capsys):
        passes(monkeypatch, PassResult(report="## Run — failed\n", exit_code=1))
        with pytest.raises(SystemExit) as ended:
            cli.main([])
        assert ended.value.code == 1
        assert capsys.readouterr().out == "## Run — failed\n"

    def test_a_pass_that_re_executed_prints_nothing(self, monkeypatch, capsys):
        passes(monkeypatch, None)
        cli.main([])
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize(
        ("argv", "resume"),
        [
            ([], ("dex-run",)),
            (["--check"], ("dex-run", "--check")),
            # The tree the resumed pass finds holds a new pin, which is not a session's work.
            (["--done"], ("dex-run",)),
            (["--done", "--check"], ("dex-run", "--check")),
        ],
    )
    def test_a_new_release_resumes_it_with_its_flags(self, monkeypatch, argv, resume):
        handed = passes(monkeypatch, None)
        cli.main([*argv, "--previous-pin", "v0.3.0"])
        [how] = handed
        assert how["asked_to_check"] == ("--check" in argv)
        assert how["seams"].sync.keywords["resume"] == resume
        assert how["seams"].sync.keywords["previous_pin"] == "v0.3.0"


@pytest.mark.parametrize("stopped_by", [signal.SIGTERM, signal.SIGHUP])
def test_being_stopped_raises_where_the_pass_is_and_a_second_signal_does_not(
    monkeypatch, stopped_by
):
    cleaned_up: list[bool] = []

    def interrupted() -> None:
        try:
            os.kill(os.getpid(), stopped_by)
            time.sleep(5)
            pytest.fail("the signal raised nothing")
        finally:
            os.kill(os.getpid(), signal.SIGTERM)
            cleaned_up.append(True)

    passes(monkeypatch, interrupted)
    with pytest.raises(SystemExit) as ended:
        cli.main([])
    assert ended.value.code == 128 + stopped_by
    assert cleaned_up == [True]
