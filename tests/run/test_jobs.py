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
from tests.directives.conftest import make_directive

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


class TestEveryKind:
    @staticmethod
    def stopping(instance: Instance) -> list[jobs.Job]:
        changes = {"lens.md": Change(path="lens.md", state=PathState.MODIFIED, changed_at=NOW)}
        torn = Unreadable(path="state/passes.jsonl", faults=("line 1: torn",))
        hook = instance.root / "pre-push"
        return [
            jobs.astray(instance, ["off main"], changes, hidden=(), given=(), now=NOW),
            jobs.leftovers(instance, changes, hidden=(), pending=[], given=(), now=NOW),
            jobs.conflict(instance, {"a.md": None}),
            jobs.unfit_for_lfs("no", settings="", hook=hook),
            jobs.unreadable_state(instance, torn),
            jobs.directive(make_directive(1)),
        ]

    def test_one_the_run_ends_at_is_never_set_aside(self, instance):
        found = self.stopping(instance)
        assert all(job.stands for job in found)
        assert [job.missing for job in found] == [
            (Missing.BRANCH,),
            (Missing.COMMIT,),
            (Missing.MERGE,),
            (Missing.LFS,),
            (Missing.READABLE,),
            (Missing.DIRECTIVE,),
        ]

    def test_any_other_may_be(self, instance):
        scan = unit("file:media/a.pdf", status=Status.WAITING, need=Need.OCR, cognitive=True)
        found = [
            jobs.anomaly("two items share an id"),
            jobs.refused_capture(instance, "inbox/a.md", "it will not read"),
            jobs.unreadable_item(instance, {"path": "corpus/2026/a.md", "why": "no fence"}),
            *jobs.parked([unit(), scan]),
            *jobs.undescribed([{"item": ITEM, "binaries": 3, "described": 0}]),
            jobs.health_check(TestHealthCheck.outcome(), why="asked for"),
        ]
        assert not any(job.stands for job in found)
        assert [job.missing for job in found] == [
            (Missing.MIGRATION,),
            (Missing.CAPTURE,),
            (Missing.READABLE,),
            (Missing.JUDGMENT,),
            (Missing.READING,),
            (Missing.DESCRIPTION,),
            (Missing.LINT,),
        ]


class TestWhenItIsAnotherJob:
    """Whatever a session could have changed of it makes it one, as does a new fault."""

    def test_a_source_to_read(self):
        def fingerprint(need: Need = Need.OCR, reason: str = "a scan") -> str:
            row = unit(status=Status.WAITING, reason=reason, need=need, cognitive=True)
            [job] = jobs.parked([row])
            assert job.kind is JobKind.READ
            return job.fingerprint

        assert fingerprint() == fingerprint()
        assert len({fingerprint(), fingerprint(need=Need.EXTRACT), fingerprint(reason="b")}) == 3

    def test_media_to_describe(self):
        found = jobs.undescribed(
            [{"item": ITEM, "binaries": held, "described": 1} for held in (2, 2, 3)]
        )
        first, same, more = (job.fingerprint for job in found)
        assert first == same != more

    def test_what_a_check_found_failing(self):
        def found(kind: LintFault, text: str) -> memory.Job:
            [one] = jobs.failures(
                LintOutcome(report="", exit_code=1, failures=(LintFailure(kind=kind, text=text),))
            )
            return one

        first = found(LintFault.BROKEN_LINK, "a").fingerprint
        assert first == found(LintFault.BROKEN_LINK, "a").fingerprint
        assert first != found(LintFault.BROKEN_LINK, "b").fingerprint

    def test_a_capture_and_an_item_that_will_not_read(self, instance):
        path = "inbox/a.md"
        (instance.root / "inbox").mkdir()

        def fingerprints(why: str) -> list[str]:
            item = jobs.unreadable_item(instance, {"path": path, "why": why})
            return [jobs.refused_capture(instance, path, why).fingerprint, item.fingerprint]

        seen = [fingerprints("torn")]
        (instance.root / path).write_text("x")
        seen += [fingerprints("torn"), fingerprints("empty")]
        assert all(len(set(each)) == 3 for each in zip(*seen, strict=True))

    def test_a_checkout_astray(self, instance):
        def fingerprint(wrong: str) -> str:
            changes = {"a.md": Change(path="a.md", state=PathState.MODIFIED, changed_at=NOW)}
            job = jobs.astray(instance, [wrong], changes, hidden=(), given=(), now=NOW)
            return job.fingerprint

        before = fingerprint("off main")
        assert before != fingerprint("no branch")
        (instance.root / "a.md").write_text("x")
        assert before != fingerprint("off main") == fingerprint("off main")

    def test_a_clone_git_lfs_is_not_set_up_in(self, instance):
        hook = instance.root / "pre-push"

        def fingerprint(said: str = "no", settings: str = "") -> str:
            return jobs.unfit_for_lfs(said, settings=settings, hook=hook).fingerprint

        before = fingerprint()
        assert before == fingerprint(said="worded otherwise")
        assert before != fingerprint(settings="filter.lfs.required true")
        hook.write_text("#!/bin/sh\n")
        assert before != fingerprint()

    def test_a_directive(self):
        [one, two] = (jobs.directive(make_directive(n)).fingerprint for n in (1, 2))
        assert one != two
