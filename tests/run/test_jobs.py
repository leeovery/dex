"""Tests for run/jobs.py: which jobs an instance owes, and when one reads as the same job."""

import datetime

import pytest

from dex_engine.lint import LintFailure, LintFault, LintOutcome
from dex_engine.pipeline.types import Instance, Need, Status
from dex_engine.render import surfaces
from dex_engine.run import jobs, memory
from dex_engine.run.git import Change, PathState
from dex_engine.run.jobs import JobKind, Missing
from dex_engine.run.state import Unreadable

NOW = datetime.datetime(2026, 12, 22, 5, 41, tzinfo=datetime.UTC)
ITEM = "2026-12-20-renewals-slip-ab12cd"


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
    @staticmethod
    def job(  # noqa: PLR0913 — what is passed on, each with a default
        instance, *, named=(), owing_digest=(), part_written=(), missing=(Missing.DIGEST,), left=()
    ):
        [job] = jobs.write_ups(
            instance,
            named=named,
            owing_digest=owing_digest,
            part_written=part_written,
            missing=lambda _item: missing,
            left={ITEM: left},
        )
        return job

    def test_an_item_several_reasons_raised_is_one_job(self, instance):
        job = self.job(
            instance,
            named=[{"id": ITEM, "reason": "2 rewritten"}, {"id": ITEM, "reason": "a lost page"}],
            owing_digest=[ITEM],
            part_written=[ITEM],
        )
        assert job.rows == ({"name": ITEM, "details": ["2 rewritten", "a lost page"]},)

    def test_one_the_state_on_disk_alone_owes_says_why(self, instance):
        job = self.job(instance, owing_digest=[ITEM], part_written=[ITEM])
        assert job.rows[0].get("details") == ["its digest is missing, or older than what it holds"]
        job = self.job(instance, part_written=[ITEM])
        assert job.rows[0].get("details") == [
            "its digest is in, and the rest of its write-up is not"
        ]

    def test_it_is_another_job_once_a_step_of_it_is_done(self, instance):
        before = self.job(instance, owing_digest=[ITEM], missing=(Missing.DIGEST, Missing.WIKI))
        after = self.job(instance, owing_digest=[ITEM], missing=(Missing.WIKI,))
        assert after.missing == (Missing.WIKI,)
        assert before.fingerprint != after.fingerprint

    def test_what_the_engine_did_not_write_there_is_no_part_of_it(self, instance):
        def fingerprint() -> str:
            return self.job(instance, owing_digest=[ITEM]).fingerprint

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
            return self.job(instance, owing_digest=[ITEM]).fingerprint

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
    def given(instance, change, *, hidden=(), lists=()):
        return jobs.leftovers(
            instance, {change.path: change}, hidden=hidden, pending=[], given=lists, now=NOW
        )

    def test_each_list_they_may_belong_to_says_what_became_of_it(self, instance):
        earlier = NOW - datetime.timedelta(days=1)
        write_up = memory.Job(kind="write-up", subject=ITEM, fingerprint="a1")
        lists = [
            memory.Handover(at=earlier, jobs=(write_up,)),
            memory.Handover(at=NOW, jobs=(), back=True),
        ]
        change = Change(path="lens.md", state=PathState.DELETED, changed_at=None)
        assert self.given(instance, change, lists=lists).notes[1:] == (
            f"a list given at 2026-12-21 05:41 UTC was not finished: write-up {ITEM}",
            "a list given at 2026-12-22 05:41 UTC came back, and is not checked yet: no jobs",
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
    def outcome(*texts: str) -> LintOutcome:
        failures = tuple(LintFailure(kind=LintFault.BROKEN_LINK, text=text) for text in texts)
        return LintOutcome(report=f"{len(texts)} pages", exit_code=1, failures=failures)

    def job(self, *texts: str, why: str = "failing") -> jobs.Job:
        return jobs.health_check(self.outcome(*texts), why=why)

    def test_the_check_is_the_same_whatever_it_finds(self):
        [check, *_] = jobs.as_remembered(self.job("a -> [[b]]"))
        [again, *_] = jobs.as_remembered(self.job("a -> [[c]]"))
        assert check == again == jobs.CHECK
        assert (check.kind, check.subject) == ("check", "health check")

    def test_mending_one_failure_leaves_the_others_as_they_are_remembered(self):
        both = jobs.as_remembered(self.job("a -> [[b]]", "a -> [[c]]"))
        [_, left] = jobs.as_remembered(self.job("a -> [[c]]"))
        assert len(both) == 3
        assert left in both
        assert (left.kind, left.subject) == ("check", "broken-link: a -> [[c]]")

    def test_one_no_session_need_judge_is_only_what_it_found(self):
        assert self.job(why="").findings == ()
        assert jobs.CHECK not in self.job("a -> [[b]]", why="").findings

    def test_what_was_left_is_named_beside_the_report(self):
        outcome = self.outcome("a -> [[b]]")
        job = jobs.health_check(outcome, why="asked for", left=jobs.failures(outcome))
        assert job.notes == (
            "looked at before and left, so not to be repaired again: broken-link: a -> [[b]]",
        )


class TestUnreadableState:
    @staticmethod
    def job(instance: Instance, count: int) -> jobs.Job:
        faults = tuple(f"line {n}: torn" for n in range(1, count + 1))
        return jobs.unreadable_state(instance, Unreadable(path="state/passes.jsonl", faults=faults))

    def test_it_shows_the_first_lines_at_fault_and_counts_the_rest(self, instance):
        assert self.job(instance, 7).rows[0].get("details") == [
            *(f"line {n}: torn" for n in range(1, 6)),
            "and 2 more lines",
        ]

    def test_it_is_another_job_once_a_line_past_those_is_mended(self, instance):
        before = self.job(instance, 9).fingerprint
        assert self.job(instance, 9).fingerprint == before != self.job(instance, 8).fingerprint


def test_a_path_of_a_conflict_is_another_job_once_it_is_settled_or_worked_on(instance):
    for name in ("a.md", "b.md", "c.md"):
        (instance.root / name).write_text("in conflict\n")
    before = jobs.conflict(instance, dict.fromkeys(["a.md", "b.md", "c.md"]))
    (instance.root / "b.md").write_text("in conflict still\n")
    after = jobs.conflict(
        instance, dict.fromkeys(["b.md", "c.md"], "still unmerged"), settled=["a.md"]
    )
    assert [one.subject for one in after.findings] == ["a.md", "b.md", "c.md"]
    changed = [was != now for was, now in zip(before.findings, after.findings, strict=True)]
    assert changed == [True, True, False]


def test_a_file_of_an_items_that_cannot_be_opened_is_listed_all_the_same(instance):
    """As a folder is, where a file in it has a name the item's frontmatter cannot hold."""
    photo = instance.root / "media/ab12cd/photo.pdf"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"%PDF")
    photo.chmod(0)
    for path in ("media/ab12cd/photo.pdf", "media/ab12cd"):
        assert jobs.unreadable_item(instance, {"path": path, "why": "closed"}).subject == path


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
