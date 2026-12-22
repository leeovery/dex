"""Tests for `dex run --done`: whole passes of a session back from its list, over real git."""

import dataclasses
import datetime
import json
from subprocess import CalledProcessError

import pytest

from dex_engine import enrich
from dex_engine.directives import append_done
from dex_engine.directives import log_path as directives_log
from dex_engine.exclude import run_exclude
from dex_engine.migrations import AppliedMigration
from dex_engine.pipeline.issues import MEMORY_FILE
from dex_engine.pipeline.run import fetch_urls, mark
from dex_engine.pipeline.types import Content, MigrationReport, Refused, Skipped, Status
from dex_engine.run import memory
from dex_engine.run.git import Git
from dex_engine.run.jobs import JobKind, Missing
from dex_engine.run.lock import PassLock
from dex_engine.run.run_pass import PassResult, run_pass
from dex_engine.sync import write_pin
from tests.conftest import FakeDriver
from tests.directives.conftest import make_directive
from tests.pipeline.test_issues import FakeGh
from tests.run.conftest import (
    NOW,
    PAGE,
    PIN,
    QUIET,
    TODAY,
    VERSION,
    WALLED,
    YESTERDAY,
    Phone,
    World,
    kinds,
)
from tests.test_inbox import ASSET_URL, NAME, FakeGithub
from tests.test_sync import commit_for

CAPTURE = "Renewals slip when the invoice is late.\n"
TERMS = "https://example.test/terms"
WALL = "https://example.test/walled"
AGAIN = "then run `bin/dex run --done`.\n"


ISSUE = """\
Session-observed report from a dex instance. Structured mechanics
only: each field was refused, not scrubbed, on any detected leak,
and the reporter's fuller note never leaves the instance.

- engine: 0.3.0
- verb: run
- date: 2026-12-22
- expected: a session finishes a job within three handovers
- observed: a job of the kind 'write-up' was handed out three times, unfinished
- fingerprint: fp-c8d1adc48cbb

steps:
1. each handover ended with the job still owed and nothing about it changed
2. still missing after the third: a harvest pass, a digest, a place in the taxonomy, a wiki pass"""


def section(report: str, heading: str) -> str:
    """What a report says under a heading, to the next one."""
    _, found, after = report.partition(f"### {heading}")
    assert found, f"no {heading!r} in {report}"
    return after.split("\n### ", 1)[0].split("\n**Next**", 1)[0]


def did(result: PassResult) -> str:
    return section(result.report, "What the pass did")


def subjects(result: PassResult) -> list[str]:
    return [job.subject for job in result.jobs]


def issues_filed(dex: World) -> list[list[str]]:
    return dex.gh.of("create")


@pytest.fixture
def written(dex: World) -> tuple[World, str]:
    """The instance with a note taken in, and given to a session to write up."""
    dex.capture(CAPTURE)
    [item] = subjects(dex.run())
    return dex, item


@pytest.fixture
def page(dex: World) -> tuple[World, str]:
    """The instance with a page fetched, and given to a session to write up."""
    dex.capture("https://example.test/pricing\n")
    [item] = subjects(dex.run())
    return dex, item


def follow(dex: World, item: str) -> None:
    """Fetch a link the item's page led its session to."""
    fetch_urls(dex.seams().context(), item, [TERMS])


def define(dex: World, topic: str) -> None:
    """Give the taxonomy a topic, as a session does."""
    payload = dex.instance.cache_dir / "placement.json"
    payload.write_text(json.dumps({"topics": [{"name": topic, "description": "A topic."}]}))
    enrich.main(["place", "--file", str(payload)])


class TestAWriteUp:
    def test_one_done_whole_is_committed_pushed_and_closed(self, written):
        dex, item = written
        dex.write_up(item)
        result = dex.done()
        assert dex.git("log", "-1", "--format=%B") == f"run: write up 1 item\n\n- {item}"
        assert dex.pushed()
        assert dex.dirty == ""
        assert (result.jobs, result.exit_code) == ((), 0)
        assert f"- closed 1 write-up: `{item}`\n" in did(result)
        assert "- committed the session's work as `run: write up 1 item`\n" in did(result)
        assert result.report.endswith("\nNothing left to do.\n")
        assert dex.kept.handover is None
        assert dex.run().report == QUIET

    @pytest.mark.parametrize(
        "missing", [Missing.HARVEST, Missing.DIGEST, Missing.PLACE, Missing.WIKI]
    )
    def test_one_with_a_step_left_out_comes_back_saying_which(self, page, missing):
        dex, item = page
        dex.write_up(item, without=missing)
        result = dex.done()
        assert subjects(result) == [item]
        assert f"; still missing: {missing}\n" in result.report
        assert result.report.endswith(AGAIN)
        assert dex.pushed()

    def test_a_step_done_since_is_progress_and_no_try(self, written):
        dex, item = written
        for _ in range(2):
            dex.done()
        assert [one.count for one in dex.kept.tries] == [2]
        dex.write_up(item, without=Missing.PLACE)
        report = dex.done().report
        assert "listed before, and changed since; still missing: a place in the taxonomy" in report
        assert dex.kept.tries == ()

    @pytest.mark.parametrize("closed_first", [True, False])
    def test_one_whose_sources_changed_owes_a_digest_and_a_wiki_pass_again(self, dex, closed_first):
        """The records of the first write-up are there, and are of what it was then."""
        dex.now -= datetime.timedelta(days=1)
        dex.capture("https://example.test/pricing\n")
        [item] = subjects(dex.run())
        dex.write_up(item)
        if closed_first:
            assert dex.done().jobs == ()
        dex.next_day()
        follow(dex, item)
        [job] = dex.done().jobs
        assert (job.subject, job.missing) == (item, (Missing.DIGEST, Missing.WIKI))
        dex.write_up(item)
        assert dex.done().jobs == ()

    def test_one_excluded_instead_is_closed(self, written):
        dex, item = written
        run_exclude(dex.instance, [{"id": item, "reason": "yields nothing"}], today=dex.today)
        result = dex.done()
        assert result.jobs == ()
        assert f"- closed 1 write-up: `{item}`" in did(result)
        assert dex.dirty == ""
        assert dex.pushed()

    def test_one_that_waits_on_a_link_its_session_followed_is_not_called_closed(self, page):
        dex, item = page
        dex.driver = FakeDriver(fetch_fn=lambda _unit: Refused(evidence="busy"))
        follow(dex, item)
        dex.write_up(item)
        result = dex.done()
        assert result.jobs == ()
        assert "closed" not in result.report
        assert "1 source waits on the engine's own retries" in result.report
        # The link comes, and the item is to be written up from it too.
        dex.driver = FakeDriver()
        mark(dex.seams().context(), TERMS, Status.QUEUED)
        dex.commit("asked for again")
        [job] = dex.run().jobs
        assert (job.subject, job.missing) == (item, (Missing.DIGEST, Missing.WIKI))

    def test_an_item_another_run_listed_later_is_not_held_to_this_list(self, dex):
        """One written up before runs kept a list has no record of its later steps."""
        dex.capture(CAPTURE)
        [item] = subjects(dex.run())
        dex.write_up(item, without=Missing.WIKI)
        dex.commit("write-up")
        (dex.instance.cache_dir / memory.MEMORY_FILE).unlink()
        assert dex.run().report == QUIET


class TestThreeTries:
    @staticmethod
    def third(dex: World) -> PassResult:
        """The pass of a session that came back a third time with nothing done."""
        for _ in range(2):
            assert issues_filed(dex) == []
            assert len(dex.done().jobs) == 1
        return dex.done()

    def test_the_third_sets_it_aside_and_files_it_once(self, written):
        dex, item = written
        result = self.third(dex)
        assert result.jobs == ()
        assert (
            f"- write-up `{item}`, still missing: a digest, a place in the taxonomy, a wiki pass\n"
        ) in section(result.report, "Set aside after three tries")
        assert "- write-up: filed engine issue #7" in did(result)
        assert dex.subjects(1) == ["run: record the jobs no session could finish"]
        assert dex.files_in() == {f"state/{MEMORY_FILE}": "A"}
        assert dex.pushed()
        for _ in range(4):
            assert dex.run().report == (
                f"Nothing left to do; set aside after three tries: write-up `{item}`.\n"
            )
        assert len(issues_filed(dex)) == 1

    def test_each_time_before_that_says_how_often_it_was_handed_out(self, written):
        dex, _ = written
        for said in ("once", "twice"):
            assert f"handed out {said} before; still missing: a digest, " in dex.done().report

    def test_a_new_source_landing_brings_it_back(self, page):
        dex, item = page
        self.third(dex)
        follow(dex, item)
        dex.commit("a source")
        assert subjects(dex.run()) == [item]
        assert dex.kept.set_aside == ()
        assert dex.kept.tries == ()

    def test_what_is_filed_holds_nothing_of_the_instances(self, dex):
        """The item's title, its address and its text are all private, and none is told."""
        dex.driver = FakeDriver(
            fetch_fn=lambda _unit: Content(
                meta={"title": "Sarah Collins salary review"},
                body="James Carter asked for a rise. " * 30,
            )
        )
        dex.capture("https://intranet.example.test/people/sarah-collins\n")
        assert len(dex.run().jobs) == 1
        self.third(dex)
        [created] = issues_filed(dex)
        [searched] = dex.gh.of("list")
        assert searched[searched.index("--search") + 1] == "fp-c8d1adc48cbb in:title"
        assert created[created.index("--title") + 1] == (
            "[observed] run: expected a session finishes a job within three handovers; observed "
            "a job of the kind 'write-up' was handed out three times, unfinished fp-c8d1adc48cbb"
        )
        assert created[created.index("--body") + 1] == ISSUE

    def test_a_kind_already_filed_is_not_filed_again_for_another_item(self, written):
        dex, _ = written
        self.third(dex)
        dex.capture("Invoices go out on Fridays.\n", "20261222-060000.md")
        dex.run()
        for _ in range(3):
            dex.done()
        assert len(dex.kept.set_aside) == 2
        assert len(issues_filed(dex)) == 1

    def test_one_that_could_not_be_filed_is_by_a_later_run(self, written):
        class SignedOut(FakeGh):
            def __call__(self, args):
                self.calls.append(args)
                raise OSError("gh is not signed in")

        dex, _ = written
        gh, dex.gh = dex.gh, SignedOut()
        result = self.third(dex)
        assert "gh is not signed in" in section(result.report, "What went wrong")
        assert dex.dirty == ""
        assert "What went wrong" not in dex.run().report
        dex.gh = gh
        assert "- write-up: filed engine issue #7" in did(dex.run())
        assert dex.kept.unfiled == ()
        assert dex.pushed()

    def test_an_owner_who_reports_nothing_has_nothing_filed(self, dex):
        dex.write("state/config.json", '{"report_issues": false}\n')
        dex.capture(CAPTURE)
        dex.run()
        for _ in range(3):
            result = dex.done()
        assert result.jobs == ()
        assert dex.gh.calls == []
        assert dex.kept.unfiled == ()
        assert dex.dirty == ""


class TestParked:
    LEFT = "Nothing left to do; 1 parked source looked at and left.\n"

    @pytest.fixture
    def parked(self, dex: World) -> World:
        dex.driver = FakeDriver(fetch_fn=lambda _unit: WALLED)
        dex.capture(f"{WALL}\n")
        assert kinds(dex.run()) == [JobKind.PARKED]
        return dex

    def test_one_left_is_off_every_list_until_its_reason_changes(self, parked):
        result = parked.done()
        assert result.jobs == ()
        assert "1 parked source looked at and left" in result.report
        for _ in range(3):
            assert parked.run().report == self.LEFT
        mark(parked.seams().context(), WALL, Status.MANUAL, reason="a page with no words on it")
        parked.commit("healed")
        assert subjects(parked.run()) == [WALL]

    def test_one_a_session_closed_is_closed(self, parked):
        mark(parked.seams().context(), WALL, Status.SKIPPED, reason="not worth it")
        result = parked.done()
        assert f"- closed 1 parked source: `{WALL}`" in did(result)

    def test_one_nobody_came_back_from_is_not_left(self, parked):
        parked.next_day()
        assert subjects(parked.run()) == [WALL]

    def test_a_first_pass_takes_what_stood_before_it_as_left(self, parked):
        (parked.instance.cache_dir / memory.MEMORY_FILE).unlink()
        parked.next_day()
        assert parked.run().report == self.LEFT
        parked.capture("https://example.test/another\n")
        assert subjects(parked.run()) == ["https://example.test/another"]

    def test_and_what_was_parked_that_day_as_new(self, parked):
        (parked.instance.cache_dir / memory.MEMORY_FILE).unlink()
        assert subjects(parked.run()) == [WALL]


class TestTheHealthCheck:
    """Two pages each cite an item that is gone, on a day the check is due."""

    FIRST = "wiki/topics/invoices.md"
    SECOND = "wiki/topics/renewals.md"

    @staticmethod
    def page(topic: str, words: str) -> str:
        return f"---\ntopic: {topic}\n---\n\n{words}\n"

    @pytest.fixture
    def failing(self, dex: World) -> World:
        before = TODAY - datetime.timedelta(days=8)
        dex.write("wiki/log.md", f"# Ops log\n\n## [{before}] lint | nothing to repair\n")
        dex.write("state/taxonomy.json", '{"topics": {}, "entities": {}}\n')
        dex.write(self.FIRST, self.page("invoices", "See `2026-12-20-gone-ab12cd`."))
        dex.write(self.SECOND, self.page("renewals", "See `2026-12-19-lost-cd34ef`."))
        dex.commit("two pages citing what is not there")
        assert kinds(dex.run()) == [JobKind.CHECK]
        return dex

    def repair_one(self, dex: World, *, log: bool = True) -> None:
        dex.write(self.FIRST, self.page("invoices", "Nothing cited."))
        if log:
            dex.write("wiki/log.md", f"# Ops log\n\n## [{TODAY}] lint | 1 repaired\n")

    def test_a_failure_repaired_is_closed_and_one_left_is_left(self, failing):
        self.repair_one(failing)
        result = failing.done()
        assert failing.subjects(1) == ["health check: repairs"]
        assert result.jobs == ()
        assert "- closed 1 health check finding: `" in did(result)
        assert "2026-12-20-gone-ab12cd" in did(result)
        assert "2026-12-19-lost-cd34ef" not in result.report
        assert "1 health check finding looked at and left" in result.report
        for _ in range(2):
            assert failing.run().report == QUIET

    def test_one_left_is_no_reason_for_the_next_check_and_a_new_one_is(self, failing):
        self.repair_one(failing)
        failing.done()
        failing.next_day(7)
        result = failing.run()
        assert result.jobs == ()
        assert "- ran the health check: nothing else failing, and nothing new to judge" in (
            result.report
        )
        failing.write(self.FIRST, self.page("invoices", "See `2026-12-18-new-ef56ab`."))
        failing.commit("another citation")
        failing.next_day(7)
        report = failing.run().report
        assert "\u21b3 1 failure\n" in report
        [left] = [line for line in report.splitlines() if "looked at before and left" in line]
        assert "2026-12-19-lost-cd34ef" in left

    def test_a_session_that_logged_it_and_never_came_back_left_what_it_left(self, failing):
        self.repair_one(failing)
        failing.commit("repairs")
        result = failing.run()
        assert result.jobs == ()
        assert failing.kept.check_handed is None

    def test_one_never_logged_is_given_out_three_times_and_then_left_for_a_week(self, dex):
        """It is listed for being asked for, so nothing but a line in the log answers it."""
        assert kinds(dex.run(asked_to_check=True)) == [JobKind.CHECK]
        for _ in range(2):
            result = dex.done()
            assert kinds(result) == [JobKind.CHECK]
            assert "still missing: a health check logged by a session" in result.report
        result = dex.done()
        assert result.jobs == ()
        assert (
            "- the health check was handed out three times and never logged, so it is next due in "
            "seven days\n"
        ) in did(result)
        [created] = issues_filed(dex)
        assert "the kind 'health check' was" in created[created.index("--title") + 1]
        dex.next_day()
        assert dex.run().report == QUIET
        dex.next_day(7)
        assert "Checking the instance's health" in (dex.run(), dex.said)[1]

    def test_a_fault_new_at_the_third_try_is_still_listed(self, dex):
        dex.write("state/taxonomy.json", '{"topics": {}, "entities": {}}\n')
        dex.commit("a taxonomy")
        dex.run(asked_to_check=True)
        for _ in range(2):
            dex.done()
        dex.write(self.FIRST, self.page("invoices", "See `2026-12-18-new-ef56ab`."))
        result = dex.done()
        assert kinds(result) == [JobKind.CHECK]
        assert "2026-12-18-new-ef56ab" in result.report
        assert dex.done().jobs == ()
        assert dex.kept.check_handed is None
        assert dex.kept.set_aside == ()


class TestAConflict:
    OTHER = "wiki/topics/invoices.md"

    @staticmethod
    def conflicting(dex: World, phone: Phone, *paths: str, theirs: str = "Theirs.\n") -> PassResult:
        for path in paths:
            phone.push(path, theirs)
            dex.write(path, "Ours.\n")
        dex.commit("ours", push=False)
        result = dex.run()
        assert kinds(result) == [JobKind.CONFLICT]
        return result

    def test_one_resolved_is_merged_pushed_and_closed(self, dex, phone):
        self.conflicting(dex, phone, PAGE)
        dex.write(PAGE, "Both.\n")
        result = dex.done()
        assert (result.jobs, result.exit_code) == ((), 0)
        assert f"- closed 1 file in conflict: `{PAGE}`\n" in did(result)
        assert dex.git("log", "-1", "--format=%B") == (
            f"merge: the pull's conflict settled\n\n- {PAGE}"
        )
        assert len(dex.git("log", "-1", "--format=%P").split()) == 2
        assert dex.pushed()
        assert dex.dirty == ""
        assert dex.run().report == QUIET

    def test_one_settled_by_deleting_the_file_is_merged(self, dex, phone):
        self.conflicting(dex, phone, PAGE)
        (dex.root / PAGE).unlink()
        assert dex.done().jobs == ()
        assert dex.pushed()

    def test_one_a_session_staged_or_committed_itself_is_closed_too(self, dex, phone, own_git):
        self.conflicting(dex, phone, PAGE)
        dex.write(PAGE, "Both.\n")
        own_git(dex.root, "commit", "-q", "-a", "--no-edit")
        result = dex.done()
        assert result.jobs == ()
        assert f"- closed 1 file in conflict: `{PAGE}`" in did(result)

    @pytest.mark.parametrize("staged", [False, True])
    def test_one_half_resolved_names_the_file_still_in_conflict(self, dex, phone, own_git, staged):
        self.conflicting(dex, phone, PAGE, self.OTHER)
        dex.write(PAGE, "Both.\n")
        if staged:
            own_git(dex.root, "add", "-A")
        head = dex.head
        [job] = dex.done().jobs
        assert job.rows == (
            {"name": PAGE, "details": ["settled, and committed once the rest are"]},
            {"name": self.OTHER, "details": ["still holds conflict markers"]},
        )
        assert job.notes[-1] == (
            "handed out once before; still missing: a merge with no path left in conflict"
        )
        assert Git(dex.root).merging()
        assert dex.head == head
        dex.write(self.OTHER, "Both.\n")
        assert dex.done().jobs == ()
        assert dex.pushed()
        assert dex.dirty == ""
        assert (dex.root / PAGE).read_text() == "Both.\n"

    def test_one_resolved_in_a_page_that_quotes_a_conflict_is_merged(self, dex, phone):
        quote = "<<<<<<< HEAD\nleft\n=======\nright\n>>>>>>> main\n"
        self.conflicting(dex, phone, PAGE, theirs=f"How git words one:\n\n{quote}")
        dex.write(PAGE, f"Ours, and how git words one:\n\n{quote}")
        assert dex.done().jobs == ()
        assert dex.pushed()

    def test_one_in_the_taxonomy_is_settled_through_its_verb_before_a_directive(
        self, written, phone, monkeypatch, own_git
    ):
        """The conflict stops the pass first, and the verbs refuse while a directive waits."""
        dex, item = written
        dex.write_up(item)
        assert dex.done().jobs == ()
        payload = {"topics": {"renewals": {"items": []}}, "entities": {}}
        phone.push("state/taxonomy.json", json.dumps(payload))
        monkeypatch.setattr("dex_engine.directives.discover", lambda: dex.shipped)
        monkeypatch.chdir(dex.root)
        define(dex, "invoices")
        dex.commit("ours", push=False)
        dex.shipped = [make_directive(3)]
        assert JobKind.CONFLICT in kinds(dex.run())
        own_git(dex.root, "checkout", "--ours", "--", "state/taxonomy.json")
        define(dex, "renewals")
        assert kinds(dex.done()) == [JobKind.DIRECTIVE]
        assert dex.pushed()
        assert dex.dirty == ""
        assert json.loads((dex.root / "state/taxonomy.json").read_text())["topics"].keys() == {
            "invoices",
            "renewals",
            "uncategorized-shares",
        }

    def test_one_committed_with_its_markers_is_given_out_again(self, dex, phone, own_git):
        self.conflicting(dex, phone, PAGE)
        own_git(dex.root, "commit", "-q", "-a", "--no-edit")
        for again in (dex.done, dex.run):
            result = again()
            assert kinds(result) == [JobKind.CONFLICT]
            assert "the merge was committed with these still in conflict" in result.report
        assert not dex.pushed()
        dex.write(PAGE, "Both.\n")
        assert dex.done().jobs == ()
        assert dex.pushed()

    def test_one_a_session_backed_out_of_is_met_again_and_counts(self, dex, phone, own_git):
        self.conflicting(dex, phone, PAGE)
        own_git(dex.root, "merge", "--abort")
        result = dex.done()
        assert kinds(result) == [JobKind.CONFLICT]
        assert "closed" not in result.report
        assert [one.count for one in dex.kept.tries] == [1]

    def test_the_list_before_it_is_checked_once_it_is_settled(self, written, phone):
        """The session's work met the conflict on its way out, so nothing on its list was."""
        dex, item = written
        dex.write_up(item, without=Missing.PLACE)
        phone.push(PAGE, "Theirs.\n")
        dex.write(PAGE, "Ours.\n")
        result = dex.done()
        assert kinds(result) == [JobKind.CONFLICT]
        assert f"- write-up `{item}`\n" in section(result.report, "Not checked: ")
        assert dex.kept.tries == ()
        dex.write(PAGE, "Both.\n")
        [job] = dex.done().jobs
        assert (job.subject, job.missing) == (item, (Missing.PLACE,))

    def test_one_met_in_the_last_push_puts_off_the_list_that_pass_had_made(self, written, phone):
        """Nobody was given that list, so a pass that finds the jobs again counts no try."""
        dex, item = written
        dex.write_up(item, without=Missing.PLACE)
        dex.capture("https://example.test/pricing\n", "20261222-060000.md")

        def fetch(_unit):
            phone.push("lens.md", "Theirs.\n")
            dex.write("lens.md", "Ours.\n")
            dex.own_git(dex.root, "commit", "-q", "-m", "ours", "lens.md")
            return Content(meta={"title": "Pricing"}, body="What a renewal costs. " * 30)

        dex.driver = FakeDriver(fetch_fn=fetch)
        assert kinds(dex.done()) == [JobKind.CONFLICT]
        assert [job.kind for job in dex.kept.handover.jobs] == ["conflict"]
        dex.write("lens.md", "Both.\n")
        assert len(dex.done().jobs) == 2
        assert dex.kept.tries == ()


class TestASessionThatNeverCameBack:
    def test_the_next_days_pass_counts_a_try_and_says_when_the_list_was_given(self, written):
        dex, item = written
        dex.next_day()
        result = dex.run()
        assert subjects(result) == [item]
        assert (
            "- the list given at 2026-12-22 05:41 UTC never came back, which counts as a try at "
            "each job on it still owed\n"
        ) in did(result)
        assert "handed out once before; still missing: a digest, " in result.report
        assert [one.count for one in dex.kept.tries] == [1]

    def test_what_it_had_finished_is_closed_all_the_same(self, written):
        dex, item = written
        dex.write_up(item)
        dex.commit("a dead session's commit")
        result = dex.run()
        assert result.jobs == ()
        assert f"- closed 1 write-up: `{item}`" in did(result)

    def test_what_it_left_uncommitted_is_listed_then_committed_and_checked(self, written):
        dex, item = written
        dex.write_up(item)
        dex.next_day()
        found = dex.run()
        assert kinds(found) == [JobKind.LEFTOVERS]
        assert f"never came back: write-up {item}" in found.report
        result = dex.done()
        assert dex.subjects(1) == ["recovered: files left by an earlier run"]
        assert f"- closed 1 write-up: `{item}`" in did(result)
        assert "- the files left uncommitted were settled\n" in did(result)
        assert result.jobs == ()
        assert dex.kept == dataclasses.replace(dex.kept, handover=None, carried=(), tries=())

    def test_two_that_died_and_one_that_did_nothing_are_three(self, written):
        dex, _ = written
        dex.run()
        dex.run()
        assert dex.done().jobs == ()
        assert len(issues_filed(dex)) == 1

    def test_done_cut_short_is_no_second_try_and_what_it_took_in_counts(self, written, own_git):
        """The network goes as the session comes back, and the next day's pass finds its work."""
        dex, item = written
        origin = dex.git("remote", "get-url", "origin")
        dex.write_up(item, without=Missing.PLACE)
        own_git(dex.root, "remote", "set-url", "origin", str(dex.root.parent / "nowhere.git"))
        result = dex.done()
        assert result.exit_code == 1
        assert f"- write-up `{item}`\n" in section(result.report, "Not checked: ")
        assert dex.subjects(1) == ["run: write up 1 item"]
        own_git(dex.root, "remote", "set-url", "origin", origin)
        result = dex.run()
        assert subjects(result) == [item]
        assert "never came back" not in result.report
        assert dex.kept.tries == ()


class TestADirective:
    @pytest.fixture
    def pending(self, dex: World) -> World:
        dex.shipped = [make_directive(3, intent="repair the pages")]
        dex.capture(CAPTURE)
        assert kinds(dex.run()) == [JobKind.DIRECTIVE]
        return dex

    def test_one_done_is_committed_under_its_intent_and_the_pass_goes_on(self, pending):
        pending.write(PAGE, "A page repaired.\n")
        append_done(directives_log(pending.root), number=3, engine=VERSION, date=TODAY)
        result = pending.done()
        assert pending.subjects(2)[1] == "directive 3: repair the pages"
        assert kinds(result) == [JobKind.WRITE_UP]
        assert "- closed 1 directive: `3`\n" in did(result)
        assert result.report.endswith(AGAIN)

    def test_one_refused_ends_the_run_and_is_never_counted(self, pending):
        """Tried again in the same run it would go round for ever, whatever refused it."""
        for _ in range(4):
            result = pending.done()
            assert kinds(result) == [JobKind.DIRECTIVE]
            assert "given to a session before; still missing: a record that it was done" in (
                result.report
            )
            assert "End the run here, and say so in the closing report" in result.report
            assert "bin/dex run --done" not in result.report
        assert pending.kept.tries == ()
        assert pending.gh.calls == []
        again = pending.run()
        assert kinds(again) == [JobKind.DIRECTIVE]
        assert again.report.endswith(AGAIN)

    def test_what_one_refused_had_written_is_committed_as_not_finished(self, pending):
        pending.write(PAGE, "Half a page.\n")
        pending.done()
        assert pending.subjects(1) == ["directive 3, not finished: repair the pages"]
        assert pending.dirty == ""


class TestLeftovers:
    @pytest.fixture
    def left(self, dex: World) -> World:
        dex.write(PAGE, "Half a page.\n")
        assert kinds(dex.run()) == [JobKind.LEFTOVERS]
        return dex

    def test_those_a_session_leaves_for_done_are_committed_as_recovered(self, left):
        result = left.done()
        assert left.git("log", "-1", "--format=%B") == "recovered: files left by an earlier run"
        assert left.files_in() == {PAGE: "A"}
        assert result.jobs == ()
        assert left.pushed()

    def test_those_a_session_committed_itself_are_pushed_and_closed(self, left):
        left.commit("a page", push=False)
        result = left.done()
        assert left.subjects(1) == ["a page"]
        assert "- the files left uncommitted were settled\n" in did(result)
        assert left.pushed()

    def test_one_the_owners_own_rules_hide_is_committed_with_them(self, dex, own_git, tmp_path):
        (tmp_path / "excludes").write_text("*.zip\n")
        own_git(dex.root, "config", "--global", "core.excludesFile", str(tmp_path / "excludes"))
        dex.write("media/ab12cd/a.zip", "zip")
        assert kinds(dex.run()) == [JobKind.LEFTOVERS]
        assert dex.done().jobs == ()
        assert dex.files_in() == {"media/ab12cd/a.zip": "A"}

    def test_those_nobody_settles_are_filed_and_still_listed(self, left):
        for _ in range(2):
            assert kinds(left.run()) == [JobKind.LEFTOVERS]
        assert issues_filed(left) == []
        for _ in range(3):
            result = left.run()
            assert kinds(result) == [JobKind.LEFTOVERS]
            # Not even the record of what was filed is written over them.
            assert left.dirty == f"?? {PAGE}"
        [created] = issues_filed(left)
        assert "the kind 'uncommitted files' was" in created[created.index("--title") + 1]
        assert left.kept.set_aside == ()

    def test_those_that_change_between_are_another_try_each_time(self, left):
        for words in "abc":
            left.write(PAGE, f"{words}\n")
            left.run()
        assert left.kept.tries == ()


class TestTheCheckout:
    def test_a_merge_nobody_finished_is_finished_by_done(self, dex, phone, own_git):
        phone.push("lens.md", "Theirs.\n")
        dex.write("lens.md", "Ours.\n")
        dex.commit("ours", push=False)
        with pytest.raises(CalledProcessError):
            own_git(dex.root, "pull", "-q", "--no-rebase")
        assert kinds(dex.run()) == [JobKind.BRANCH]
        dex.write("lens.md", "Both.\n")
        result = dex.done()
        assert result.jobs == ()
        assert "- the checkout was put right\n" in did(result)
        assert dex.pushed()

    def test_done_on_another_branch_commits_and_finishes_nothing(self, written, own_git):
        dex, item = written
        dex.write_up(item)
        own_git(dex.root, "checkout", "-q", "-b", "tidying")
        head, dirty = dex.head, dex.dirty
        assert kinds(dex.done()) == [JobKind.BRANCH]
        assert (dex.head, dex.dirty) == (head, dirty)
        own_git(dex.root, "checkout", "-q", "main")
        result = dex.done()
        assert result.jobs == ()
        assert dex.subjects(1) == ["recovered: files left by an earlier run"]
        assert f"- closed 1 write-up: `{item}`" in did(result)


class TestWhatWillNotRead:
    @pytest.mark.parametrize(
        ("path", "text"),
        [
            ("state/passes.jsonl", "{torn\n"),
            ("state/taxonomy.json", "{torn"),
            ("state/digests/2026-12-20-a-call-ab12cd.md", "no frontmatter\n"),
            ("corpus/2026/2026-12-20-a-call-ab12cd.md", "no frontmatter\n"),
        ],
    )
    def test_nothing_is_committed_until_it_is_mended(self, written, path, text):
        dex, item = written
        dex.write_up(item)
        kept = (dex.root / path).read_text() if (dex.root / path).exists() else None
        dex.write(path, text)
        head = dex.head
        result = dex.done()
        [job] = result.jobs
        assert (job.kind, job.subject) == (JobKind.REPAIR, path)
        assert "nothing of the session's work is committed until it reads" in result.report
        assert dex.head == head
        if kept is None:
            (dex.root / path).unlink()
        else:
            dex.write(path, kept)
        result = dex.done()
        assert result.jobs == ()
        assert dex.git("log", "-1", "--format=%B") == (
            f"run: write up 1 item, repair 1 file\n\n- {item}\n- {path}"
        )
        assert f"- closed 1 write-up: `{item}`" in did(result)

    def test_one_nobody_mends_is_filed_and_still_listed(self, dex):
        dex.write("state/passes.jsonl", "{torn\n")
        dex.commit("a torn line")
        for _ in range(5):
            assert kinds(dex.done()) == [JobKind.REPAIR]
        assert len(issues_filed(dex)) == 1
        assert "End the run here" in dex.done().report

    def test_an_item_nobody_mends_is_set_aside(self, dex):
        path = "corpus/2026/2026-12-20-torn-ab12cd.md"
        dex.write(path, "no frontmatter\n")
        dex.commit("a torn item")
        assert kinds(dex.run()) == [JobKind.REPAIR]
        for _ in range(3):
            result = dex.done()
        assert result.jobs == ()
        assert f"- repair `{path}`, still missing: a file that reads\n" in result.report


class TestWhatAMigrationLeft:
    def test_done_closes_it_and_names_it_in_the_commit(self, dex):
        skipped = Skipped(what="state/passes.jsonl:4", why="names no item")
        report = MigrationReport(actions=[], skipped=[skipped], anomalies=[])
        dex.applied = [AppliedMigration(number=22, intent="tidy the ledger", report=report)]
        dex.capture(CAPTURE)
        said = "migration 22 skipped state/passes.jsonl:4: names no item"
        assert subjects(dex.run()) == [said]
        dex.applied = []
        dex.write("state/passes.jsonl", "{}\n")
        result = dex.done()
        assert kinds(result) == [JobKind.WRITE_UP]
        assert dex.git("log", "-1", "--format=%B", "HEAD~1") == (
            f"repair: what a migration left\n\n- {said}"
        )
        assert f"- closed 1 migration anomaly: `{said}`\n" in did(result)
        assert dex.kept.anomalies == ()

    def test_one_no_session_comes_back_from_is_set_aside_and_the_pass_goes_on(self, dex):
        """It stops every pass, so nothing would be taken in until it was closed."""
        memory.write(
            dex.instance.cache_dir,
            memory.Memory(begun=YESTERDAY, anomalies=("migration 22: two items share an id",)),
        )
        dex.capture(CAPTURE)
        for _ in range(3):
            assert kinds(dex.run()) == [JobKind.ANOMALY]
        result = dex.run()
        assert kinds(result) == [JobKind.WRITE_UP]
        assert "- migration anomaly `migration 22: two items share an id`" in result.report


class TestCaptures:
    def test_one_refused_is_settled_by_mending_or_by_its_going(self, dex):
        for name in ("20261222-040000.md", "20261222-050000.md"):
            dex.capture("---\nmedia: notes/a.pdf\n---\n", name)
        assert kinds(dex.run()) == [JobKind.CAPTURE] * 2
        (dex.root / "inbox/20261222-040000.md").unlink()
        dex.write("inbox/20261222-050000.md", CAPTURE)
        result = dex.done()
        assert kinds(result) == [JobKind.WRITE_UP]
        assert (
            "- closed 2 captures: `inbox/20261222-040000.md`, `inbox/20261222-050000.md`\n"
        ) in did(result)

    def test_one_nobody_settles_is_set_aside_and_named_every_time(self, dex):
        path = dex.capture("---\nmedia: notes/a.pdf\n---\n")
        dex.run()
        for _ in range(3):
            result = dex.done()
        assert result.jobs == ()
        assert f"- capture `{path}`, still missing: " in result.report
        assert dex.run().report == (
            f"Nothing left to do; set aside after three tries: capture `{path}`.\n"
        )


class TestAFileLfsWillNotTake:
    @pytest.fixture
    def unset(self, dex: World) -> World:
        """A clone git-lfs was never set up in, so git takes a file in whole."""
        dex.github = FakeGithub(lfs_ok=False)
        dex.capture(f"---\nasset: {ASSET_URL}\nname: {NAME}\n---\n\nThe signed renewal.\n")
        return dex

    def test_it_is_a_job_saying_what_to_run_and_done_brings_the_file_in(self, unset, tmp_path):
        (tmp_path / "bin/git-lfs").write_text("#!/bin/sh\necho git-lfs/3.7.0\n")
        (tmp_path / "bin/git-lfs").chmod(0o755)
        result = unset.run()
        assert [(job.kind, job.subject) for job in result.jobs] == [(JobKind.REPAIR, "git-lfs")]
        assert (
            "- **git-lfs**\n  ↳ run `git lfs install --local` at the instance's root\n"
            "  ↳ 1 staged file waiting on the inbox release"
        ) in result.report
        assert "What went wrong" not in result.report
        assert unset.dirty == ""
        unset.github = FakeGithub()
        result = unset.done()
        assert "- closed 1 repair: `git-lfs`\n" in did(result)
        assert "- brought in 1 staged file\n" in did(result)
        assert JobKind.WRITE_UP in kinds(result)

    def test_on_a_machine_without_git_lfs_it_says_so(self, unset):
        assert "↳ git-lfs is not on this machine: install it, then run " in unset.run().report

    def test_one_nobody_sets_up_is_set_aside_and_the_file_still_waits(self, unset):
        unset.run()
        for _ in range(3):
            result = unset.done()
        assert result.jobs == ()
        assert unset.run().report == (
            "Nothing left to do; set aside after three tries: repair `git-lfs`.\n"
        )
        assert unset.github.deleted == []


class TestDoneWithNothingToAnswerFor:
    def test_with_no_list_open_it_takes_what_is_there_as_the_sessions(self, dex):
        dex.write(PAGE, "A page.\n")
        result = dex.done()
        assert result.jobs == ()
        assert (
            "- no list was open, so what is in the tree is taken for this session's work\n"
            "- committed the session's work as `run: the work a session left`\n"
        ) in did(result)
        assert dex.pushed()

    def test_twice_is_an_ordinary_pass_the_second_time(self, written):
        dex, item = written
        dex.write_up(item)
        dex.done()
        head = dex.head
        result = dex.done()
        assert (result.jobs, result.exit_code) == ((), 0)
        assert did(result).count("\n- ") == 1
        assert "\n- no list was open, so what is in the tree is taken " in did(result)
        assert dex.head == head

    def test_a_list_worked_with_nothing_to_commit_makes_no_commit(self, written):
        dex, _ = written
        head = dex.head
        dex.done()
        assert dex.head == head


class TestAPushRefusedDuringDone:
    def test_the_work_is_committed_closed_and_said_to_be_here_alone(self, written):
        dex, item = written
        hook = dex.root.parent / "origin.git" / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\necho 'storage is over its quota' >&2\nexit 1\n")
        hook.chmod(0o755)
        dex.write_up(item)
        result = dex.done()
        assert (result.jobs, result.exit_code) == ((), 1)
        assert f"- closed 1 write-up: `{item}`" in did(result)
        assert "so 1 commit is" in section(result.report, "What went wrong")
        hook.chmod(0o644)
        assert "- pushed 1 commit" in did(dex.run())
        assert dex.pushed()


class TestWhileAnotherPassWorks:
    def test_done_says_to_come_back_and_remembers_nothing(self, written):
        dex, item = written
        dex.write_up(item)
        kept = (dex.instance.cache_dir / memory.MEMORY_FILE).read_bytes()
        with PassLock.take(dex.root, now=NOW, doing="Fetching sources"):
            result = dex.done()
        assert result.report.endswith(
            "so this one did nothing. Run `bin/dex run --done` again once it has finished.\n"
        )
        assert (dex.instance.cache_dir / memory.MEMORY_FILE).read_bytes() == kept
        assert dex.done().jobs == ()


class TestANewReleaseDuringDone:
    def test_what_it_took_in_is_checked_by_the_pass_that_resumes(self, written):
        dex, item = written
        dex.write_up(item)
        dex.tag = "v0.4.0"
        assert run_pass(dex.instance, dex.seams(), back=True) is None
        assert dex.subjects(1) == ["run: write up 1 item"]
        dex.tag = PIN
        write_pin(dex.root, PIN, commit_for(PIN))
        result = dex.run()
        assert result.jobs == ()
        assert f"- closed 1 write-up: `{item}`" in did(result)
        assert "never came back" not in result.report


class TestTheMemory:
    def test_a_list_that_cannot_be_kept_is_still_given_out(self, dex, monkeypatch):
        """The disk fills as the pass ends: it says so, and the jobs are printed all the same."""
        write = memory.write

        def full(cache, kept):
            if kept.handover is not None:
                raise OSError("no space left on device")
            write(cache, kept)

        monkeypatch.setattr(memory, "write", full)
        dex.capture(CAPTURE)
        result = dex.run()
        assert (kinds(result), result.exit_code) == ([JobKind.WRITE_UP], 1)
        assert "- this list could not be remembered: no space left on device" in result.report

    def test_one_lost_between_lists_and_done_lists_what_is_owed_again(self, written):
        dex, item = written
        (dex.instance.cache_dir / memory.MEMORY_FILE).unlink()
        dex.write_up(item, without=Missing.DIGEST)
        assert subjects(dex.done()) == [item]
