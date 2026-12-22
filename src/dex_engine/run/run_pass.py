"""One pass over an instance: every step of a run that needs no judgment, in order.

Each step is a function over the pass's one state. A step that finds work
only a session can do, and that everything after it would build on, returns
the job, which ends the pass there. Everything outside the instance is
injected, so a test drives a whole pass with nothing of the world in it.

Another session may be working in the instance at the same time. Between
the check for leftovers and the last commit, the pass commits only what it
wrote itself.
"""

import contextlib
import dataclasses
import datetime
import functools
import re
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
from dex_engine.run import health, jobs, memory, state, tree
from dex_engine.run.branch import astray
from dex_engine.run.git import Change, Git, GitError, MergeOutcome, PathState, PushOutcome
from dex_engine.run.jobs import Job, JobKind, one_line
from dex_engine.run.listing import Left, what_is_left
from dex_engine.run.lock import LockHeldError, PassLock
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
    """

    instance: Instance
    seams: Seams
    lock: PassLock
    asked_to_check: bool
    remembered: memory.Memory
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
    jobs: list[Job] = field(default_factory=list)
    wrong: list[str] = field(default_factory=list)
    failed: bool = False


def run_pass(
    instance: Instance, seams: Seams, *, asked_to_check: bool = False
) -> PassResult | None:
    """Make one pass over ``instance``.

    Args:
        instance: The instance.
        seams: Everything the pass reaches outside it through.
        asked_to_check: The health check is due now, and always a job.

    Returns:
        How it ended, or ``None`` where sync re-executed the command at a
        newer release, which a test's fake alone comes back from.
    """
    try:
        lock = PassLock.take(instance.root, now=seams.now(), doing="starting")
    except LockHeldError as held:
        return PassResult(report=_busy(held), exit_code=0)
    with lock:
        p = _Pass(
            instance=instance,
            seams=seams,
            lock=lock,
            asked_to_check=asked_to_check,
            remembered=memory.read(instance.cache_dir).memory,
        )
        _take_steps(p)
        if p.resumed:
            return None
        _remember_the_check_handed_out(p)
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
                p.jobs = list(stopping)
            if stopping or p.resumed:
                return
    except Exception as e:  # noqa: BLE001 — the pass's one edge: what fails is reported, never a traceback
        broken = _state_that_broke_it(p, e)
        if broken:
            p.jobs = list(broken)
            _commit_what_it_holds(p)
        else:
            _fail(p, e)


def _begin(p: _Pass, doing: str) -> None:
    """Say what the pass does next, to whoever watches and to a second pass that finds it."""
    p.doing = doing
    p.lock.doing(doing)
    p.seams.say(doing)


# ---------------------------------------------------------------------------
# Before anything is built on: the checkout, the engine, and what was left behind
# ---------------------------------------------------------------------------


def _open_the_memory(p: _Pass) -> tuple[Job, ...]:
    """Date a memory that starts from nothing, and keep what was asked for before anything stops."""
    if p.remembered.begun is None:
        _remember(p, begun=p.seams.today())
    if p.asked_to_check:
        _remember(p, check_asked=True, check_handed=None)
    return ()


def _look_at_the_checkout(p: _Pass) -> tuple[Job, ...]:
    """Stop at a checkout captures don't arrive on, or with a merge or a rebase half done.

    Before sync, which could otherwise migrate state files that hold
    conflict markers.
    """
    _begin(p, "Looking at the checkout")
    git = p.seams.git
    wrong = astray(git, p.instance.root)
    if not wrong:
        return ()
    found = tree.uncommitted(git)
    return (
        jobs.astray(
            p.instance,
            wrong,
            found,
            hidden=tree.hidden(git, found),
            handover=p.remembered.handover,
            now=p.seams.now(),
        ),
    )


_SYNC_WRITES = frozenset(
    {
        PIN_FILE,
        "CLAUDE.md",
        ".claude/dex-contract.md",
        ".gitattributes",
        "bin/dex",
        # What it filed when a machine's switch to the shared server failed.
        f"state/{issues.MEMORY_FILE}",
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
    found = tree.uncommitted(p.seams.git)
    if not found:
        return ()
    return (
        jobs.leftovers(
            p.instance,
            found,
            hidden=tree.hidden(p.seams.git, found),
            pending=_pending(p),
            handover=p.remembered.handover,
            now=p.seams.now(),
        ),
    )


def _stop_at_anomalies(p: _Pass) -> tuple[Job, ...]:
    return tuple(jobs.anomaly(said) for said in p.remembered.anomalies)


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
    if not p.seams.git.has_origin():
        return ()
    _begin(p, "Pulling")
    p.seams.git.fetch()
    return _merge(p) or _push(p)


def _merge(p: _Pass) -> tuple[Job, ...]:
    merge = p.seams.git.merge()
    p.set_aside += merge.set_aside
    if merge.outcome is not MergeOutcome.CONFLICTED:
        return ()
    if _COMPILED.issuperset(merge.conflicts) and _recompiled(p.instance):
        p.seams.git.finish_merge("merge: the map and index compiled afresh", sorted(_COMPILED))
        return ()
    return (jobs.conflict(merge.conflicts),)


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
    return _unreadable_state(p)


def _unreadable_state(p: _Pass) -> tuple[Job, ...]:
    return tuple(jobs.unreadable_state(one) for one in state.unreadable(p.instance))


def _pending(p: _Pass) -> list[Directive]:
    return directives.pending(p.instance.root, p.seams.shipped)


def _stop_at_a_directive(p: _Pass) -> tuple[Job, ...]:
    """The first pending one: the pull may have brought another machine's record of it."""
    _begin(p, "Checking for directives")
    return tuple(jobs.directive(one) for one in _pending(p)[:1])


def _bring_in_staged_files(p: _Pass) -> tuple[Job, ...]:
    """Bring staged files in, and push them at once: their release copies are gone.

    Left where they are while no push lands, or this machine would hold the
    only copies.
    """
    _begin(p, "Bringing in staged files")
    if p.push_refused is not None:
        waiting = sum(map(_still_staged, p.instance.inbox_dir.glob("*.md")))
        if waiting:
            p.wrong.append(
                f"{kernel.plural(waiting, 'staged file')} not brought in, because none is "
                "until a push lands"
            )
        return ()
    p.inbox = reconcile(p.instance, p.seams.github)
    p.jobs += _lost_files(p)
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
            _take_in(p, capture, path)
    return ()


def _still_staged(capture: Path) -> bool:
    """Whether the capture's file is still on the inbox release, for the next run to fetch."""
    try:
        fields, _ = parse_capture(capture.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return "asset" in fields and "media" not in fields


def _take_in(p: _Pass, capture: Path, path: str) -> None:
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
        p.jobs.append(jobs.refused_capture(p.instance, path, str(e)))
        return
    p.held.update((str(item_path(p.instance, item.id).relative_to(p.instance.root)), path))
    p.taken[path] = item.id
    capture.unlink()


def _context(p: _Pass) -> RunContext:
    """The enrich run's context, built the first time a step needs it."""
    if p.context is None:
        p.context = p.seams.context()
    return p.context


_ENRICH_STATE = frozenset({"state/enrichment-ledger.jsonl", f"state/{issues.MEMORY_FILE}"})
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
    a session logs it or it comes back needing none. It waits on the jobs
    still listed by now, so one taken off the list before this step, because
    nobody can finish it, holds no check up.
    """
    today = p.seams.today()
    logged = health.lint_days(p.instance, today=today)
    judged = max(logged, default=None)
    _settle_the_check_handed_out(p, logged, today)
    owed = p.remembered.check_asked or p.remembered.check_handed is not None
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
    why = _why_judge(p, outcome, judged)
    if why:
        p.jobs.append(jobs.health_check(outcome, why=why))
    else:
        _remember(p, last_mechanical_check=today, check_handed=None)
        p.health = "ran the health check: nothing failing, and nothing new to judge"
    return ()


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
        _remember(p, check_asked=False, check_handed=None)


def _logged_since(logged: Sequence[datetime.date], day: datetime.date) -> int:
    return sum(one >= day for one in logged)


def _remember_the_check_handed_out(p: _Pass) -> None:
    """Keep the day a check was first given to a session: a list that goes out, never one lost."""
    given = any(job.kind is JobKind.CHECK for job in p.jobs)
    if given and p.remembered.check_handed is None:
        today = p.seams.today()
        lines = _logged_since(health.lint_days(p.instance, today=today), today)
        _remember(p, check_handed=memory.HandedCheck(day=today, lines=lines))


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


def _why_judge(p: _Pass, outcome: LintOutcome, judged: datetime.date | None) -> str:
    """Why this check needs a session, or nothing when the code's part was all of it."""
    if outcome.exit_code:
        return kernel.plural(len(outcome.failures), "failure")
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
    if p.enriched is not None:
        p.left = what_is_left(_context(p), p.enriched)
    p.jobs += p.left.jobs
    return ()


def _push_the_rest(p: _Pass) -> tuple[Job, ...]:
    if not p.seams.git.unpushed():
        return ()
    _begin(p, "Pushing")
    return _push(p)


_STEPS: tuple[Callable[[_Pass], tuple[Job, ...]], ...] = (
    _open_the_memory,
    _look_at_the_checkout,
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
    if not p.held:
        return
    body = "\n".join(f"- {one}" for one in named)
    if p.seams.git.commit("\n\n".join(filter(None, (subject, body))), sorted(p.held)) is not None:
        p.committed += 1
    p.held.clear()


def _remember(p: _Pass, **said: object) -> None:
    p.remembered = dataclasses.replace(p.remembered, **said)
    memory.write(p.instance.cache_dir, p.remembered)


# What the engine raises with a message of its own: state that won't read, a
# git or network that won't answer. Anything else is a defect.
_STATED = (OSError, ValueError, RuntimeError)


def _state_that_broke_it(p: _Pass, e: Exception) -> tuple[Job, ...]:
    """The state files that will not read, when they can be why a step failed."""
    if isinstance(e, GitError) or not isinstance(e, _STATED):
        return ()
    try:
        return _unreadable_state(p)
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


def _file(p: _Pass, e: Exception) -> list[str]:
    """File a crash upstream, as an enrich run files a source's; what the filer did."""
    try:
        enabled = Config.load(p.instance.config_path).report_issues
    except (OSError, ValueError) as unread:
        # Whether the owner wants it filed can't be told.
        return [f"the error below was not filed: {one_line(str(unread))}"]
    p.held.add(f"state/{issues.MEMORY_FILE}")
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


def _busy(held: LockHeldError) -> str:
    holder = held.holder
    said = {} if holder is None else {"since": jobs.utc_minute(holder.since), "doing": holder.doing}
    return surfaces.render("run-report", {"busy": said})


def _payload(p: _Pass) -> dict[str, object]:
    payload: dict[str, object] = {
        "jobs": _sections(p.jobs),
        "did": _did(p),
        "waiting": [{"on": wait.on, "count": len(wait.urls)} for wait in p.left.waits],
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
    return payload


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
            "notes": [note for job in alike for note in job.notes],
        }
        reports = [job.report for job in alike if job.report is not None]
        if reports:
            section["report"] = "\n\n".join(reports)
        sections.append(section)
    return sections


def _did(p: _Pass) -> list[str]:
    done = [] if p.synced is None else _synced(p.synced)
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
    return [*done, *_committed(p)]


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
    # Its one note where the origin is not on GitHub says the inbox release
    # has nowhere to be, which is true of such an instance at every run.
    on_github = github_repo(origin_url(p.instance.root) or "") is not None
    return [one_line(note) for note in p.inbox.notes] if on_github else []


def _went_wrong(p: _Pass) -> list[str]:
    release_check = None if p.synced is None else p.synced.release_check
    listed = {job.subject for job in p.jobs if job.kind is JobKind.CAPTURE}
    return [
        *([one_line(release_check)] if release_check else []),
        *(_inbox_failure(one) for one in p.inbox.failures if f"inbox/{one.capture}" not in listed),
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
