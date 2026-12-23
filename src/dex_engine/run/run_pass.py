"""One pass over an instance: every step of a run that needs no judgment, in order.

Each step is a function over the pass's one state. A step that finds work
only a session can do, and that everything after it would build on, returns
the job, which ends the pass there. Everything outside the instance is
injected, so a test drives a whole pass with nothing of the world in it.

Another session may be working in the instance at the same time. Between
the check for leftovers and the last commit, the pass commits only what it
wrote itself. Before it, a session back from its list has everything in the
tree committed as its work.
"""

import contextlib
import dataclasses
import datetime
import functools
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from importlib.resources.abc import Traversable
from pathlib import Path

from dex_engine import directives, migrations
from dex_engine.directives import Directive
from dex_engine.gitread import git_output
from dex_engine.inbox import GithubSeams, InboxFailure, InboxResult, reconcile
from dex_engine.instance_map import write_map
from dex_engine.lint import LintOutcome, run_lint
from dex_engine.migrations import AppliedMigration
from dex_engine.origin import github_repo, origin_url
from dex_engine.pin import PIN_FILE, read_pin
from dex_engine.pipeline import issues, ledger
from dex_engine.pipeline.capture import create_item, item_path, parse_capture
from dex_engine.pipeline.results import RunResult
from dex_engine.pipeline.run import RunContext, run_result
from dex_engine.pipeline.types import Config, Instance, Need
from dex_engine.render import kernel, surfaces
from dex_engine.run import handover, health, jobs, memory, state, tree
from dex_engine.run.branch import astray, misplaced
from dex_engine.run.git import Change, Git, GitError, Lfs, MergeOutcome, PathState, PushOutcome
from dex_engine.run.handover import Reckoning, Tally
from dex_engine.run.jobs import Job, JobKind, one_line
from dex_engine.run.listing import Left, what_is_left
from dex_engine.run.lock import LockHeldError, PassLock
from dex_engine.run.unfinished import file_unfinished
from dex_engine.sync import SyncResult, switch_row

__all__ = ["PassResult", "Seams", "run_pass"]


@dataclass(frozen=True, slots=True, kw_only=True)
class Seams:
    """Everything a pass reaches outside the instance through, each fakeable.

    Attributes:
        git: The instance's git.
        sync: One sync of the instance, which comes back ``None`` where it
            re-executed this command at a newer release.
        github: The inbox release's seams.
        context: Builds the enrich run's context. Called once sync has
            settled which engine runs, because sync may rewrite the config
            it reads.
        now: The clock, in UTC.
        today: The day, where the owner is.
        engine_version: The running engine's version.
        gh: The ``gh`` seam a crash is filed through.
        say: Where progress goes, a line as each step begins.
        shipped: The engine's directives; ``None`` discovers its own.
        template: The instance template; ``None`` is the engine's own.
    """

    git: Git
    sync: Callable[[], SyncResult | None]
    github: GithubSeams
    context: Callable[[], RunContext]
    now: Callable[[], datetime.datetime]
    today: Callable[[], datetime.date]
    engine_version: str
    gh: issues.GhRunner
    say: Callable[[str], None]
    shipped: Sequence[Directive] | None = None
    template: Traversable | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class PassResult:
    """How a pass ended: its rendered report, its exit code, and the jobs it left."""

    report: str
    exit_code: int
    jobs: tuple[Job, ...] = ()


@dataclass(slots=True, kw_only=True)
class _Pass:
    """What one pass knows and has done so far.

    ``held`` is what it has written and not yet committed, ``taken`` maps
    each capture that became an item to the item's id, and ``pushed`` counts
    the commits that reached the origin, an earlier run's included.
    ``push_refused`` is why the last push did not land, while none has since.
    ``back`` says a session came back from its list, ``worked_on`` what it
    was given, ``None`` when no list was open, and ``its_work`` the subject its
    work was committed under. ``reckonings`` are what each step made of the
    jobs it found, ``tally`` what they came to once the pass had its list,
    and ``closed`` what a session's word alone closed. ``refused`` are the
    captures no item can be made of. ``lfs`` is whether git-lfs takes in the
    files it is to hold, ``lfs_now`` that this pass set it up,
    ``lfs_trouble`` what stood in the way, and ``for_lfs`` what is not
    committed for want of it. ``unfiled_before`` is what earlier passes
    could not file, ``filed`` says what became of what this one did, and
    ``unchecked`` are the jobs handed out that it ended too early to check,
    as ``cut_short`` says it may have.
    """

    instance: Instance
    seams: Seams
    lock: PassLock
    asked_to_check: bool
    back: bool
    remembered: memory.Memory
    unfiled_before: tuple[memory.Unfinished, ...]
    doing: str = "Starting"
    resumed: bool = False
    synced: SyncResult | None = None
    context: RunContext | None = None
    inbox: InboxResult = field(default_factory=InboxResult)
    taken: dict[str, str] = field(default_factory=dict)
    enriched: RunResult | None = None
    left: Left = field(default_factory=Left)
    health: str | None = None
    held: set[str] = field(default_factory=set)
    set_aside: list[str] = field(default_factory=list)
    committed: int = 0
    pushed: int = 0
    push_refused: str | None = None
    worked_on: tuple[memory.Job, ...] | None = None
    its_work: str | None = None
    closed: tuple[memory.Job, ...] = ()
    lfs: Lfs = Lfs.SET_UP
    lfs_now: bool = False
    lfs_trouble: str = ""
    for_lfs: tuple[str, ...] = ()
    refused: list[Job] = field(default_factory=list)
    reckonings: list[Reckoning] = field(default_factory=list)
    tally: Tally | None = None
    jobs: list[Job] = field(default_factory=list)
    filed: tuple[str, ...] = ()
    unchecked: tuple[memory.Job, ...] = ()
    wrong: list[str] = field(default_factory=list)
    failed: bool = False
    cut_short: bool = False


def run_pass(
    instance: Instance, seams: Seams, *, asked_to_check: bool = False, back: bool = False
) -> PassResult | None:
    """Make one pass over ``instance``.

    Args:
        instance: The instance.
        seams: Everything the pass reaches outside it through.
        asked_to_check: The health check is due now, and always a job.
        back: A session is back from the list it was given: what is in the
            tree is its work.

    Returns:
        How it ended, or ``None`` where sync re-executed the command at a
        newer release, which a test's fake alone comes back from.
    """
    try:
        lock = PassLock.take(instance.root, now=seams.now(), doing="starting")
    except LockHeldError as held:
        return PassResult(report=_busy(held, back=back), exit_code=0)
    with lock:
        remembered = memory.read(instance.cache_dir).memory
        p = _Pass(
            instance=instance,
            seams=seams,
            lock=lock,
            asked_to_check=asked_to_check,
            back=back,
            remembered=remembered,
            unfiled_before=remembered.unfiled,
        )
        _take_steps(p)
        if p.resumed:
            return None
        _hand_out(p)
        return PassResult(
            report=surfaces.render("run-report", _payload(p)),
            exit_code=1 if _unwell(p) else 0,
            jobs=tuple(p.jobs),
        )


def _take_steps(p: _Pass) -> None:
    """Take each step in turn, until one ends the pass with a job or fails it."""
    try:
        for step in _STEPS:
            stopping = step(p)
            if stopping:
                _stop(p, stopping)
            if stopping or p.resumed:
                break
    except Exception as e:  # noqa: BLE001 — the pass's one edge: what fails is reported, never a traceback
        p.cut_short = True
        broken = _state_that_broke_it(p, e)
        if broken:
            _stop(p, broken)
            _commit_what_it_holds(p)
        else:
            _fail(p, e)
    if p.cut_short:
        _end_early(p)


def _stop(p: _Pass, stopping: Iterable[Job]) -> None:
    """End the pass here with these jobs alone, whatever it had listed before."""
    p.cut_short = True
    p.jobs, p.tally = list(stopping), None


def _end_early(p: _Pass) -> None:
    """Do for a pass that was cut short what its last steps would have.

    Nothing more is committed over the job it stopped at.
    """
    try:
        if p.tally is None:
            _count_the_tries(p)
        if not p.failed:
            _file_what_ran_out(p, p.instance.cache_dir)
        _see_what_waits_for_lfs(p)
    except (OSError, GitError) as e:
        p.failed = True
        p.wrong.append(one_line(str(e)))


def _begin(p: _Pass, doing: str) -> None:
    """Say what the pass does next, to whoever watches and to a second pass that finds it."""
    p.doing = doing
    p.lock.doing(doing)
    p.seams.say(doing)


def _still_owed(
    p: _Pass, found: Sequence[Job], settles: Callable[[memory.Job], bool] = lambda _one: False
) -> tuple[Job, ...]:
    """Those of ``found`` for a session, held against what sessions were handed.

    ``settles`` says of a job handed out and not found that it is owed no longer.
    """
    reckoning = handover.reckon(p.remembered, found, settles=settles)
    p.reckonings.append(reckoning)
    _keep(p, reckoning.kept)
    return reckoning.owed


def _any(*kinds: JobKind) -> Callable[[memory.Job], bool]:
    return lambda one: one.kind in kinds


def _uncommitted(p: _Pass) -> dict[str, Change]:
    """What is uncommitted, but for the files no commit may take in until git-lfs holds them."""
    found = tree.uncommitted(p.seams.git)
    kept_out = _kept_out(p, found)
    return {path: change for path, change in found.items() if path not in kept_out}


def _kept_out(p: _Pass, paths: Iterable[str]) -> frozenset[str]:
    return frozenset() if p.lfs is Lfs.SET_UP else p.seams.git.stored_whole(paths)


# ---------------------------------------------------------------------------
# A session back from its list
# ---------------------------------------------------------------------------


def _open_the_memory(p: _Pass) -> tuple[Job, ...]:
    """Date a memory that starts from nothing, and keep what was said before anything stops."""
    _keep(p, handover.at_release(p.remembered, p.seams.engine_version))
    if p.remembered.begun is None:
        _remember(p, begun=p.seams.today())
    if p.asked_to_check:
        _remember(p, check_asked=True, check_handed=None)
    if p.back and p.remembered.handover is not None:
        kept, p.closed = handover.came_back(p.remembered)
        _keep(p, kept)
        # An earlier list's work can still be in the tree, when what this one
        # was given is why it could not be committed.
        lists = [given for given in handover.given(kept) if given.back]
        p.worked_on = (*p.closed, *(one for given in lists for one in given.jobs))
    return ()


# Where a capture's file goes, which the instance's attributes give git-lfs.
_A_MEDIA_FILE = "media/000000/a"


def _set_up_lfs(p: _Pass) -> tuple[Job, ...]:
    """Have git-lfs take in what it is to hold, before anything is committed.

    A clone made before git-lfs was on its machine has no filter for it, and
    commits a video whole. Where git-lfs is not on the machine at all, the
    pass does without: nobody can install it in a run with nobody there.
    """
    git = p.seams.git
    if not git.for_lfs([_A_MEDIA_FILE]):
        return ()
    p.lfs = git.lfs()
    if p.lfs is Lfs.ABSENT:
        p.seams = dataclasses.replace(p.seams, git=git.without_lfs())
    if p.lfs is Lfs.UNSET:
        _begin(p, "Setting git-lfs up")
        try:
            git.set_up_lfs()
        except GitError as e:
            p.lfs_trouble = one_line(e.said)
        p.lfs = git.lfs()
        p.lfs_now = p.lfs is Lfs.SET_UP
    if p.lfs is not Lfs.SET_UP and not git.merging():
        # Staged, one would keep the pass from a pull that conflicts, whatever is in it.
        p.seams.git.unstage(_kept_out(p, tree.uncommitted(p.seams.git)))
    return ()


def _settle_the_conflict(p: _Pass) -> tuple[Job, ...]:
    """Finish the merge a session has resolved, or list what is still in conflict in it."""
    git = p.seams.git
    if not p.back or not git.merging() or misplaced(git, p.instance.root):
        return ()
    _begin(p, "Finishing the merge")
    named = _handed_in_conflict(p) | {one.path for one in p.remembered.in_conflict}
    if _COMPILED.intersection(git.unmerged()) and _recompiled(p.instance):
        named |= _COMPILED
    wrong = git.unsettled(named)
    if wrong:
        still = jobs.conflict(wrong, settled=sorted(named - wrong.keys()))
        return _still_owed(p, [still], _any(JobKind.CONFLICT))
    settled = sorted(named)
    git.finish_merge(_message("merge: the pull's conflict settled", settled), settled)
    p.committed += 1
    return ()


def _handed_in_conflict(p: _Pass) -> set[str]:
    """The files of every pull's conflict sessions were given to settle."""
    handed = (one for given in handover.given(p.remembered) for one in given.jobs)
    return {one.subject for one in handed if one.kind == JobKind.CONFLICT}


def _stop_at_conflict_markers(p: _Pass) -> tuple[Job, ...]:
    """Stop at a file called settled that still holds the conflict it was given out for."""
    git = p.seams.git
    named = _handed_in_conflict(p)
    marked = {
        *(git.committed_in_conflict(sorted(named)) if named else ()),
        *git.still_marked({one.path: one.quoted for one in p.remembered.in_conflict}),
    }
    if not marked:
        _remember(p, in_conflict=())
        return ()
    wrong = dict.fromkeys(sorted(marked), "still holds conflict markers")
    return _still_owed(p, [jobs.conflict(wrong, merging=False)], _any(JobKind.CONFLICT))


_SESSIONS_WORK = "nothing of the session's work is committed until it reads"


def _take_the_sessions_work(p: _Pass) -> tuple[Job, ...]:
    """Commit everything in the tree as the work of the session just back, once all of it reads."""
    if not p.back:
        return ()
    _begin(p, "Taking in the session's work")
    found = _uncommitted(p)
    unread = (*state.unreadable(p.instance), *state.unreadable_among(p.instance, found))
    if unread:
        repairs = [jobs.unreadable_state(one, holds_up=_SESSIONS_WORK) for one in unread]
        return _still_owed(p, repairs)
    subject, named = handover.work_done(p.worked_on or (), _directives_by_number(p))
    # Every path by name, those git's status hides included: without them a
    # file the owner's own rules ignore would come back as a leftover for good.
    if p.seams.git.commit(_message(subject, named), sorted(found)) is not None:
        p.its_work = subject
        p.committed += 1
    return ()


def _directives_by_number(p: _Pass) -> dict[str, str]:
    """What a commit calls each directive, which a session may have come back from undone."""
    shipped = directives.discover() if p.seams.shipped is None else p.seams.shipped
    undone = {one.number for one in _pending(p)}
    return {
        str(one.number): f"{one.number}{', not finished' if one.number in undone else ''}: "
        f"{one.intent}"
        for one in shipped
    }


# ---------------------------------------------------------------------------
# Before anything is built on: the checkout, the engine, and what was left behind
# ---------------------------------------------------------------------------


def _look_at_the_checkout(p: _Pass) -> tuple[Job, ...]:
    """Stop at a checkout captures don't arrive on, or with a merge or a rebase half done.

    Before sync, which could otherwise migrate state files that hold
    conflict markers.
    """
    _begin(p, "Looking at the checkout")
    git = p.seams.git
    wrong = astray(git, p.instance.root)
    if not wrong:
        return _still_owed(p, (), _any(JobKind.BRANCH))
    # Once it is put right, git may no longer say what was in conflict.
    in_conflict = {one.path: one for one in p.remembered.in_conflict}
    in_conflict |= {
        path: memory.InConflict(path=path, quoted=quoted)
        for path, quoted in git.in_conflict().items()
    }
    _remember(p, in_conflict=tuple(in_conflict.values()))
    found = _uncommitted(p)
    job = jobs.astray(
        p.instance,
        wrong,
        found,
        hidden=tree.hidden(git, found),
        given=handover.given(p.remembered),
        now=p.seams.now(),
    )
    return _still_owed(p, [job])


# Where the engine records what it filed upstream.
_ISSUES_FILED = f"state/{issues.MEMORY_FILE}"
_SYNC_WRITES = frozenset(
    {
        PIN_FILE,
        "CLAUDE.md",
        ".claude/dex-contract.md",
        ".gitattributes",
        "bin/dex",
        # What it filed when a machine's switch to the shared server failed.
        _ISSUES_FILED,
    }
)
_ENGINE_SKILLS = ".claude/skills/dex-"


def _syncs_own(p: _Pass, changed: set[str]) -> set[str]:
    """What sync itself changed, of all that changed while it ran.

    It asks the network which releases there are, and another session may
    save a page meanwhile. A migration may write anywhere in the instance,
    so when one was applied everything is taken for its work.
    """
    applied = migrations.log_path(p.instance.root).relative_to(p.instance.root)
    if str(applied) in changed:
        return changed
    return {path for path in changed if path in _SYNC_WRITES or path.startswith(_ENGINE_SKILLS)}


def _sync(p: _Pass) -> tuple[Job, ...]:
    """Bring the engine and its files up to date, and commit exactly what that changed."""
    _begin(p, "Syncing the engine")
    with _holding_changes(
        p, lambda: tree.uncommitted(p.seams.git), ours=functools.partial(_syncs_own, p)
    ):
        synced = p.seams.sync()
    if synced is None:
        p.resumed = True
        return ()
    # Sync reports these once, so they are remembered before anything can fail.
    found = tuple(line for one in synced.applied for line in _anomalies_of(one))
    if found:
        _remember(p, anomalies=(*p.remembered.anomalies, *found))
    # A re-executed pass starts with its new pin already written, so the pin
    # is sync's whoever wrote it.
    p.held.add(PIN_FILE)
    _commit(p, _sync_message(p))
    p.synced = synced
    return ()


def _sync_message(p: _Pass) -> str:
    pin = read_pin(p.instance.root)
    return "sync: machinery refresh" if pin is None else f"sync: engine {pin}"


def _anomalies_of(migration: AppliedMigration) -> list[str]:
    """What the migration left for judgment, each as the sync report words it."""
    name = f"migration {migration.number}"
    return [
        *(one_line(f"{name} skipped {one.what}: {one.why}") for one in migration.report.skipped),
        *(one_line(f"{name}: {odd}") for odd in migration.report.anomalies),
    ]


def _stop_at_leftovers(p: _Pass) -> tuple[Job, ...]:
    _begin(p, "Looking for work left uncommitted")
    found = _uncommitted(p)
    filed = found.get(_ISSUES_FILED)
    if filed is not None and filed.state is not PathState.DELETED:
        # Only the engine writes it, and whatever it files after a session's
        # last pass would else be a leftover of nobody's.
        torn = [one for one in state.unreadable(p.instance) if one.path == _ISSUES_FILED]
        if torn:
            return _still_owed(p, [jobs.unreadable_state(one) for one in torn])
        p.held.add(_ISSUES_FILED)
        _commit(p, "run: record the issues filed")
        del found[_ISSUES_FILED]
    if not found:
        return _still_owed(p, (), _any(JobKind.LEFTOVERS))
    job = jobs.leftovers(
        p.instance,
        found,
        hidden=tree.hidden(p.seams.git, found),
        pending=_pending(p),
        given=handover.given(p.remembered),
        now=p.seams.now(),
    )
    return _still_owed(p, [job])


def _stop_at_anomalies(p: _Pass) -> tuple[Job, ...]:
    found = [jobs.anomaly(said) for said in p.remembered.anomalies]
    return _still_owed(p, found, _any(JobKind.ANOMALY))


# ---------------------------------------------------------------------------
# The remote
# ---------------------------------------------------------------------------

# What is compiled from the rest of the instance, so a conflict in it is
# settled by compiling it again.
_COMPILED = frozenset({"wiki/index.md", "state/map.json"})
# How many times a push the remote refused is tried again over what it holds by then.
_PUSH_ROUNDS = 3


def _pull(p: _Pass) -> tuple[Job, ...]:
    """Merge what the origin holds, and push what an earlier run could not."""
    if p.seams.git.has_origin():
        _begin(p, "Pulling")
        p.seams.git.fetch()
        conflict = _merge(p)
        if conflict:
            return conflict
    # Only now: one a session backed out of would have come up again.
    _still_owed(p, (), _any(JobKind.CONFLICT))
    return _push(p)


def _merge(p: _Pass) -> tuple[Job, ...]:
    merge = p.seams.git.merge()
    p.set_aside += merge.set_aside
    if merge.outcome is not MergeOutcome.CONFLICTED:
        return ()
    if _COMPILED.issuperset(merge.conflicts) and _recompiled(p.instance):
        p.seams.git.finish_merge("merge: the map and index compiled afresh", sorted(_COMPILED))
        return ()
    found = jobs.conflict(dict.fromkeys(merge.conflicts))
    return _still_owed(p, [found], _any(JobKind.CONFLICT))


def _recompiled(instance: Instance) -> bool:
    """Compile the map and index over the merge's, or say their sources won't read."""
    try:
        write_map(instance)
    except ValueError:
        return False
    return True


def _push(p: _Pass) -> tuple[Job, ...]:
    """Push whatever the origin does not hold, over whatever landed there meanwhile.

    One that does not land is kept to report, and the pass goes on: a
    storage quota or a rule on the branch can stand for weeks, and captures
    are taken in all the same.
    """
    git = p.seams.git
    if not git.unpushed():
        return ()
    for again in range(1 + _PUSH_ROUNDS):
        if again:
            git.fetch()
            stopping = _merge(p)
            if stopping:
                return stopping
        waiting = _unpushed_commits(p.instance)
        try:
            push = git.push()
        except GitError as refused:
            p.push_refused = refused.said
            return ()
        if push.outcome is PushOutcome.PUSHED:
            p.pushed += waiting
            p.push_refused = None
            return ()
        p.push_refused = push.said
        if push.outcome is PushOutcome.UNREACHABLE:
            return ()
    return ()


def _unpushed_commits(instance: Instance) -> int:
    counted = git_output(instance.root, ["rev-list", "--count", "HEAD", "--not", "--remotes"])
    return int(counted or 0)


# ---------------------------------------------------------------------------
# The content
# ---------------------------------------------------------------------------


def _stop_at_unreadable_state(p: _Pass) -> tuple[Job, ...]:
    """After the pull, because a merge can bring a torn line in."""
    _begin(p, "Reading the state files")
    return _still_owed(p, _unreadable_state(p))


def _unreadable_state(p: _Pass) -> tuple[Job, ...]:
    return tuple(jobs.unreadable_state(one) for one in state.unreadable(p.instance))


def _pending(p: _Pass) -> list[Directive]:
    return directives.pending(p.instance.root, p.seams.shipped)


def _stop_at_a_directive(p: _Pass) -> tuple[Job, ...]:
    """The first pending one: the pull may have brought another machine's record of it."""
    _begin(p, "Checking for directives")
    first = [jobs.directive(one) for one in _pending(p)[:1]]
    return _still_owed(p, first, _any(JobKind.DIRECTIVE))


def _bring_in_staged_files(p: _Pass) -> tuple[Job, ...]:
    """Bring staged files in, and push them at once: their release copies are gone.

    Left where they are while no push lands, or this machine would hold the
    only copies.
    """
    _begin(p, "Bringing in staged files")
    waiting = _staged_files(p)
    if waiting and p.lfs is not Lfs.SET_UP:
        return ()
    if p.push_refused is not None:
        if waiting:
            p.wrong.append(
                f"{kernel.plural(waiting, 'staged file')} not brought in, because none is "
                "until a push lands"
            )
        return ()
    p.inbox = reconcile(p.instance, p.seams.github)
    p.refused += _lost_files(p)
    if any(failure.capture is None for failure in p.inbox.failures):
        p.failed = True
    if not p.inbox.written:
        return ()
    p.held.update(p.inbox.written)
    count = kernel.plural(_brought_in(p.inbox), "staged file")
    _commit(p, f"inbox: {count} brought in", p.inbox.written)
    return _push(p)


def _lost_files(p: _Pass) -> list[Job]:
    """The captures whose file will never come, for a session to settle without it.

    One that was found nowhere waits a day: the machine that took it in may
    not have pushed yet, and settling a capture deletes it.
    """
    today = p.seams.today()
    missing = {str(one.capture) for one in p.inbox.failures if one.missing}
    # A day GitHub gave no answer leaves standing what an earlier one said.
    since = {
        one.capture: one.since
        for one in p.remembered.missing
        if one.since <= today and (p.instance.inbox_dir / one.capture).exists()
    }
    since |= dict.fromkeys(sorted(missing - since.keys()), today)
    kept = tuple(memory.MissingFile(capture=one, since=day) for one, day in since.items())
    if kept != p.remembered.missing:
        _remember(p, missing=kept)
    lost = {capture for capture in missing if since[capture] < today}
    return [
        _lost_file(p, failure)
        for failure in p.inbox.failures
        if failure.lost or failure.capture in lost
    ]


def _lost_file(p: _Pass, failure: InboxFailure) -> Job:
    capture = p.instance.inbox_dir / str(failure.capture)
    _, note = parse_capture(capture.read_text(encoding="utf-8"))
    path = str(capture.relative_to(p.instance.root))
    return jobs.lost_file(p.instance, path, failure.why, note)


def _brought_in(inbox: InboxResult) -> int:
    return sum(path.startswith("media/") for path in inbox.written)


def _take_in_captures(p: _Pass) -> tuple[Job, ...]:
    """Turn every capture into an item; one that can't be is a job, and stops no other."""
    _begin(p, "Taking in captures")
    in_use = tree.uncommitted(p.seams.git)
    for capture in sorted(p.instance.inbox_dir.glob("*.md")):
        path = str(capture.relative_to(p.instance.root))
        # One not committed yet is another session's, half way through capturing.
        if path not in in_use and not _still_staged(capture):
            p.refused += _take_in(p, capture, path)
    p.jobs += _still_owed(p, p.refused, functools.partial(_settled_capture, p.instance))
    return ()


def _settled_capture(instance: Instance, one: memory.Job) -> bool:
    """Whether ``one`` is a capture that is gone from the inbox, which is what settles it."""
    return one.kind == JobKind.CAPTURE and not (instance.root / one.subject).exists()


def _staged_files(p: _Pass) -> int:
    return sum(map(_still_staged, p.instance.inbox_dir.glob("*.md")))


def _still_staged(capture: Path) -> bool:
    """Whether the capture's file is still on the inbox release, for the next run to fetch."""
    try:
        fields, _ = parse_capture(capture.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return "asset" in fields and "media" not in fields


def _take_in(p: _Pass, capture: Path, path: str) -> list[Job]:
    """Make an item of the capture, or say why it can't be one."""
    context = _context(p)
    try:
        item = create_item(
            capture,
            instance=p.instance,
            drivers=context.drivers,
            today=p.seams.today,
            shared_by=p.seams.git.added_by(path) or "owner",
        )
    except (OSError, ValueError) as e:
        return [jobs.refused_capture(p.instance, path, str(e))]
    p.held.update((str(item_path(p.instance, item.id).relative_to(p.instance.root)), path))
    p.taken[path] = item.id
    capture.unlink()
    return []


def _context(p: _Pass) -> RunContext:
    """The enrich run's context, built the first time a step needs it."""
    if p.context is None:
        p.context = p.seams.context()
    return p.context


_ENRICH_STATE = frozenset({"state/enrichment-ledger.jsonl", _ISSUES_FILED})
_DESCRIPTION = re.compile(r"enrichment/[^/]+/media-\d+\.md")


def _excluded(instance: Instance, change: Change) -> bool:
    """Whether a file went because its item did, which another session's exclusion does."""
    item = change.path.split("/")[1]
    return change.state is PathState.DELETED and not item_path(instance, item).exists()


def _enrichs_own(instance: Instance, change: Change) -> bool:
    """Whether an enrich run could have written this path, or only another session."""
    match change.path.partition("/")[0]:
        case "corpus":
            # It refreshes an item's frontmatter, and neither adds nor removes one.
            return change.state is PathState.MODIFIED
        case "enrichment":
            return _DESCRIPTION.fullmatch(change.path) is None and not _excluded(instance, change)
        case _:
            return change.path in _ENRICH_STATE


def _enrich(p: _Pass) -> tuple[Job, ...]:
    _begin(p, "Fetching sources")
    context = _context(p)

    def written() -> list[str]:
        found = tree.uncommitted(p.seams.git)
        return [path for path, change in found.items() if _enrichs_own(p.instance, change)]

    with _holding_changes(p, written):
        p.enriched = run_result(context)
    return ()


def _compile_the_map(p: _Pass) -> tuple[Job, ...]:
    _begin(p, "Compiling the map")
    p.held.update(write_map(p.instance).changed)
    _commit(p, *_work_message(p))
    return ()


def _work_message(p: _Pass) -> tuple[str, list[str]]:
    """The commit message for what the pass took in and fetched, and the items it names."""
    counts = {} if p.enriched is None else p.enriched.counts
    named = [] if p.enriched is None else [item["id"] for item in p.enriched.items]
    if p.taken:
        subject = f"run: take in {kernel.plural(len(p.taken), 'capture')}"
    elif counts:
        subject = f"run: retry {kernel.plural(sum(counts.values()), 'source')}"
    else:
        subject = "run: bring the records up to date"
    return subject, list(dict.fromkeys([*p.taken.values(), *named]))


# Work that settles what a check would find: an item not written up yet has
# no place in the taxonomy, and no page cites it.
_BEFORE_A_CHECK = frozenset({JobKind.CAPTURE, JobKind.WRITE_UP, JobKind.READ, JobKind.DESCRIBE})


def _check_health(p: _Pass) -> tuple[Job, ...]:
    """Run the health check when it is due, once no item waits, and list it if it needs a session.

    One a session was given stays owed, and runs again at every pass, until
    a session logs it or it comes back needing none. It runs again too once
    a session is back from it, to see what was repaired and what was left.
    It waits on the jobs still listed by now, so one an earlier pass set
    aside, because nobody can finish it, holds no check up.
    """
    today = p.seams.today()
    logged = health.lint_days(p.instance, today=today)
    judged = max(logged, default=None)
    _settle_the_check_handed_out(p, logged, today)
    owed = p.remembered.check_asked or p.remembered.check_handed is not None or _back_from_one(p)
    if not owed and not health.due(p.remembered.last_mechanical_check, judged, today=today):
        return ()
    if any(job.kind in _BEFORE_A_CHECK for job in p.jobs):
        p.health = "the health check is due, and waits until no capture or item does"
        return ()
    if health.waits_for_a_first_item(p.instance):
        # Said only to someone who asked: it is true at every pass until then.
        if p.remembered.check_asked:
            p.health = "the health check asked for waits until a first item is written up"
        return ()
    _begin(p, "Checking the instance's health")
    outcome = _tidied(p)
    _commit(p, "health check: page headers and ledger tidied")
    failing = jobs.failures(outcome)
    new = handover.not_looked_at(p.remembered, failing)
    left = [one for one in failing if one not in new]
    why = _why_judge(p, len(new), judged)
    found = jobs.health_check(outcome, why=why, left=left)
    if p.remembered.check_handed is None:
        # Logged since, so listing it now is no second try at the same one.
        _keep(p, handover.check_logged(p.remembered, back=True))
    listed = _still_owed(p, [found] if found.findings else [], _any(JobKind.CHECK))
    if listed:
        p.jobs += listed
        return ()
    _be_done_with_the_check(p, today)
    p.health = (
        _NEVER_LOGGED
        if why
        else f"ran the health check: nothing {'else ' if left else ''}failing, and nothing new to "
        "judge"
    )
    return ()


_NEVER_LOGGED = (
    "the health check was handed out three times and never logged, so it is next due in seven days"
)


def _be_done_with_the_check(p: _Pass, today: datetime.date) -> None:
    """End a check that needs no session, or that none could finish: the next is another."""
    kept = p.remembered
    _remember(
        p,
        last_mechanical_check=today,
        check_asked=False,
        check_handed=None,
        tries=tuple(tries for tries in kept.tries if tries.job != jobs.CHECK),
        set_aside=tuple(one for one in kept.set_aside if one != jobs.CHECK),
    )


def _back_from_one(p: _Pass) -> bool:
    return any(
        one.kind == JobKind.CHECK
        for given in handover.given(p.remembered)
        if given.back
        for one in given.jobs
    )


def _settle_the_check_handed_out(
    p: _Pass, logged: Sequence[datetime.date], today: datetime.date
) -> None:
    """Take a check a session was given for answered once one is logged that was not before."""
    handed = p.remembered.check_handed
    if handed is None:
        return
    if handed.day > today:
        # Dated by a clock set wrong, which no line logged now would answer.
        _remember(p, check_handed=None)
    elif _logged_since(logged, handed.day) > handed.lines:
        kept = handover.check_logged(p.remembered, back=False)
        _keep(p, dataclasses.replace(kept, check_asked=False, check_handed=None))


def _logged_since(logged: Sequence[datetime.date], day: datetime.date) -> int:
    return sum(one >= day for one in logged)


def _hand_out(p: _Pass) -> None:
    """Keep the list this pass ends with, for the next to hold what it finds against.

    What an earlier list had on it that this pass ended too early to check
    stays on that one. A list that can't be kept still goes out.
    """
    listed = dict.fromkeys(one for job in p.jobs for one in jobs.as_remembered(job))
    if p.cut_short:
        handed = [one for given in handover.given(p.remembered) for one in given.jobs]
        said = listed.keys() | _set_aside(p).keys()
        waiting = dict.fromkeys((*handed, *p.remembered.set_aside))
        p.unchecked = tuple(one for one in waiting if one not in said)
    if not p.jobs:
        return
    check = p.remembered.check_handed
    if check is None and any(job.kind is JobKind.CHECK for job in p.jobs):
        today = p.seams.today()
        lines = _logged_since(health.lint_days(p.instance, today=today), today)
        check = memory.HandedCheck(day=today, lines=lines)
    try:
        _remember(
            p,
            handover=memory.Handover(at=p.seams.now(), jobs=tuple(listed)),
            carried=handover.given(p.remembered),
            check_handed=check,
        )
    except OSError as e:
        p.failed = True
        p.wrong.append(f"this list could not be remembered: {one_line(str(e))}")


def _tidied(p: _Pass) -> LintOutcome:
    """The check's findings, once it has put right the page headers and compacted the ledger."""
    in_use = tree.uncommitted(p.seams.git)
    capabilities = _context(p).capabilities
    outcome = run_lint(
        p.instance,
        is_cognitive=_nothing_cognitive if capabilities is None else capabilities.is_cognitive,
        today=p.seams.today,
        write=True,
        template=p.seams.template,
    )
    p.held.update(page for page in outcome.reconciled if page not in in_use)
    ledger.compact(p.instance.ledger_path, now=p.seams.now)
    p.held.add(str(p.instance.ledger_path.relative_to(p.instance.root)))
    return outcome


def _nothing_cognitive(_need: Need, _fmt: object) -> bool:
    return False


def _why_judge(p: _Pass, new: int, judged: datetime.date | None) -> str:
    """Why this check needs a session, or nothing when the code's part was all of it."""
    if new:
        return kernel.plural(new, "failure")
    if p.remembered.check_asked:
        return "asked for"
    if not health.items_added_since(p.instance, judged):
        return ""
    return (
        "nothing failing, and items were added since the last one a session judged"
        f" ({'never' if judged is None else judged.isoformat()})"
    )


def _list_jobs(p: _Pass) -> tuple[Job, ...]:
    """Read off the instance everything it owes a session, this pass's work included."""
    _begin(p, "Listing what is left")
    if p.enriched is None:
        return ()
    p.left = what_is_left(_context(p), p.enriched, p.remembered)
    left = dict.fromkeys((*p.remembered.left, *p.left.judged))
    _remember(p, writing=p.left.writing, left=tuple(left))
    p.jobs += _still_owed(p, [*p.left.jobs, *_unfit_for_lfs(p)], _any(*_ON_DISK))
    return ()


_ON_DISK = frozenset(
    {JobKind.WRITE_UP, JobKind.READ, JobKind.DESCRIBE, JobKind.PARKED, JobKind.REPAIR}
)


def _unfit_for_lfs(p: _Pass) -> list[Job]:
    """What a clone git-lfs could not be set up in holds up, for a session to mend."""
    _see_what_waits_for_lfs(p)
    if p.lfs is not Lfs.UNSET or not p.for_lfs:
        return []
    return [jobs.unfit_for_lfs(p.lfs_trouble, p.for_lfs)]


def _see_what_waits_for_lfs(p: _Pass) -> None:
    """Name what is committed nowhere until git-lfs can hold it."""
    if p.lfs is Lfs.SET_UP:
        return
    kept_out = sorted(_kept_out(p, tree.uncommitted(p.seams.git)))
    staged = _staged_files(p)
    release = f"{kernel.plural(staged, 'staged file')} still on the inbox release"
    p.for_lfs = (*map(kernel.code, kept_out), *([release] if staged else []))


def _count_the_tries(p: _Pass) -> tuple[Job, ...]:
    """Say of each job how often it was tried, and take off the list what was tried too often."""
    p.tally = handover.count_tries(p.remembered, p.jobs, p.reckonings)
    _keep(p, p.tally.kept)
    p.jobs = list(p.tally.owed)
    if jobs.CHECK in p.tally.set_aside and not any(job.kind is JobKind.CHECK for job in p.jobs):
        _be_done_with_the_check(p, p.seams.today())
        p.health = _NEVER_LOGGED
    return ()


def _file_the_rest(p: _Pass) -> tuple[Job, ...]:
    """File the kinds of job this pass gave up on, and commit the record of it."""
    if p.remembered.unfiled:
        _file_what_ran_out(p, p.instance.state_dir)
        p.held.add(_ISSUES_FILED)
        _commit(p, "run: record the jobs no session could finish")
    return ()


def _file_what_ran_out(p: _Pass, records: Path) -> None:
    """File each kind of job nobody could finish, once, with the record of it in ``records``.

    One that can't be filed now is tried again by later passes, which say so
    only once it is: a machine that can never file says it once.
    """
    waiting = p.remembered.unfiled
    enabled = _reporting(p) if waiting else None
    if enabled is None:
        return
    filing = file_unfinished(
        waiting,
        enabled=enabled,
        state_dir=records,
        engine_version=p.seams.engine_version,
        today=p.seams.today,
        gh=p.seams.gh,
    )
    _remember(p, unfiled=filing.unfiled)
    p.filed += filing.notes
    if any(one not in p.unfiled_before for one in waiting):
        p.wrong += filing.trouble


def _push_the_rest(p: _Pass) -> tuple[Job, ...]:
    if not p.seams.git.unpushed():
        return ()
    _begin(p, "Pushing")
    return _push(p)


_STEPS: tuple[Callable[[_Pass], tuple[Job, ...]], ...] = (
    _open_the_memory,
    _set_up_lfs,
    _settle_the_conflict,
    _look_at_the_checkout,
    _stop_at_conflict_markers,
    _take_the_sessions_work,
    _sync,
    _stop_at_leftovers,
    _stop_at_anomalies,
    _pull,
    _stop_at_unreadable_state,
    _stop_at_a_directive,
    _bring_in_staged_files,
    _take_in_captures,
    _enrich,
    _compile_the_map,
    _list_jobs,
    _check_health,
    _count_the_tries,
    _file_the_rest,
    _push_the_rest,
)


# ---------------------------------------------------------------------------
# Holding, committing, remembering, failing
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _holding_changes(
    p: _Pass, look: Callable[[], Iterable[str]], ours: Callable[[set[str]], set[str]] = set
) -> Iterator[None]:
    """Hold for the next commit what changed among the paths ``look`` gives, even in failing.

    ``ours`` picks out, of those, what the pass itself changed.
    """
    root = p.instance.root
    before = tree.marks(root, look())
    try:
        yield
    except Exception:
        p.held |= ours(tree.changed(before, tree.marks(root, look())))
        raise
    p.held |= ours(tree.changed(before, tree.marks(root, look())))


def _commit(p: _Pass, subject: str, named: Iterable[str] = ()) -> None:
    """Commit what the pass holds, if anything of it changed."""
    ours = p.held - _kept_out(p, p.held)
    if ours and p.seams.git.commit(_message(subject, named), sorted(ours)) is not None:
        p.committed += 1
    p.held.clear()


def _message(subject: str, named: Iterable[str]) -> str:
    body = "\n".join(f"- {one}" for one in named)
    return "\n\n".join(filter(None, (subject, body)))


def _remember(p: _Pass, **said: object) -> None:
    _keep(p, dataclasses.replace(p.remembered, **said))


def _keep(p: _Pass, kept: memory.Memory) -> None:
    if kept != p.remembered:
        memory.write(p.instance.cache_dir, kept)
        p.remembered = kept


# What the engine raises with a message of its own: state that won't read, a
# git or network that won't answer. Anything else is a defect.
_STATED = (OSError, ValueError, RuntimeError)


def _state_that_broke_it(p: _Pass, e: Exception) -> tuple[Job, ...]:
    """The state files that will not read, when they can be why a step failed."""
    if isinstance(e, GitError) or not isinstance(e, _STATED):
        return ()
    try:
        return _still_owed(p, _unreadable_state(p))
    except OSError:
        return ()


def _fail(p: _Pass, e: Exception) -> None:
    """End the pass on ``e``: file it if it is a defect, commit what the pass holds, and say so."""
    p.failed = True
    said = one_line(str(e))
    if not isinstance(e, _STATED):
        said = f"{type(e).__name__}: {said}"
        p.wrong += _file(p, e)
    p.wrong.append(f"{p.doing}: {said or type(e).__name__}")
    _commit_what_it_holds(p)


def _commit_what_it_holds(p: _Pass) -> None:
    """Commit what a pass that ends early had done by then."""
    subject, named = (_sync_message(p), []) if p.synced is None else _work_message(p)
    try:
        _commit(p, subject, named)
    except GitError as refused:
        p.wrong.append(f"what the pass had done is not committed: {one_line(str(refused))}")


def _reporting(p: _Pass) -> bool | None:
    """Whether the owner has defects reported, or ``None`` when that can't be told."""
    try:
        return Config.load(p.instance.config_path).report_issues
    except (OSError, ValueError):
        return None


def _file(p: _Pass, e: Exception) -> list[str]:
    """File a crash upstream, as an enrich run files a source's; what the filer did."""
    enabled = _reporting(p)
    if enabled is None:
        return ["the error below was not filed, because the config will not read"]
    p.held.add(_ISSUES_FILED)
    return issues.report_errors(
        [issues.error_event(exc=e)],
        enabled=enabled,
        state_dir=p.instance.state_dir,
        engine_version=p.seams.engine_version,
        command="run",
        today=p.seams.today,
        gh=p.seams.gh,
    ).notes


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------


def _busy(held: LockHeldError, *, back: bool) -> str:
    holder = held.holder
    said: dict[str, object] = {"done": True} if back else {}
    if holder is not None:
        said |= {"since": jobs.utc_minute(holder.since), "doing": holder.doing}
    return surfaces.render("run-report", {"busy": said})


def _payload(p: _Pass) -> dict[str, object]:
    payload: dict[str, object] = {
        "jobs": _sections(p.jobs),
        "closed": _closed(p),
        "did": _did(p),
        "waiting": [{"on": wait.on, "count": len(wait.urls)} for wait in p.left.waits],
        "left": _looked_at_and_left(p),
        "unread": [{"item": one.item, "sources": list(one.urls)} for one in p.left.unread],
        "set_aside": [
            {"kind": one.kind, "name": one_line(one.subject), "missing": list(missing)}
            for one, missing in _set_aside(p).items()
        ],
        "unchecked": [{"kind": one.kind, "name": one_line(one.subject)} for one in p.unchecked],
        "owner": _for_the_owner(p),
        "wrong": _went_wrong(p),
    }
    if p.synced is not None:
        payload |= {
            "reread": list(p.synced.instructions),
            "connect": list(p.synced.connect_gaps),
        }
        if p.synced.lens_note is not None:
            payload["lens"] = p.synced.lens_note
        if p.synced.switch is not None:
            payload["switch"] = switch_row(p.synced.switch)
    if _unwell(p):
        payload["failed"] = True
    if p.back and p.tally is not None and p.tally.spent:
        payload["end"] = True
    return payload


def _closed(p: _Pass) -> list[dict[str, object]]:
    """What sessions were handed and is done, by kind."""
    names: dict[str, list[str]] = {}
    for one in (*p.closed, *(one for made in p.reckonings for one in made.closed)):
        # An item can wait on a source its own session found, and the check
        # has a line of its own.
        waits = one.kind == JobKind.WRITE_UP and one.subject in p.left.held
        if not waits and one != jobs.CHECK:
            names.setdefault(one.kind, []).append(one_line(one.subject))
    return [{"kind": kind, "names": named} for kind, named in names.items()]


def _looked_at_and_left(p: _Pass) -> list[dict[str, object]]:
    counts = Counter(one.kind for made in p.reckonings for one in made.left)
    return [{"kind": kind, "count": count} for kind, count in counts.items()]


def _set_aside(p: _Pass) -> dict[memory.Job, tuple[str, ...]]:
    """What still stands of the jobs set aside, with what each lacks."""
    made = (*p.reckonings, *([] if p.tally is None else [p.tally]))
    return {
        one: missing
        for each in made
        for one, missing in each.set_aside.items()
        if one in p.remembered.set_aside
    }


def _unwell(p: _Pass) -> bool:
    """Whether the pass itself failed, or what it did is still on this machine alone."""
    return p.failed or p.push_refused is not None


def _sections(left: Sequence[Job]) -> list[dict[str, object]]:
    """The jobs as the report lists them: a section for each kind, in the kinds' order."""
    sections: list[dict[str, object]] = []
    for kind in JobKind:
        alike = [job for job in left if job.kind is kind]
        if not alike:
            continue
        section: dict[str, object] = {
            "kind": kind.value,
            "rows": [row for job in alike for row in job.rows],
            "notes": list(dict.fromkeys(note for job in alike for note in job.notes)),
        }
        reports = [job.report for job in alike if job.report is not None]
        if reports:
            section["report"] = "\n\n".join(reports)
        sections.append(section)
    return sections


def _did(p: _Pass) -> list[str]:
    done = _said_of_lists(p)
    if p.lfs_now:
        done.append("set git-lfs up in this clone, which had no filter for the files it holds")
    done += [] if p.synced is None else _synced(p.synced)
    brought_in = _brought_in(p.inbox)
    if brought_in:
        done.append(f"brought in {kernel.plural(brought_in, 'staged file')}")
    done += [
        f"took in {kernel.code(path)} as {kernel.code(item)}" for path, item in p.taken.items()
    ]
    if p.enriched is not None and p.enriched.counts:
        counts = p.enriched.counts
        states = ", ".join(f"{count} {status}" for status, count in counts.items())
        done.append(f"fetched {kernel.plural(sum(counts.values()), 'source')}: {states}")
    done += _parked_now(p)
    if p.enriched is not None:
        done += p.enriched.did
    if p.health is not None:
        done.append(p.health)
    done += [
        f"moved a file git ignores out of the pull's way, to {kernel.code(place)}"
        for place in p.set_aside
    ]
    return [*done, *p.filed, *_committed(p)]


def _said_of_lists(p: _Pass) -> list[str]:
    """What became of the lists sessions were given, and of the work of one that is back."""
    said = []
    if p.back and p.worked_on is None:
        said.append("no list was open, so what is in the tree is taken for this session's work")
    if p.its_work is not None:
        said.append(f"committed the session's work as {kernel.code(p.its_work)}")
    # Uncommitted files are listed with every list they may belong to.
    if not any(job.kind in {JobKind.BRANCH, JobKind.LEFTOVERS} for job in p.jobs):
        times = dict.fromkeys(one.at for made in p.reckonings for one in made.unanswered)
        said += [f"the list given at {jobs.utc_minute(at)} never came back" for at in times]
    return said


def _parked_now(p: _Pass) -> list[str]:
    """Each source this pass parked, but for those a job above says it of."""
    listed = {job.subject for job in p.jobs}
    return [
        f"parked {unit['url']} of {kernel.code(unit['item'])}: {one_line(unit['reason'])}"
        for unit in (() if p.enriched is None else p.enriched.parked)
        if unit["url"] not in listed
    ]


def _synced(synced: SyncResult) -> list[str]:
    lines = []
    if synced.previous_pin is not None and synced.previous_pin != synced.pin:
        lines.append(f"took engine release {synced.pin}, from {synced.previous_pin}")
    idle = [str(one.number) for one in synced.applied if not one.report.actions]
    lines += [_migrated(one) for one in synced.applied if one.report.actions]
    if idle:
        noun = "migration" if len(idle) == 1 else "migrations"
        lines.append(f"applied {noun} {', '.join(idle)}, with nothing to change here")
    return [*lines, *filter(None, [synced.held]), *synced.filing]


def _migrated(migration: AppliedMigration) -> str:
    """What one migration did, by its first action: the sum of the rest, where it has one."""
    first, *rest = migration.report.actions
    more = f" (and {len(rest)} more)" if rest else ""
    return f"migration {migration.number}: {one_line(first)}{more}"


def _committed(p: _Pass) -> list[str]:
    if p.pushed:
        return [f"pushed {kernel.plural(p.pushed, 'commit')}"]
    if not p.committed:
        return []
    why = "not pushed" if p.seams.git.has_origin() else "and there is no origin to push to"
    return [f"made {kernel.plural(p.committed, 'commit')}, {why}"]


def _for_the_owner(p: _Pass) -> list[str]:
    return [*_for_want_of_lfs(p), *_inbox_notes(p)]


def _for_want_of_lfs(p: _Pass) -> list[str]:
    """What is committed nowhere, where no job says so: git-lfs is missing, or was given up on."""
    if not p.for_lfs or any(job.subject == jobs.GIT_LFS for job in p.jobs):
        return []
    why = (
        "git-lfs is not on this machine"
        if p.lfs is Lfs.ABSENT
        else f"git-lfs could not be set up in this clone ({p.lfs_trouble})"
    )
    return [f"{why}, so until it is these are not committed: {', '.join(p.for_lfs)}"]


def _inbox_notes(p: _Pass) -> list[str]:
    # Its one note where the origin is not on GitHub says the inbox release
    # has nowhere to be, which is true of such an instance at every run.
    on_github = github_repo(origin_url(p.instance.root) or "") is not None
    return [one_line(note) for note in p.inbox.notes] if on_github else []


def _went_wrong(p: _Pass) -> list[str]:
    release_check = None if p.synced is None else p.synced.release_check
    listed = {job.subject for job in p.jobs} | {one.subject for one in _set_aside(p)}
    return [
        *([one_line(release_check)] if release_check else []),
        *(_inbox_failure(one) for one in p.inbox.failures if f"inbox/{one.capture}" not in listed),
        *([p.lfs_trouble] if p.lfs_now and p.lfs_trouble else []),
        *(() if p.enriched is None else _troubles(p.enriched)),
        *p.wrong,
        *_unlanded(p),
    ]


def _troubles(enriched: RunResult) -> list[str]:
    """The enrich run's notes that say something went wrong, and are said nowhere else."""
    elsewhere = {*enriched.pacing, *enriched.did, *enriched.broken_notes}
    return [note for note in enriched.notes if note not in elsewhere]


def _unlanded(p: _Pass) -> list[str]:
    if p.push_refused is None:
        return []
    count = _unpushed_commits(p.instance)
    held = f"{kernel.plural(count, 'commit')} {'is' if count == 1 else 'are'}"
    return [
        (
            f"the push did not land, so {held} on this machine alone until one does: "
            f"{one_line(p.push_refused)}"
        )
    ]


def _inbox_failure(failure: InboxFailure) -> str:
    why = one_line(failure.why)
    return why if failure.capture is None else f"{kernel.code(f'inbox/{failure.capture}')}: {why}"
