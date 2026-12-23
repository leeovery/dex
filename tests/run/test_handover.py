"""Tests for run/handover.py: what a list given to a session makes of what is owed now."""

import dataclasses
import datetime

import pytest

from dex_engine.run import handover, jobs, memory
from dex_engine.run.handover import (
    TRIES,
    Reckoning,
    Tally,
    at_release,
    came_back,
    check_logged,
    count_tries,
    looked_at,
    reckon,
    work_done,
)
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


def all_there_is(kept: Memory, *found: Job) -> tuple[Reckoning, Tally]:
    """A pass that finds everything owed in one step, and reaches its end."""
    made = reckon(kept, found, settles=lambda _one: True)
    return made, count_tries(made.kept, made.owed, [made])


def listed(kept: Memory, *found: Job) -> list[list[str]]:
    """What the first row of each job still listed says, in a pass that finds all there is."""
    _, tally = all_there_is(kept, *found)
    return [job.rows[0].get("details", []) for job in tally.owed]


def tried(one: Job, count: int) -> tuple[Tries, ...]:
    return tuple(Tries(job=each, count=count) for each in as_remembered(one))


class TestOneJob:
    def test_owed_no_longer_it_is_closed_and_off_the_list(self):
        made, tally = all_there_is(given(job()))
        assert made.closed == as_remembered(job())
        assert tally == Tally(kept=Memory())

    def test_still_owed_and_unchanged_it_counts_a_try_and_says_so(self):
        _, tally = all_there_is(given(job()), job())
        assert tally.kept == Memory(tries=tried(job(), 1))
        assert listed(given(job()), job()) == [["tried once before; still missing: a digest"]]

    def test_changed_it_starts_its_tries_again(self):
        kept = given(job(), tries=tried(job(), 2))
        made, tally = all_there_is(kept, job(state="2"))
        assert tally.kept == Memory()
        assert made.closed == ()
        assert listed(kept, job(state="2")) == [
            ["listed before, and changed since; still missing: a digest"]
        ]

    def test_never_listed_it_says_nothing_of_before(self):
        _, tally = all_there_is(Memory(), job(JobKind.PARKED))
        assert tally.owed == (job(JobKind.PARKED),)

    def test_never_listed_and_found_begun_it_says_what_is_left_of_it(self):
        begun = dataclasses.replace(job(), missing=(Missing.PLACE, Missing.WIKI))
        assert listed(Memory(), begun) == [["still missing: a place in the taxonomy, a wiki pass"]]

    def test_found_again_with_no_list_given_since_it_counts_nothing(self):
        kept = Memory(tries=tried(job(), 2))
        assert all_there_is(kept, job())[1].kept == kept

    def test_the_third_try_sets_it_aside_and_queues_it_to_be_filed(self):
        _, tally = all_there_is(given(job(), tries=tried(job(), TRIES - 1)), job())
        assert tally.owed == ()
        assert tally.kept == Memory(
            set_aside=as_remembered(job()),
            unfiled=(memory.Unfinished(kind="write-up", missing=("a digest",)),),
        )
        assert dict(tally.set_aside) == {as_remembered(job())[0]: (Missing.DIGEST,)}

    def test_set_aside_it_is_named_and_not_listed_until_it_changes(self):
        kept = Memory(set_aside=as_remembered(job()))
        made, tally = all_there_is(kept, job())
        assert (tally.owed, tally.kept) == ((), kept)
        assert made.set_aside
        _, tally = all_there_is(kept, job(state="2"))
        assert len(tally.owed) == 1
        assert tally.kept.set_aside == ()

    def test_set_aside_it_stays_so_through_a_step_that_cannot_tell_of_it(self):
        kept = Memory(set_aside=as_remembered(job()), left=(finding("a"),), tries=tried(job(), 1))
        assert reckon(kept, [], settles=lambda _one: False).kept == kept

    def test_several_of_a_kind_out_of_tries_are_filed_once(self):
        both = (job(subject="one"), job(subject="two"))
        kept = given(*both, tries=(*tried(both[0], 2), *tried(both[1], 2)))
        assert len(all_there_is(kept, *both)[1].kept.unfiled) == 1

    def test_one_of_each_kind_out_of_tries_is_filed(self):
        both = (job(), job(JobKind.DESCRIBE, "photos"))
        kept = given(*both, tries=(*tried(both[0], 2), *tried(both[1], 2)))
        unfiled = all_there_is(kept, *both)[1].kept.unfiled
        assert [one.kind for one in unfiled] == ["write-up", "describe"]

    def test_what_it_said_already_stays_beside_how_often_it_was_tried(self):
        told = dataclasses.replace(job(), rows=({"name": "an-item", "details": ["a photo"]},))
        assert listed(given(told), told) == [
            ["a photo", "tried once before; still missing: a digest"]
        ]


class TestAListIsTriedWhole:
    """A session cut short has tried what it reached, and says nothing of the rest."""

    ONE, TWO, THREE = (job(subject=name) for name in ("one", "two", "three"))

    def test_one_nobody_came_back_from_counts_nothing(self):
        kept = given(self.ONE, self.TWO, back=False)
        for _ in range(5):
            made, tally = all_there_is(kept, self.ONE, self.TWO)
            assert [one.at for one in made.unfinished] == [NOW]
            assert tally.kept == Memory()
            assert len(tally.owed) == 2
        assert listed(kept, self.ONE) == [["listed before; still missing: a digest"]]

    def test_one_worked_to_its_end_was_finished_whoever_never_said_so(self):
        assert all_there_is(given(self.ONE, back=False))[0].unfinished == ()

    @pytest.mark.parametrize(
        "found",
        [
            pytest.param([], id="one closed"),
            pytest.param([job(subject="one", state="2")], id="one under way"),
        ],
    )
    def test_any_movement_on_it_and_nothing_on_it_counts(self, found):
        kept = given(self.ONE, self.TWO, self.THREE, tries=tried(self.TWO, 2))
        _, tally = all_there_is(kept, *found, self.TWO, self.THREE)
        assert tally.kept == Memory(tries=tried(self.TWO, 2))
        assert tally.set_aside == {}
        assert "tried twice before; still missing: a digest" in str(tally.owed)

    def test_a_source_left_is_movement_too(self):
        parked = job(JobKind.PARKED)
        _, tally = all_there_is(given(parked, self.ONE), parked, self.ONE)
        assert tally.kept == Memory(left=as_remembered(parked))

    def test_nothing_on_it_changed_and_each_job_counts(self):
        _, tally = all_there_is(given(self.ONE, self.TWO), self.ONE, self.TWO)
        assert tally.kept.tries == (*tried(self.ONE, 1), *tried(self.TWO, 1))

    def test_one_job_nobody_finishes_is_given_up_on_once_the_rest_are_done(self):
        """However long the list, it is not gone round for ever."""
        kept, rest = given(self.ONE, self.TWO, self.THREE), [self.TWO, self.THREE]
        given_out = 1
        while True:
            rest = rest[1:]
            _, tally = all_there_is(kept, self.ONE, *rest)
            if not tally.owed:
                break
            given_out += 1
            remembered = tuple(one for each in tally.owed for one in as_remembered(each))
            kept = dataclasses.replace(
                tally.kept, handover=Handover(at=NOW, jobs=remembered, back=True)
            )
        assert given_out == 2 + TRIES
        assert tally.kept.set_aside == as_remembered(self.ONE)

    def test_a_step_that_tells_of_part_of_it_counts_nothing_until_all_is_told(self):
        """Its work was met by a conflict on the way out, say, before the pass got further."""
        parked = job(JobKind.DESCRIBE, "photos")
        kept = given(self.ONE, parked)
        first = reckon(kept, [self.ONE], settles=lambda _one: False)
        assert first.kept == kept
        tally = count_tries(first.kept, first.owed, [first])
        assert tally.kept == kept
        second = reckon(first.kept, [parked], settles=lambda _one: False)
        tally = count_tries(second.kept, (*first.owed, *second.owed), [first, second])
        assert tally.kept.tries == (*tried(self.ONE, 1), *tried(parked, 1))

    def test_what_moved_is_remembered_for_the_pass_that_tells_of_the_rest(self):
        kept = given(self.ONE, job(JobKind.DESCRIBE, "photos"))
        made = reckon(kept, [], settles=lambda one: one.kind == JobKind.WRITE_UP)
        assert [one.subject for one in made.closed] == ["one"]
        kept = count_tries(made.kept, made.owed, [made]).kept
        assert kept.handover == Handover(
            at=NOW, jobs=as_remembered(job(JobKind.DESCRIBE, "photos")), back=True, moved=True
        )
        _, tally = all_there_is(kept, job(JobKind.DESCRIBE, "photos"))
        assert tally.kept == Memory()

    def test_what_is_settled_is_off_an_earlier_list_too(self):
        rest = job(JobKind.DESCRIBE, "photos")
        earlier = Handover(at=NOW, jobs=(*as_remembered(self.ONE), *as_remembered(rest)))
        made = reckon(
            Memory(carried=(earlier,)), [], settles=lambda one: one.kind == JobKind.WRITE_UP
        )
        assert made.closed == as_remembered(self.ONE)
        [carried] = made.kept.carried
        assert carried.jobs == as_remembered(rest)

    def test_what_a_pass_found_and_gave_up_listing_is_still_to_be_told(self):
        """It was stopped after that by a conflict, which is all it lists."""
        made = reckon(given(self.ONE), [self.ONE], settles=lambda _one: True)
        tally = count_tries(made.kept, [job(JobKind.CONFLICT, "the pull")], [made])
        assert tally.kept == given(self.ONE)


class TestANewRelease:
    def test_what_the_last_one_gave_up_on_is_owed_again_from_no_tries(self):
        """The issue it filed may have been fixed in this one."""
        kept = given(
            job(subject="another"),
            tries=tried(job(subject="another"), 2),
            set_aside=as_remembered(job()),
            unfiled=(memory.Unfinished(kind="write-up", missing=("a digest",)),),
            left=(finding("a"),),
            engine="0.3.0",
        )
        assert at_release(kept, "0.3.0") == kept
        taken = at_release(kept, "0.4.0")
        assert taken == given(job(subject="another"), left=(finding("a"),), engine="0.4.0")
        assert listed(taken, job(), job(subject="another")) == [
            [],
            ["tried once before; still missing: a digest"],
        ]


class TestWhatIsNotWorthTryingAgain:
    """Going round a list on which nothing changed uses up the tries of one night on another."""

    ONE, TWO = job(subject="one"), job(JobKind.DESCRIBE, "photos")

    @staticmethod
    def spent(kept: Memory, *found: Job) -> bool:
        return all_there_is(kept, *found)[1].spent

    @pytest.mark.parametrize("stands", [False, True])
    @pytest.mark.parametrize("before", [0, 1])
    def test_a_list_its_session_changed_nothing_of(self, before, stands):
        stuck = job(JobKind.REPAIR, stands=stands)
        assert self.spent(given(stuck, tries=tried(stuck, before)), stuck)

    def test_never_one_with_any_job_of_it_done_or_under_way(self):
        kept = given(self.ONE, self.TWO)
        assert self.spent(kept, self.ONE, self.TWO)
        assert not self.spent(kept, self.TWO)
        assert not self.spent(kept, job(subject="one", state="2"), self.TWO)

    def test_nor_one_nobody_came_back_from(self):
        assert not self.spent(given(self.ONE, back=False), self.ONE)

    def test_nor_one_found_since_beside_those_just_tried(self):
        assert not self.spent(given(self.ONE), self.ONE, self.TWO)

    def test_nor_where_its_last_try_has_just_set_all_of_it_aside(self):
        kept = given(self.ONE, self.TWO, tries=tried(self.ONE, TRIES - 1))
        assert self.spent(kept, self.ONE, self.TWO)
        kept = given(self.ONE, tries=tried(self.ONE, TRIES - 1))
        assert all_there_is(kept, self.ONE)[1].owed == ()
        assert not self.spent(kept, self.ONE)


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
            _, tally = all_there_is(kept, stopping)
            assert len(tally.owed) == 1
            kept = tally.kept
            filed.append(len(kept.unfiled))
        assert filed == [0, 0, 1, 0, 0]
        assert kept.set_aside == ()
        assert "tried 5 times before; still missing: a digest" in tally.owed[0].notes

    def test_a_directive_is_never_counted_and_is_spent_at_once(self):
        directive = job(JobKind.DIRECTIVE, "3", stands=True)
        _, tally = all_there_is(given(directive), directive)
        assert (tally.kept, tally.spent) == (Memory(), True)
        assert listed(given(directive), directive) == [
            ["given to a session before; still missing: a digest"]
        ]


class TestWhatMayBeLeft:
    def test_a_parked_source_still_there_was_looked_at_and_left(self):
        parked = job(JobKind.PARKED)
        made, tally = all_there_is(given(parked), parked)
        assert (tally.owed, made.left) == ((), as_remembered(parked))
        assert tally.kept == Memory(left=as_remembered(parked))
        assert looked_at(given(parked)) == {*made.left} == looked_at(tally.kept)
        assert len(all_there_is(tally.kept, job(JobKind.PARKED, state="2"))[1].owed) == 1

    def test_one_gone_since_is_left_no_longer(self):
        assert all_there_is(Memory(left=as_remembered(job(JobKind.PARKED))))[1].kept == Memory()

    def test_not_by_a_session_that_never_came_back(self):
        parked = job(JobKind.PARKED)
        assert looked_at(given(parked, back=False)) == frozenset()
        _, tally = all_there_is(given(parked, back=False), parked)
        assert tally.kept == Memory()
        assert len(tally.owed) == 1

    def test_a_check_leaves_what_it_failed_on_and_is_itself_still_to_be_logged(self):
        made, tally = all_there_is(given(check("a", "b")), check("b"))
        assert made.closed == (finding("a"),)
        assert tally.kept.left == (finding("b"),)
        assert [job.findings for job in tally.owed] == [(jobs.CHECK,)]

    def test_one_logged_and_never_come_back_from_leaves_what_it_failed_on(self):
        kept = check_logged(given(check("a"), job(), back=False), back=False)
        assert kept.left == (finding("a"),)
        assert kept.handover == Handover(at=NOW, jobs=as_remembered(job()), moved=True)

    def test_one_logged_and_come_back_from_has_what_it_failed_on_checked(self):
        kept = check_logged(given(check("a")), back=True)
        assert kept.left == ()
        assert kept.handover == Handover(at=NOW, jobs=(finding("a"),), back=True, moved=True)

    def test_one_logged_is_off_every_list_it_was_on(self):
        earlier = Handover(at=NOW, jobs=as_remembered(check("a")))
        kept = check_logged(given(job(), back=False, carried=(earlier,)), back=False)
        assert kept.left == (finding("a"),)
        assert kept.carried == (Handover(at=NOW, jobs=(), moved=True),)

    def test_what_a_session_just_back_was_given_is_nothing_new(self):
        found = [finding("a"), finding("b")]
        assert handover.not_looked_at(given(check("a")), found) == (finding("b"),)
        assert handover.not_looked_at(given(check("a"), back=False), found) == tuple(found)
        assert handover.not_looked_at(Memory(set_aside=(finding("b"),)), found) == (finding("a"),)


class TestSeveralLists:
    def test_each_a_session_came_back_from_with_the_same_job_on_it_counts(self):
        """A pass that stopped early could not check the first, and gave out a second."""
        first = Handover(at=NOW, jobs=as_remembered(job()), back=True)
        kept = dataclasses.replace(given(job()), carried=(first,))
        assert all_there_is(kept, job())[1].kept == Memory(tries=tried(job(), 2))
        never_back = dataclasses.replace(first, back=False)
        kept = dataclasses.replace(given(job()), carried=(never_back,))
        assert all_there_is(kept, job())[1].kept == Memory(tries=tried(job(), 1))

    def test_one_still_holding_a_job_since_set_aside_is_not_kept_for_it(self):
        kept = given(job(), set_aside=as_remembered(job()))
        assert all_there_is(kept, job())[1].kept == Memory(set_aside=as_remembered(job()))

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
        assert kept.handover == Handover(at=NOW, jobs=as_remembered(job()), back=True, moved=True)

    def test_with_none_open_nothing_is_closed(self):
        assert came_back(Memory()) == (Memory(), ())


class TestTheCommitOfASessionsWork:
    @staticmethod
    def said(*listed: Job, **directives: str) -> tuple[str, tuple[str, ...]]:
        remembered = [one for each in listed for one in as_remembered(each)]
        return work_done(remembered, {key[1:]: said for key, said in directives.items()})

    def test_it_says_what_was_on_the_list_and_not_that_it_was_done(self):
        """A session cut short has written up one of the five it was given."""
        assert self.said(
            job(subject="one"), job(subject="two"), job(JobKind.PARKED, "https://example.test/a")
        ) == (
            "run: work on 2 write-ups, 1 source to judge",
            ("one", "two", "https://example.test/a"),
        )

    def test_a_directive_is_worded_by_its_intent(self):
        assert self.said(job(JobKind.DIRECTIVE, "3"), _3="3: rehome the scope") == (
            "directive 3: rehome the scope",
            (),
        )
        assert self.said(job(JobKind.DIRECTIVE, "4"))[0] == "directive 4"

    def test_a_health_check_alone_was_judged_whatever_was_repaired(self):
        assert self.said(check("a")) == ("health check: judged", ())
        assert self.said(check("a"), job(JobKind.PARKED))[0] == (
            "run: work on 1 source to judge, the health check"
        )

    @pytest.mark.parametrize("kind", [JobKind.LEFTOVERS, JobKind.BRANCH])
    def test_what_an_earlier_run_left_is_recovered(self, kind):
        assert self.said(job(kind), job()) == ("recovered: files left by an earlier run", ())

    def test_with_nothing_given_it_is_what_a_session_left(self):
        assert self.said() == ("run: a session's work", ())

    @pytest.mark.parametrize("kind", list(JobKind))
    def test_every_kind_has_words_for_it(self, kind):
        assert self.said(job(kind))[0] != "run: a session's work"
