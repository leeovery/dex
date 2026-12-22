"""Tests for run/jobs.py: which jobs an instance owes, and when one reads as the same job."""

import datetime

import pytest

from dex_engine.lint import LintFailure, LintFault, LintOutcome
from dex_engine.pipeline.types import Need, Status
from dex_engine.render import surfaces
from dex_engine.run import jobs
from dex_engine.run.git import Change, PathState
from dex_engine.run.jobs import JobKind
from dex_engine.run.state import Unreadable

NOW = datetime.datetime(2026, 12, 22, 5, 41, tzinfo=datetime.UTC)
ITEM = "2026-12-20-renewals-slip-ab12cd"
OTHER = "2026-12-21-invoice-terms-cd34ef"


def unit(url: str = "https://example.test/a", *, status=Status.MANUAL, reason="a paywall", **more):
    return {"item": ITEM, "url": url, "status": status, "reason": reason, **more}


@pytest.mark.parametrize("kind", list(JobKind))
def test_the_report_knows_every_kind(kind):
    payload = {"jobs": [{"kind": kind.value, "rows": [{"name": "one"}]}]}
    assert surfaces.render("run-report", payload).startswith("## Run — 1 job for you\n")


class TestParked:
    @pytest.mark.parametrize(
        "row",
        [
            unit(status=Status.BLOCKED, attempts=2, attempt_cap=8),
            unit(status=Status.ERROR),
            unit(status=Status.WAITING, need=Need.TRANSCRIBE),
            unit(status=Status.WAITING, need=Need.EXTRACT, drainable=True),
            unit(status=Status.BLOCKED, resting=True),
        ],
        ids=["blocked", "error", "no-provider", "drainable", "resting"],
    )
    def test_what_the_engine_or_the_config_holds_is_no_job(self, row):
        assert jobs.parked([row]) == []

    def test_one_the_engine_gave_up_on_is_judged_and_one_only_eyes_read_is_read(self):
        scan = unit("file:media/a.pdf", status=Status.WAITING, need=Need.OCR, cognitive=True)
        found = jobs.parked([unit(), scan])
        assert [(job.kind, job.subject) for job in found] == [
            (JobKind.PARKED, "https://example.test/a"),
            (JobKind.READ, "file:media/a.pdf"),
        ]
        assert found[0].rows == ({"name": ITEM, "details": ["a paywall", unit()["url"]]},)
        assert found[1].rows == (
            {"name": ITEM, "tags": ["`ocr`"], "details": ["file:media/a.pdf"]},
        )

    def test_it_is_another_job_once_its_reason_changes(self):
        [before], [same], [after] = (
            jobs.parked([row]) for row in (unit(), unit(), unit(reason="a thin page"))
        )
        assert before.fingerprint == same.fingerprint != after.fingerprint


class TestWriteUps:
    def test_an_item_several_reasons_raised_is_one_job(self, instance):
        [job] = jobs.write_ups(
            instance,
            named=[{"id": ITEM, "reason": "2 rewritten"}, {"id": ITEM, "reason": "a lost page"}],
            owing_digest=[ITEM],
            owing_units=(),
        )
        assert job.rows == ({"name": ITEM, "details": ["2 rewritten", "a lost page"]},)

    def test_one_the_state_on_disk_alone_owes_says_why(self, instance):
        [job] = jobs.write_ups(instance, named=[], owing_digest=[ITEM], owing_units=())
        assert job.rows[0].get("details") == ["its digest is missing, or older than what it holds"]

    def test_one_still_owed_a_source_waits(self, instance):
        found = jobs.write_ups(
            instance,
            named=[{"id": ITEM, "reason": "1 new enrichment file"}],
            owing_digest=[OTHER],
            owing_units={ITEM},
        )
        assert [job.subject for job in found] == [OTHER]

    def test_what_the_engine_did_not_write_there_is_no_part_of_it(self, instance):
        def fingerprint() -> str:
            [job] = jobs.write_ups(instance, named=[], owing_digest=[ITEM], owing_units=())
            return job.fingerprint

        fetched = instance.enrichment_dir / ITEM
        fetched.mkdir(parents=True)
        (fetched / "web-1.md").write_text("a page\n")
        before = fingerprint()
        (fetched / ".DS_Store").write_text("the desktop's\n")
        (fetched / "scans").mkdir()
        assert fingerprint() == before

    @pytest.mark.parametrize("path", [f"corpus/2026/{ITEM}.md", f"enrichment/{ITEM}/web-1.md"])
    def test_it_is_another_job_once_what_it_is_written_from_changes(self, instance, path):
        def fingerprint() -> str:
            [job] = jobs.write_ups(instance, named=[], owing_digest=[ITEM], owing_units=())
            return job.fingerprint

        (instance.root / path).parent.mkdir(parents=True)
        (instance.root / path).write_text("as it was\n")
        before = fingerprint()
        assert fingerprint() == before
        (instance.root / path).write_text("as it is now\n")
        assert fingerprint() != before


class TestLeftovers:
    def job(self, instance, state=PathState.MODIFIED):
        change = Change(path="lens.md", state=state, changed_at=NOW)
        return self.given(instance, change)

    @staticmethod
    def given(instance, change, *, hidden=()):
        return jobs.leftovers(
            instance, {change.path: change}, hidden=hidden, pending=[], handover=None, now=NOW
        )

    def test_they_are_the_same_job_until_a_file_changes(self, instance):
        (instance.root / "lens.md").write_text("Sales.\n")
        before = self.job(instance).fingerprint
        assert self.job(instance).fingerprint == before
        assert self.job(instance, PathState.UNMERGED).fingerprint != before
        (instance.root / "lens.md").write_text("Marketing.\n")
        assert self.job(instance).fingerprint != before

    def test_a_deleted_file_has_no_time_to_give(self, instance):
        change = Change(path="lens.md", state=PathState.DELETED, changed_at=None)
        job = self.given(instance, change)
        assert job.rows == ({"name": "lens.md", "tags": ["`deleted`", "no longer on disk"]},)

    def test_one_git_hides_says_how_it_is_committed(self, instance):
        change = Change(path="media/ab12cd/a.zip", state=PathState.UNTRACKED, changed_at=None)
        [row] = self.given(instance, change, hidden={change.path}).rows
        assert row.get("details") == [
            "git ignores it on this machine, so committing it needs `git add -f`"
        ]


class TestHealthCheck:
    @staticmethod
    def job(*texts: str) -> jobs.Job:
        failures = tuple(LintFailure(kind=LintFault.BROKEN_LINK, text=text) for text in texts)
        outcome = LintOutcome(report=f"{len(texts)} pages", exit_code=1, failures=failures)
        return jobs.health_check(outcome, why="failing")

    def test_it_is_the_same_job_while_it_finds_the_same_faults(self):
        assert self.job("a -> [[b]]").fingerprint == self.job("a -> [[b]]").fingerprint
        assert self.job("a -> [[b]]").fingerprint != self.job("a -> [[c]]").fingerprint

    def test_mending_one_failure_leaves_the_others_as_they_are_remembered(self):
        both = jobs.as_remembered(self.job("a -> [[b]]", "a -> [[c]]"))
        [left] = jobs.as_remembered(self.job("a -> [[c]]"))
        assert len(both) == 2
        assert left in both
        assert (left.kind, left.subject) == ("check", "broken-link: a -> [[c]]")

    def test_one_that_found_nothing_is_remembered_as_itself(self):
        [itself] = jobs.as_remembered(self.job())
        assert (itself.kind, itself.subject) == ("check", "health check")


class TestUnreadableState:
    def test_it_shows_the_first_lines_at_fault_and_counts_the_rest(self):
        faults = tuple(f"line {n}: torn" for n in range(1, 8))
        job = jobs.unreadable_state(Unreadable(path="state/passes.jsonl", faults=faults))
        assert job.rows[0].get("details") == [*faults[:5], "and 2 more lines"]

    def test_it_is_another_job_once_a_line_past_those_is_mended(self):
        def job(count: int) -> jobs.Job:
            faults = tuple(f"line {n}: torn" for n in range(count))
            return jobs.unreadable_state(Unreadable(path="state/passes.jsonl", faults=faults))

        assert job(9).fingerprint == job(9).fingerprint != job(8).fingerprint


def test_media_described_since_is_another_job():
    [before], [after] = (
        jobs.undescribed([{"item": ITEM, "binaries": 3, "described": described}])
        for described in (0, 1)
    )
    assert after.rows == ({"name": ITEM, "details": ["1 of 3 media files described"]},)
    assert before.fingerprint != after.fingerprint


def test_a_refused_captures_reason_is_one_line(instance):
    (instance.root / "inbox").mkdir()
    (instance.root / "inbox/a.md").write_text("x")
    job = jobs.refused_capture(instance, "inbox/a.md", "it will\n  not read")
    assert job.rows == ({"name": "inbox/a.md", "details": ["it will not read"]},)
