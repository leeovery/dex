"""Tests for run/unfinished.py: what is filed of a job no session could finish."""

import datetime
import json

import pytest

from dex_engine.pipeline.issues import MAX_NEW_ISSUES_PER_RUN, MEMORY_FILE
from dex_engine.pipeline.observed import (
    MAX_CLAUSE_CHARS,
    MAX_STEP_CHARS,
    MAX_STEPS,
    IssuePayloadError,
    Observation,
    file_observed,
)
from dex_engine.run.jobs import JobKind, Missing
from dex_engine.run.memory import Unfinished
from dex_engine.run.unfinished import Filing, file_unfinished, observation
from tests.pipeline.test_issues import FakeGh

# What each kind can lack, whatever one of it does.
LACKING = {
    JobKind.BRANCH: [Missing.BRANCH],
    JobKind.LEFTOVERS: [Missing.COMMIT],
    JobKind.ANOMALY: [Missing.MIGRATION],
    JobKind.CONFLICT: [Missing.MERGE],
    JobKind.REPAIR: [Missing.READABLE, Missing.LFS],
    JobKind.CAPTURE: [Missing.CAPTURE],
    JobKind.WRITE_UP: [Missing.HARVEST, Missing.DIGEST, Missing.PLACE, Missing.WIKI],
    JobKind.READ: [Missing.READING],
    JobKind.DESCRIBE: [Missing.DESCRIPTION],
    JobKind.PARKED: [Missing.JUDGMENT],
    JobKind.CHECK: [Missing.LINT],
}


def unfinished(kind: JobKind = JobKind.WRITE_UP, *missing: str) -> Unfinished:
    return Unfinished(kind=kind.value, missing=missing or (Missing.DIGEST.value,))


def file(tmp_path, gh, *jobs: Unfinished, enabled: bool = True) -> Filing:
    return file_unfinished(
        jobs,
        enabled=enabled,
        state_dir=tmp_path,
        engine_version="0.3.0",
        today=lambda: datetime.date(2026, 12, 22),
        gh=gh,
    )


@pytest.mark.parametrize("kind", [kind for kind in JobKind if kind is not JobKind.DIRECTIVE])
def test_every_kind_is_filed_in_words_no_leak_rejector_refuses(tmp_path, kind):
    gh = FakeGh()
    filing = file(tmp_path, gh, unfinished(kind, *LACKING[kind]))
    assert len(gh.of("create")) == 1
    assert filing.unfiled == ()
    seen = observation(unfinished(kind, *LACKING[kind]))
    assert seen is not None
    assert max(len(seen.expected), len(seen.observed)) <= MAX_CLAUSE_CHARS
    assert len(seen.steps) <= MAX_STEPS
    assert max(map(len, seen.steps)) <= MAX_STEP_CHARS


def test_a_directive_is_never_filed():
    assert observation(unfinished(JobKind.DIRECTIVE)) is None


def test_one_issue_gathers_a_kind_whatever_each_job_lacked():
    first, second = (
        observation(unfinished(JobKind.WRITE_UP, missing))
        for missing in (Missing.DIGEST, Missing.WIKI)
    )
    assert first is not None
    assert second is not None
    assert (first.expected, first.observed) == (second.expected, second.observed)
    assert first.steps != second.steps


@pytest.mark.parametrize(
    "remembered",
    [
        Unfinished(kind="write-up", missing=("2026-12-20-sarah-collins-salary-ab12cd",)),
        Unfinished(kind="https://intranet.example.test/a", missing=("a digest",)),
    ],
)
def test_words_that_are_not_the_engines_own_are_never_filed(tmp_path, remembered):
    gh = FakeGh()
    assert file(tmp_path, gh, remembered) == Filing()
    assert gh.calls == []


def test_one_never_filed_keeps_no_other_from_it(tmp_path):
    gh = FakeGh()
    file(tmp_path, gh, unfinished(JobKind.DIRECTIVE), unfinished())
    assert len(gh.of("create")) == 1


def test_the_rejectors_stand_in_the_way_of_whatever_is_filed(tmp_path):
    gh = FakeGh()
    leaking = Observation(
        verb="run",
        expected="a session finishes a job",
        observed="2026-12-20-sarah-collins-salary-ab12cd was not finished",
    )
    with pytest.raises(IssuePayloadError, match="leaks instance content"):
        file_observed(
            leaking,
            enabled=True,
            state_dir=tmp_path,
            engine_version="0.3.0",
            today=lambda: datetime.date(2026, 12, 22),
            gh=gh,
        )
    assert gh.calls == []
    assert not (tmp_path / MEMORY_FILE).exists()


def test_what_cannot_be_filed_is_kept_and_said(tmp_path):
    def signed_out(_args):
        raise OSError("gh is not signed in")

    filing = file(tmp_path, signed_out, unfinished())
    assert filing.unfiled == (unfinished(),)
    assert filing.notes == ()
    [said] = filing.trouble
    assert said.startswith("write-up: issue filing failed (gh is not signed in)")


def test_more_kinds_than_one_run_may_file_wait_for_the_next(tmp_path):
    kinds = [JobKind.REPAIR, JobKind.CAPTURE, JobKind.WRITE_UP, JobKind.READ, JobKind.DESCRIBE]
    gh = FakeGh()
    filing = file(tmp_path, gh, *map(unfinished, kinds))
    assert len(gh.of("create")) == MAX_NEW_ISSUES_PER_RUN
    assert [one.kind for one in filing.unfiled] == ["read", "describe"]


def test_with_reports_off_it_is_only_recorded(tmp_path):
    gh = FakeGh()
    assert file(tmp_path, gh, unfinished(), enabled=False).unfiled == ()
    assert gh.calls == []
    [line] = (tmp_path / MEMORY_FILE).read_text().splitlines()
    assert json.loads(line)["filed"] is False
