"""Tests for run/handover.py: what a list given to a session makes of what is owed now."""

import dataclasses
import datetime

import pytest

from dex_engine.run import handover, jobs, memory
from dex_engine.run.handover import TRIES, Reckoning, came_back, check_logged, reckon, work_done
from dex_engine.run.jobs import Job, JobKind, Missing, as_remembered
from dex_engine.run.memory import Handover, Memory, Tries

NOW = datetime.datetime(2026, 12, 22, 5, 41, tzinfo=datetime.UTC)


def job(
    kind: JobKind = JobKind.WRITE_UP, subject: str = "an-item", state: str = "1", **more
) -> Job:
    return Job(
        kind=kind,
        subject=subject,
        fingerprint=state,
        rows=({"name": subject},),
        missing=(Missing.DIGEST,),
        **more,
    )


def finding(subject: str) -> memory.Job:
    return memory.Job(kind="check", subject=subject, fingerprint=subject)


def check(*subjects: str, why: bool = True) -> Job:
    found = tuple(map(finding, subjects))
    return job(JobKind.CHECK, "health check", findings=(*([jobs.CHECK] if why else []), *found))


def given(*listed: Job, back: bool = True, **kept) -> Memory:
    remembered = tuple(one for each in listed for one in as_remembered(each))
    return Memory(handover=Handover(at=NOW, jobs=remembered, back=back), **kept)


def all_there_is(kept: Memory, *found: Job) -> Reckoning:
    """Reckon with ``found`` being everything owed."""
    return reckon(kept, found, settles=lambda _one: True)


def tried(one: Job, count: int) -> tuple[Tries, ...]:
    return tuple(Tries(job=each, count=count) for each in as_remembered(one))


class TestOneJob:
    def test_owed_no_longer_it_is_closed_and_off_the_list(self):
        made = all_there_is(given(job()))
        assert made.closed == as_remembered(job())
        assert made.owed == ()
        assert made.kept == Memory()

    def test_one_a_pass_cannot_tell_of_stays_on_its_list(self):
        kept = given(job(), job(JobKind.PARKED, "a-source"))
        made = reckon(kept, [], settles=lambda one: one.kind == JobKind.PARKED)
        assert [one.subject for one in made.closed] == ["a-source"]
        assert made.kept.handover is not None
        assert [one.subject for one in made.kept.handover.jobs] == ["an-item"]

    def test_still_owed_and_unchanged_it_counts_a_try_and_says_so(self):
        made = all_there_is(given(job()), job())
        assert made.kept.tries == tried(job(), 1)
        assert made.owed[0].rows[0].get("details") == [
            "handed out once before; still missing: a digest"
        ]

    def test_changed_it_starts_its_tries_again(self):
        made = all_there_is(given(job(), tries=tried(job(), 2)), job(state="2"))
        assert made.kept.tries == ()
        assert made.closed == ()
        assert made.owed[0].rows[0].get("details") == [
            "listed before, and changed since; still missing: a digest"
        ]

    def test_never_listed_it_says_nothing_of_before(self):
        [owed] = all_there_is(Memory(), job(JobKind.PARKED)).owed
        assert owed == job(JobKind.PARKED)

    def test_found_again_with_no_list_given_since_it_counts_nothing(self):
        kept = Memory(tries=tried(job(), 2))
        assert all_there_is(kept, job()).kept == kept

    def test_the_third_try_sets_it_aside_and_queues_it_to_be_filed(self):
        made = all_there_is(given(job(), tries=tried(job(), TRIES - 1)), job())
        assert made.owed == ()
        assert made.kept.set_aside == as_remembered(job())
        assert made.kept.tries == ()
        assert made.kept.unfiled == (memory.Unfinished(kind="write-up", missing=("a digest",)),)
        assert dict(made.set_aside) == {as_remembered(job())[0]: (Missing.DIGEST,)}

    def test_set_aside_it_is_named_and_not_listed_until_it_changes(self):
        kept = Memory(set_aside=as_remembered(job()))
        made = all_there_is(kept, job())
        assert (made.owed, made.kept) == ((), kept)
        assert made.set_aside
        made = all_there_is(kept, job(state="2"))
        assert len(made.owed) == 1
        assert made.kept.set_aside == ()

    def test_set_aside_it_stays_so_through_a_pass_that_cannot_tell_of_it(self):
        kept = Memory(set_aside=as_remembered(job()), left=(finding("a"),), tries=tried(job(), 1))
        assert reckon(kept, [], settles=lambda _one: False).kept == kept

    def test_several_of_a_kind_out_of_tries_are_filed_once(self):
        both = (job(subject="one"), job(subject="two"))
        kept = given(*both, tries=(*tried(both[0], 2), *tried(both[1], 2)))
        assert len(all_there_is(kept, *both).kept.unfiled) == 1


class TestOneThatStands:
    @pytest.fixture
    def stopping(self) -> Job:
        return job(JobKind.LEFTOVERS, "uncommitted files", stands=True)

    def test_it_is_listed_however_often_and_filed_only_at_the_third(self, stopping):
        kept = Memory()
        filed = []
        for _ in range(5):
            kept = dataclasses.replace(
                kept, handover=Handover(at=NOW, jobs=as_remembered(stopping), back=True), unfiled=()
            )
            made = all_there_is(kept, stopping)
            assert len(made.owed) == 1
            kept = made.kept
            filed.append(len(kept.unfiled))
        assert filed == [0, 0, 1, 0, 0]
        assert kept.set_aside == ()

    def test_a_session_just_back_from_its_third_try_has_nothing_to_gain(self, stopping):
        kept = given(stopping, tries=tried(stopping, 2))
        assert all_there_is(kept, stopping).spent
        assert not all_there_is(given(stopping), stopping).spent
        never_back = dataclasses.replace(kept, handover=given(stopping, back=False).handover)
        assert not all_there_is(never_back, stopping).spent

    def test_what_was_tried_over_a_list_of_more_is_not_spent(self, stopping):
        kept = given(stopping, tries=tried(stopping, 2))
        assert not all_there_is(kept, stopping, job()).spent

    def test_a_directive_is_never_counted_and_is_spent_at_once(self):
        directive = job(JobKind.DIRECTIVE, "3", stands=True)
        made = all_there_is(given(directive), directive)
        assert (made.kept, made.spent) == (Memory(), True)
        assert made.owed[0].rows[0].get("details") == [
            "given to a session before; still missing: a digest"
        ]


class TestWhatMayBeLeft:
    def test_a_parked_source_still_there_was_looked_at_and_left(self):
        parked = job(JobKind.PARKED)
        made = all_there_is(given(parked), parked)
        assert (made.owed, made.left) == ((), as_remembered(parked))
        assert made.kept == Memory(left=as_remembered(parked))
        assert len(all_there_is(made.kept, job(JobKind.PARKED, state="2")).owed) == 1

    def test_not_by_a_session_that_never_came_back(self):
        parked = job(JobKind.PARKED)
        made = all_there_is(given(parked, back=False), parked)
        assert made.kept.left == ()
        assert made.kept.tries == tried(parked, 1)
        assert [one.at for one in made.unanswered] == [NOW]

    def test_a_check_leaves_what_it_failed_on_and_is_itself_still_to_be_logged(self):
        made = all_there_is(given(check("a", "b")), check("b"))
        assert made.closed == (finding("a"),)
        assert made.kept.left == (finding("b"),)
        assert [job.findings for job in made.owed] == [(jobs.CHECK,)]

    def test_one_logged_and_never_come_back_from_leaves_what_it_failed_on(self):
        kept = check_logged(given(check("a"), job(), back=False), back=False)
        assert kept.left == (finding("a"),)
        assert kept.handover == given(job(), back=False).handover

    def test_one_logged_and_come_back_from_has_what_it_failed_on_checked(self):
        kept = check_logged(given(check("a")), back=True)
        assert kept.left == ()
        assert kept.handover == Handover(at=NOW, jobs=(finding("a"),), back=True)

    def test_what_a_session_just_back_was_given_is_nothing_new(self):
        found = [finding("a"), finding("b")]
        assert handover.not_looked_at(given(check("a")), found) == (finding("b"),)
        assert handover.not_looked_at(given(check("a"), back=False), found) == tuple(found)
        assert handover.not_looked_at(Memory(set_aside=(finding("b"),)), found) == (finding("a"),)


class TestSeveralLists:
    def test_each_with_the_same_job_on_it_counts(self):
        """A pass that stopped early could not check the first, and gave out a second."""
        kept = dataclasses.replace(
            given(job()), carried=(Handover(at=NOW, jobs=as_remembered(job())),)
        )
        made = all_there_is(kept, job())
        assert made.kept.tries == tried(job(), 2)
        assert (made.kept.handover, made.kept.carried) == (None, ())

    def test_only_the_last_is_come_back_from(self):
        first = Handover(at=NOW, jobs=as_remembered(job()))
        kept, closed = came_back(
            dataclasses.replace(
                given(jobs.anomaly("two items share an id"), job(), back=False),
                carried=(first,),
                anomalies=("two items share an id", "another"),
            )
        )
        assert [one.subject for one in closed] == ["two items share an id"]
        assert kept.anomalies == ("another",)
        assert kept.carried == (first,)
        assert kept.handover == Handover(at=NOW, jobs=as_remembered(job()), back=True)

    def test_with_none_open_nothing_is_closed(self):
        assert came_back(Memory()) == (Memory(), ())


class TestTheCommitOfASessionsWork:
    @staticmethod
    def said(*listed: Job, **directives: str) -> tuple[str, tuple[str, ...]]:
        remembered = [one for each in listed for one in as_remembered(each)]
        return work_done(remembered, {key[1:]: said for key, said in directives.items()})

    def test_it_counts_each_kind_and_names_what_it_was_given(self):
        assert self.said(
            job(subject="one"), job(subject="two"), job(JobKind.PARKED, "https://example.test/a")
        ) == ("run: write up 2 items, judge 1 source", ("one", "two", "https://example.test/a"))

    def test_a_directive_is_worded_by_its_intent(self):
        assert self.said(job(JobKind.DIRECTIVE, "3"), _3="3: rehome the scope") == (
            "directive 3: rehome the scope",
            (),
        )
        assert self.said(job(JobKind.DIRECTIVE, "4"))[0] == "directive 4"

    def test_a_health_check_alone_is_its_repairs(self):
        assert self.said(check("a")) == ("health check: repairs", ())
        assert self.said(check("a"), job(JobKind.PARKED))[0] == (
            "run: judge 1 source, repair what the health check found"
        )

    @pytest.mark.parametrize("kind", [JobKind.LEFTOVERS, JobKind.BRANCH])
    def test_what_an_earlier_run_left_is_recovered(self, kind):
        assert self.said(job(kind), job()) == ("recovered: files left by an earlier run", ())

    def test_with_nothing_given_it_is_what_a_session_left(self):
        assert self.said() == ("run: the work a session left", ())

    @pytest.mark.parametrize("kind", list(JobKind))
    def test_every_kind_has_words_for_it(self, kind):
        assert self.said(job(kind))[0] != "run: the work a session left"
