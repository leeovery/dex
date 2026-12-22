"""Tests for run/run_pass.py: whole passes, over real git and with fakes for the world.

``dex`` is an instance up to date with its origin, a bare repository beside
it, its health checked yesterday, so a pass over it as it stands finds
nothing. ``phone`` is another clone of the origin: whatever moves it.
"""

import dataclasses
import datetime
import functools
import json
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from dex_engine import new
from dex_engine.capabilities import Capabilities
from dex_engine.directives import append_done
from dex_engine.directives import log_path as directives_log
from dex_engine.gitread import git_output
from dex_engine.instance_map import write_map
from dex_engine.migrations import AppliedMigration
from dex_engine.pipeline.issues import MEMORY_FILE
from dex_engine.pipeline.types import (
    Config,
    Content,
    Instance,
    MigrationReport,
    Need,
    NeedsCapability,
    Refused,
    Skipped,
    Status,
)
from dex_engine.run import memory
from dex_engine.run.git import Git, Push, PushOutcome
from dex_engine.run.jobs import JobKind
from dex_engine.run.lock import PassLock
from dex_engine.run.run_pass import PassResult, Seams, run_pass
from dex_engine.sync import PIN_FILE, run_sync, write_pin
from tests.conftest import FakeDriver
from tests.directives.conftest import make_directive
from tests.pipeline.test_issues import FakeGh
from tests.pipeline.test_run import make_ctx
from tests.test_inbox import ASSET_URL, NAME, REL, FakeGithub
from tests.test_sync import commit_for, listing_for, make_channel

TEMPLATE = Path(__file__).parents[2] / "instance"
NOW = datetime.datetime(2026, 12, 22, 5, 41, tzinfo=datetime.UTC)
TODAY = NOW.date()
YESTERDAY = TODAY - datetime.timedelta(days=1)
VERSION = "0.3.0"
PIN = f"v{VERSION}"
QUIET = "Nothing left to do.\n"
PAGE = "wiki/topics/renewals.md"


def on(day: datetime.date) -> str:
    return f"{day.isoformat()}T05:41:00+00:00"


def nothing_to_switch(
    root: Path,  # noqa: ARG001 — the seam's own names
    *,
    engine_version: str,  # noqa: ARG001
    now: Callable[[], datetime.datetime],  # noqa: ARG001
) -> None:
    return None


class World:
    """The instance, and everything outside it a pass reaches, each part a test may change."""

    def __init__(self, root: Path, own_git: Callable[..., None]) -> None:
        self.instance = Instance(root=root)
        self.root = root
        self.own_git = own_git
        self.driver = FakeDriver()
        self.github = FakeGithub()
        self.gh = FakeGh()
        self.said: list[str] = []
        self.tag = PIN
        self.applied: list[AppliedMigration] = []
        self.shipped = []
        self.while_syncing: Callable[[], object] = lambda: None
        self.capabilities: Capabilities | None = None
        self.executed: list[list[str]] = []

    def seams(self, *, previous_pin: str | None = None, flags: tuple[str, ...] = ()) -> Seams:
        channel, calls = make_channel(listing_for(self.tag))
        self.executed = calls["exec"]

        def migrate(_root: Path) -> list[AppliedMigration]:
            self.while_syncing()
            return self.applied

        return Seams(
            git=Git(self.root, sleep=lambda _seconds: None),
            sync=functools.partial(
                run_sync,
                self.instance,
                running_version=VERSION,
                today=lambda: TODAY,
                now=lambda: NOW,
                channel=channel,
                echo=self.said.append,
                template=TEMPLATE,
                previous_pin=previous_pin,
                resume=("dex-run", *flags),
                migrate=migrate,
                shipped=self.shipped,
                switch=nothing_to_switch,
                gh=self.gh,
            ),
            github=dataclasses.replace(self.github.seams(), git=self.inbox_git),
            context=lambda: make_ctx(
                self.instance,
                self.driver,
                config=Config.load(self.instance.config_path),
                today=lambda: TODAY,
                now=lambda: NOW,
                gh=self.gh,
                capabilities=self.capabilities,
            ),
            now=lambda: NOW,
            today=lambda: TODAY,
            engine_version=VERSION,
            gh=self.gh,
            say=self.said.append,
            shipped=self.shipped,
            template=TEMPLATE,
        )

    def inbox_git(self, args: list[str]) -> tuple[int, str]:
        """The inbox's git: real where it stages, with every file staged as an LFS pointer."""
        if args[0] == "add":
            self.own_git(self.root, *args)
        return self.github.git(args)

    def run(self, seams: Seams | None = None, **how) -> PassResult:
        result = run_pass(self.instance, seams or self.seams(), **how)
        assert result is not None
        return result

    # -- what a test looks at ------------------------------------------------

    def git(self, *args: str) -> str:
        printed = git_output(self.root, args)
        assert printed is not None, f"git {args} did not answer"
        return printed.strip()

    @property
    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    @property
    def dirty(self) -> str:
        return self.git("status", "--porcelain", "--untracked-files=all")

    def files_in(self, commit: str = "HEAD") -> dict[str, str]:
        lines = self.git("show", "--no-renames", "--format=", "--name-status", commit)
        return {path: how for how, path in (line.split("\t") for line in lines.splitlines())}

    def subjects(self, count: int) -> list[str]:
        return self.git("log", f"-{count}", "--format=%s").splitlines()

    def pushed(self) -> bool:
        return (
            git_output(self.root.parent / "origin.git", ["rev-parse", "main"]) == self.head + "\n"
        )

    # -- what a test changes -------------------------------------------------

    def write(self, path: str, text: str) -> None:
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text(text)

    def commit(self, message: str, *, push: bool = True) -> None:
        self.own_git(self.root, "add", "-A")
        self.own_git(self.root, "commit", "-q", "-m", message)
        if push:
            self.own_git(self.root, "push", "-q", "origin", "main")

    def capture(self, text: str, name: str = "20261222-050000.md") -> str:
        self.write(f"inbox/{name}", text)
        self.commit("capture")
        return f"inbox/{name}"

    def record_seen(self, item: str) -> None:
        """Leave ``item`` as a session that wrote it up does."""
        digest = f"---\nid: {item}\ndate: 2026-12-22\nsignal: high\ntopics: [renewals]\n---\n- A.\n"
        self.write(f"state/digests/{item}.md", digest)
        with self.instance.passes_path.open("a") as passes:
            passes.write(json.dumps({"stage": "digest", "item": item, "date": on(TODAY)[:10]}))
            passes.write("\n")


class Phone:
    """Another clone of the origin."""

    def __init__(self, root: Path, own_git: Callable[..., None]) -> None:
        self.root = root
        self.own_git = own_git

    def push(self, path: str, text: str) -> None:
        self.own_git(self.root, "pull", "-q")
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text(text)
        self.own_git(self.root, "add", "-A")
        self.own_git(self.root, "commit", "-q", "--author=James Carter <j@example.com>", "-m", path)
        self.own_git(self.root, "push", "-q")


@pytest.fixture
def dex(tmp_path: Path, own_git: Callable[..., None], monkeypatch: pytest.MonkeyPatch) -> World:
    # A machine with no chat client: an empty home, and only git on the PATH.
    git = shutil.which("git")
    assert git is not None
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "git").symlink_to(git)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "home"))
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_DATE", on(YESTERDAY))
    (tmp_path / "gitconfig").write_text(
        "[user]\n\tname = Sarah Collins\n\temail = sarah@example.com\n"
        "[init]\n\tdefaultBranch = main\n"
    )
    root = tmp_path / "notes"
    new.scaffold(
        root,
        run=lambda args, cwd: own_git(cwd, *args[1:]) if args[1] == "init" else None,
        template=TEMPLATE,
        shipped=[],
        version=lambda: VERSION,
    )
    world = World(root, own_git)
    world.write("lens.md", "# notes\n\n## Reads for\n- What customers ask for.\n")
    world.write("wiki/log.md", f"# Ops log\n\n## [{YESTERDAY}] lint | nothing to repair\n")
    write_pin(root, PIN, commit_for(PIN))
    write_map(world.instance)
    world.commit("New dex", push=False)
    own_git(tmp_path, "clone", "-q", "--bare", str(root), "origin.git")
    own_git(root, "remote", "add", "origin", str(tmp_path / "origin.git"))
    own_git(root, "push", "-q", "-u", "origin", "main")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_DATE", on(TODAY))
    return world


@pytest.fixture
def phone(tmp_path: Path, dex: World, own_git: Callable[..., None]) -> Phone:
    own_git(tmp_path, "clone", "-q", "origin.git", "phone")
    return Phone(dex.root.parent / "phone", own_git)


def kinds(result: PassResult) -> list[JobKind]:
    return [job.kind for job in result.jobs]


class TestQuiet:
    def test_a_pass_with_nothing_to_do_changes_nothing_and_says_one_line(self, dex):
        before = (dex.head, (dex.root / "wiki/log.md").read_text())
        assert dex.run() == PassResult(report=QUIET, exit_code=0)
        assert (dex.head, (dex.root / "wiki/log.md").read_text()) == before
        assert dex.dirty == ""

    def test_progress_is_a_line_as_each_step_begins(self, dex):
        dex.run()
        assert dex.said == [
            "Looking at the tree",
            "Syncing the engine",
            "Looking for work left uncommitted",
            "Pulling",
            "Checking for directives",
            "Bringing in staged files",
            "Taking in captures",
            "Fetching sources",
            "Compiling the map",
            "Listing what is left",
        ]

    @pytest.mark.parametrize(
        "outcome",
        [NeedsCapability(need=Need.TRANSCRIBE), Refused(evidence="busy")],
        ids=["no-provider", "backing-off"],
    )
    def test_what_the_engine_retries_itself_keeps_it_to_the_line(self, dex, outcome):
        dex.driver = FakeDriver(fetch_fn=lambda _unit: outcome)
        dex.capture("https://example.test/episode\n")
        assert dex.run().jobs == ()
        assert dex.run().report == (
            "Nothing left to do; 1 source waits on the engine's own retries.\n"
        )

    def test_an_instance_with_no_origin_is_quiet_too(self, dex, own_git):
        own_git(dex.root, "remote", "remove", "origin")
        assert dex.run().report == QUIET

    def test_a_second_pass_says_one_is_working_and_does_nothing(self, dex):
        with PassLock.take(dex.root, now=NOW, doing="Fetching sources"):
            result = dex.run()
        assert result.exit_code == 0
        assert result.report == (
            "Another run is already working in this instance, since 2026-12-22 05:41 UTC "
            "(Fetching sources), so this one did nothing.\n"
        )
        assert dex.said == []


class TestCaptures:
    def test_one_becomes_an_item_and_a_write_up_in_one_pushed_commit(self, dex, phone):
        phone.push("inbox/20261222-050000.md", "Renewals slip when the invoice is late.\n")
        result = dex.run()
        [job] = result.jobs
        item = f"corpus/2026/{job.subject}.md"
        assert job.kind is JobKind.WRITE_UP
        assert job.subject.startswith("2026-12-22-renewals-slip-when-the-invoice-is-late-")
        assert dex.files_in() == {item: "A", "inbox/20261222-050000.md": "D"}
        assert dex.git("log", "-1", "--format=%B") == (f"run: take in 1 capture\n\n- {job.subject}")
        assert "shared_by: James Carter\n" in (dex.root / item).read_text()
        assert dex.pushed()
        assert dex.dirty == ""
        assert f"- took in `inbox/20261222-050000.md` as `{job.subject}`" in result.report
        assert "- pushed 1 commit" in result.report

    def test_what_was_fetched_for_it_goes_in_the_same_commit(self, dex):
        dex.capture("https://example.test/pricing\n")
        result = dex.run()
        [job] = result.jobs
        assert job.rows == ({"name": job.subject, "details": ["1 new enrichment file"]},)
        assert {path.split("/")[0]: how for path, how in dex.files_in().items()} == {
            "corpus": "A",
            "enrichment": "A",
            "inbox": "D",
            "state": "A",
        }
        assert "- fetched 1 source: 1 done" in result.report

    def test_an_item_nobody_wrote_up_is_listed_again(self, dex):
        dex.capture("https://example.test/pricing\n")
        first = dex.run()
        head = dex.head
        again = dex.run()
        assert [(job.kind, job.subject, job.fingerprint) for job in again.jobs] == [
            (job.kind, job.subject, job.fingerprint) for job in first.jobs
        ]
        assert dex.head == head
        dex.record_seen(first.jobs[0].subject)
        dex.commit("digest")
        assert dex.run().report == QUIET

    def test_an_item_still_owed_a_source_is_no_write_up(self, dex):
        def fetch(unit):
            if "walled" in unit.url:
                return Refused(evidence="a paywall", permanent=True)
            return Content(meta={"title": "Pricing"}, body="What a renewal costs. " * 30)

        dex.driver = FakeDriver(fetch_fn=fetch)
        dex.capture("https://example.test/pricing and https://example.test/walled\n")
        result = dex.run()
        [job] = result.jobs
        assert (job.kind, job.subject) == (JobKind.PARKED, "https://example.test/walled")
        assert "### Judge what is parked — 1 source" in result.report

    def test_one_that_cannot_become_an_item_is_a_job_and_stops_no_other(self, dex):
        dex.write("inbox/20261222-040000.md", "---\nmedia: notes/a.pdf\n---\n")
        dex.capture("Renewals slip.\n")
        result = dex.run()
        assert kinds(result) == [JobKind.CAPTURE, JobKind.WRITE_UP]
        assert result.jobs[0].subject == "inbox/20261222-040000.md"
        assert "is not a media/<id>/<name> path" in result.report
        assert (dex.root / "inbox/20261222-040000.md").exists()
        assert not (dex.root / "inbox/20261222-050000.md").exists()
        assert result.exit_code == 0

    def test_one_that_will_not_read_is_named_once(self, dex):
        (dex.root / "inbox/20261222-040000.md").write_bytes(b"\xff\xfe raw bytes")
        dex.commit("capture")
        result = dex.run()
        assert kinds(result) == [JobKind.CAPTURE]
        assert result.report.count("20261222-040000.md") == 1

    def test_one_another_session_has_not_committed_yet_is_left_to_it(self, dex):
        def capturing() -> str:
            dex.write("inbox/20261222-054100-ab12.md", "Half way through capturing.\n")
            return "tok"

        seams = dex.seams()
        result = dex.run(
            dataclasses.replace(seams, github=dataclasses.replace(seams.github, token=capturing))
        )
        assert result.report == QUIET
        assert dex.dirty == "?? inbox/20261222-054100-ab12.md"


class TestStagedFiles:
    @pytest.fixture
    def staged(self, dex: World) -> World:
        dex.capture(f"---\nasset: {ASSET_URL}\nname: {NAME}\n---\n\nThe signed renewal.\n")
        return dex

    def test_they_are_committed_and_pushed_before_anything_else(self, staged):
        at_the_next_step: list[bool] = []

        def context():
            at_the_next_step.append(staged.pushed() and staged.dirty == "")
            return staged.seams().context()

        result = staged.run(dataclasses.replace(staged.seams(), context=context))
        assert at_the_next_step == [True]
        assert staged.github.deleted == [ASSET_URL]
        assert staged.subjects(2) == ["run: take in 1 capture", "inbox: 1 staged file brought in"]
        assert staged.files_in("HEAD~1") == {REL: "A", "inbox/20261222-050000.md": "M"}
        assert "- brought in 1 staged file" in result.report

    def test_they_are_pushed_though_github_then_dropped_out(self, staged):
        api = staged.github.api

        def dropping(url, token, method="GET", data=None):
            if "/releases/tags/" in url:
                raise OSError("network is down")
            return api(url, token, method, data)

        seams = staged.seams()
        result = staged.run(
            dataclasses.replace(seams, github=dataclasses.replace(seams.github, api=dropping))
        )
        assert staged.files_in("HEAD~1") == {REL: "A", "inbox/20261222-050000.md": "M"}
        assert staged.pushed()
        assert "- network is down" in result.report
        assert result.exit_code == 1
        # What came of the files is still listed, for the session to do.
        assert JobKind.WRITE_UP in kinds(result)

    def test_one_that_would_not_come_is_said_and_no_job(self, staged):
        staged.github.asset_status = 500
        result = staged.run()
        assert result.jobs == ()
        assert result.exit_code == 0
        assert "- `inbox/20261222-050000.md`: asset lookup returned 500" in result.report
        assert (staged.root / "inbox/20261222-050000.md").exists()

    def test_no_sign_in_is_a_failure_and_the_rest_still_runs(self, staged):
        staged.write("inbox/20261222-050100.md", "Renewals slip.\n")
        staged.commit("capture")
        seams = staged.seams()
        result = staged.run(
            dataclasses.replace(seams, github=dataclasses.replace(seams.github, token=lambda: None))
        )
        assert result.exit_code == 1
        assert "need GitHub auth" in result.report
        assert kinds(result) == [JobKind.WRITE_UP]


class TestTheInboxsNotes:
    @staticmethod
    def stray() -> dict[str, object]:
        return {"id": 5, "name": "stray.png", "size": 7, "url": f"{ASSET_URL}5"}

    @pytest.fixture
    def on_github(self, dex: World, own_git: Callable[..., None]) -> World:
        """The instance with its origin on GitHub, which git reads from the disk."""
        url = "git@github.com:owner/instance.git"
        real = str(dex.root.parent / "origin.git")
        own_git(dex.root, "remote", "set-url", "origin", url)
        own_git(dex.root, "config", f"url.{real}.insteadOf", url)
        return dex

    def test_what_the_owner_may_act_on_is_passed_on(self, on_github):
        on_github.github.assets = [self.stray()]
        result = on_github.run()
        assert "### For the owner\n\n- 1 asset(s) on the inbox release" in result.report
        assert result.exit_code == 0

    def test_an_origin_that_is_not_on_github_has_no_release_to_speak_of(self, dex):
        dex.github.assets = [self.stray()]
        assert dex.run().report == QUIET


class TestLeftovers:
    def test_they_stop_the_pass_and_nothing_after_runs(self, dex, phone):
        phone.push("inbox/20261222-050000.md", "Renewals slip.\n")
        dex.write(PAGE, "Half a page.\n")
        head = dex.head
        result = dex.run()
        [job] = result.jobs
        assert job.kind is JobKind.LEFTOVERS
        assert f"- **{PAGE}** · `untracked` · changed " in result.report
        assert "- it is 2026-12-22 05:41 UTC now" in result.report
        assert dex.said[-1] == "Looking for work left uncommitted"
        assert dex.head == head
        assert dex.dirty == f"?? {PAGE}"

    def test_a_dead_runs_file_the_owner_ignores_everywhere_is_one(self, dex, own_git, tmp_path):
        (tmp_path / "excludes").write_text("*.zip\n.idea\n")
        own_git(dex.root, "config", "--global", "core.excludesFile", str(tmp_path / "excludes"))
        dex.write("media/ab12cd/a.zip", "zip")
        dex.write("wiki/.idea", "the editor's")
        [job] = dex.run().jobs
        assert [row["name"] for row in job.rows] == ["media/ab12cd/a.zip"]

    def test_they_say_which_directive_and_which_list_they_may_belong_to(self, dex):
        dex.shipped = [make_directive(4, intent="rehome the scope")]
        memory.write(
            dex.instance.cache_dir,
            memory.Memory(
                handover=memory.Handover(
                    at=NOW - datetime.timedelta(hours=3),
                    jobs=(memory.Job(kind="write-up", subject="an-item", fingerprint="a1"),),
                )
            ),
        )
        dex.write(PAGE, "Half a page.\n")
        report = dex.run().report
        assert "- directive 4 is pending: rehome the scope" in report
        assert "- a list given at 2026-12-22 02:41 UTC never came back: write-up an-item" in report

    def test_a_merge_left_part_way_is_found_before_sync(self, dex, phone, own_git):
        dex.write("lens.md", "Ours.\n")
        dex.commit("ours", push=False)
        phone.push("lens.md", "Theirs.\n")
        with pytest.raises(Exception, match="merge"):
            own_git(dex.root, "pull", "-q", "--no-rebase")
        result = dex.run()
        [job] = result.jobs
        assert job.kind is JobKind.LEFTOVERS
        assert "- **lens.md** · `unmerged`" in result.report
        assert "- a merge is in progress" in result.report
        assert dex.said == ["Looking at the tree"]


class TestSync:
    def test_exactly_what_it_changed_is_committed(self, dex):
        dex.write(PAGE, "Half a page.\n")
        dex.write("state/passes.jsonl", "{}\n")
        (dex.root / "bin/dex").write_text("an old shim\n")
        (dex.root / ".gitattributes").unlink()
        dex.commit("an older engine's files, and a page")
        dex.write(PAGE, "Another half.\n")
        dex.write("state/passes.jsonl", "{}\n{}\n")
        dex.write("state/config.json", '{"internal_domains": ["example.test"]}\n')
        dex.while_syncing = lambda: dex.write("state/passes.jsonl", "")
        result = dex.run()
        assert dex.subjects(1) == ["sync: engine v0.3.0"]
        assert dex.files_in() == {
            "bin/dex": "M",
            ".gitattributes": "A",
            "state/passes.jsonl": "M",
        }
        [job] = result.jobs
        assert [row["name"] for row in job.rows] == ["state/config.json", PAGE]

    def test_the_pin_a_re_executed_pass_starts_with_is_syncs(self, dex):
        dex.tag = "v0.3.1"
        write_pin(dex.root, "v0.3.1", commit_for("v0.3.1"))
        result = dex.run(dex.seams(previous_pin="v0.3.0"))
        assert dex.subjects(1) == ["sync: engine v0.3.1"]
        assert dex.files_in() == {PIN_FILE: "M"}
        assert "- took engine release v0.3.1, from v0.3.0" in result.report
        assert dex.pushed()

    def test_a_new_release_resumes_the_command_with_its_flags(self, dex):
        dex.tag = "v0.4.0"
        head = dex.head
        seams = dex.seams(flags=("--check",))
        assert run_pass(dex.instance, seams, asked_to_check=True) is None
        [argv] = dex.executed
        assert argv[-4:] == ["dex-run", "--check", "--previous-pin", "v0.3.0"]
        assert dex.head == head
        assert "Pulling" not in dex.said

    def test_instructions_it_replaced_are_named_to_read_again(self, dex):
        dex.write(".claude/dex-contract.md", "An older contract.\n")
        dex.commit("an older engine's contract")
        result = dex.run()
        assert "### Read these again: sync replaced them\n\n- .claude/dex-contract.md\n" in (
            result.report
        )

    def test_what_a_migration_left_stops_every_pass_until_closed(self, dex):
        dex.applied = [
            AppliedMigration(
                number=22,
                intent="tidy the ledger",
                report=MigrationReport(
                    actions=[],
                    skipped=[Skipped(what="state/passes.jsonl:4", why="names no item")],
                    anomalies=["two items share an id"],
                ),
            )
        ]
        said = [
            "migration 22 skipped state/passes.jsonl:4: names no item",
            "migration 22: two items share an id",
        ]
        assert [job.subject for job in dex.run().jobs] == said
        dex.applied = []
        result = dex.run()
        assert [(job.kind, job.subject) for job in result.jobs] == [
            (JobKind.ANOMALY, line) for line in said
        ]
        assert "Pulling" not in dex.said

    def test_an_unanswered_release_check_is_said_and_stops_nothing(self, dex):
        channel, _ = make_channel(fail=True)
        seams = dex.seams()
        result = dex.run(
            dataclasses.replace(seams, sync=functools.partial(seams.sync, channel=channel))
        )
        assert "- release check failed (offline)" in result.report
        assert result.exit_code == 0


class TestPull:
    def test_a_conflict_in_a_page_stops_the_pass_mid_merge(self, dex, phone):
        phone.push(PAGE, "Theirs.\n")
        dex.write(PAGE, "Ours.\n")
        dex.commit("ours", push=False)
        result = dex.run()
        [job] = result.jobs
        assert (job.kind, job.rows) == (JobKind.CONFLICT, ({"name": PAGE},))
        assert dex.said[-1] == "Pulling"
        assert Git(dex.root).merging()

    def test_one_only_in_what_is_compiled_is_settled_by_compiling(self, dex, phone):
        phone.push("wiki/index.md", "# Index\n\nTheirs.\n")
        dex.write("wiki/index.md", "# Index\n\nOurs.\n")
        dex.write("state/map.json", "{}\n")
        dex.commit("ours", push=False)
        result = dex.run()
        assert result.jobs == ()
        assert dex.dirty == ""
        assert dex.pushed()
        assert len(dex.git("log", "-1", "--format=%P").split()) == 2
        for path in ("wiki/index.md", "state/map.json"):
            now = (dex.root / path).read_text()
            write_map(dex.instance)
            assert (dex.root / path).read_text() == now

    def test_commits_an_earlier_run_could_not_push_are_pushed(self, dex):
        dex.write(PAGE, "A page.\n")
        dex.commit("an earlier run's", push=False)
        # Pushed as the pass pulls, so a pass that stops after it pushes them too.
        dex.shipped = [make_directive(1)]
        result = dex.run()
        assert kinds(result) == [JobKind.DIRECTIVE]
        assert "- pushed 1 commit" in result.report
        assert dex.pushed()

    def test_no_network_ends_the_pass_with_what_it_had_committed(self, dex, own_git):
        dex.write("bin/dex", "an old shim\n")
        dex.write("inbox/20261222-050000.md", "Renewals slip.\n")
        dex.commit("an older engine's files")
        own_git(dex.root, "remote", "set-url", "origin", str(dex.root.parent / "nowhere.git"))
        result = dex.run()
        assert result.exit_code == 1
        assert result.jobs == ()
        assert dex.subjects(1) == ["sync: engine v0.3.0"]
        assert "- Pulling: git fetch: " in result.report
        assert "- made 1 commit, not pushed" in result.report
        assert (dex.root / "inbox/20261222-050000.md").exists()
        assert dex.gh.calls == []

    def test_a_push_the_remote_refused_is_made_again_over_what_landed(self, dex, phone):
        def fetch(_unit):
            phone.push("inbox/20261222-054200.md", "Captured while the run was fetching.\n")
            return Content(meta={"title": "Pricing"}, body="What a renewal costs. " * 30)

        dex.driver = FakeDriver(fetch_fn=fetch)
        dex.capture("https://example.test/pricing\n")
        result = dex.run()
        assert result.exit_code == 0
        assert dex.pushed()
        assert (dex.root / "inbox/20261222-054200.md").exists()
        assert kinds(result) == [JobKind.WRITE_UP]

    def test_a_remote_that_never_stops_moving_ends_the_pass(self, dex):
        pushes: list[Push] = []

        class Contended(Git):
            def push(self) -> Push:
                pushes.append(Push(outcome=PushOutcome.MOVED, said="fetch first"))
                return pushes[-1]

        dex.capture("Renewals slip.\n")
        result = dex.run(dataclasses.replace(dex.seams(), git=Contended(dex.root)))
        assert len(pushes) == 4
        assert result.exit_code == 1
        assert "- Pushing: git push: fetch first" in result.report
        # The commit stands, and so does the work it leaves.
        assert dex.subjects(1) == ["run: take in 1 capture"]
        assert kinds(result) == [JobKind.WRITE_UP]

    def test_a_conflict_met_while_pushing_is_the_one_job(self, dex, phone):
        def fetch(_unit):
            phone.push("lens.md", "Theirs.\n")
            dex.write("lens.md", "Ours.\n")
            dex.own_git(dex.root, "commit", "-q", "-m", "ours", "lens.md")
            return Content(meta={"title": "Pricing"}, body="What a renewal costs. " * 30)

        dex.driver = FakeDriver(fetch_fn=fetch)
        dex.capture("https://example.test/pricing\n")
        assert kinds(dex.run()) == [JobKind.CONFLICT]

    def test_a_file_moved_out_of_its_way_is_named(self, dex, phone, tmp_path, own_git):
        (tmp_path / "excludes").write_text("*.zip\n")
        own_git(dex.root, "config", "--global", "core.excludesFile", str(tmp_path / "excludes"))
        dex.write("raw.zip", "the owner's")
        phone.own_git(phone.root, "config", "core.excludesFile", "/dev/null")
        phone.push("raw.zip", "the other machine's")
        report = dex.run().report
        [line] = [line for line in report.splitlines() if "out of the pull's way" in line]
        assert "`cache/set-aside/" in line
        assert "/raw.zip`" in line

    def test_a_checkout_with_no_branch_is_refused_before_sync(self, dex, own_git):
        own_git(dex.root, "checkout", "-q", "--detach")
        result = dex.run()
        assert result.exit_code == 1
        assert "no branch is checked out. A run commits and pushes its own branch" in result.report
        assert dex.said == ["Looking at the tree"]


class TestDirectives:
    def test_the_first_pending_one_stops_the_pass_before_any_content(self, dex):
        dex.shipped = [make_directive(1), make_directive(2, intent="rewrite the README")]
        append_done(directives_log(dex.root), number=1, engine=VERSION, date=TODAY)
        dex.capture("Renewals slip.\n")
        result = dex.run()
        [job] = result.jobs
        assert (job.kind, job.subject) == (JobKind.DIRECTIVE, "2")
        assert "- **directive 2**\n  ↳ rewrite the README" in result.report
        assert (dex.root / "inbox/20261222-050000.md").exists()

    def test_one_another_machine_performed_is_not_performed_again(self, dex, phone):
        dex.shipped = [make_directive(1)]
        record = {"number": 1, "engine": VERSION, "date": TODAY.isoformat()}
        phone.push("state/directives.jsonl", json.dumps(record) + "\n")
        assert dex.run().jobs == ()


class TestAnotherSession:
    def test_what_it_writes_during_the_pass_stays_out_of_the_commit(self, dex):
        theirs = {
            PAGE: "A page being written.\n",
            "state/digests/2026-12-01-a-call-ab12cd.md": "half a digest\n",
            "state/taxonomy.json": '{"topics": {}, "entities": {}}\n',
            "state/passes.jsonl": "{}\n",
            "enrichment/2026-12-01-a-call-ab12cd/media-0.md": "A chart.\n",
            "corpus/2026/2026-12-01-a-call-ab12cd.md": "half an item\n",
            "inbox/20261222-054200-ab12.md": "Half way through capturing.\n",
        }

        def fetch(_unit):
            for path, text in theirs.items():
                dex.write(path, text)
            return Content(meta={"title": "Pricing"}, body="What a renewal costs. " * 30)

        dex.driver = FakeDriver(fetch_fn=fetch)
        dex.capture("https://example.test/pricing\n")
        dex.run()
        committed = dex.files_in()
        assert not committed.keys() & theirs.keys()
        assert "inbox/20261222-050000.md" in committed
        assert sorted(line[3:] for line in dex.dirty.splitlines()) == sorted(theirs)

    def test_a_page_it_is_editing_is_not_swept_in_by_the_check(self, dex):
        page = "---\ntopic: renewals\nitems: 9\n---\n\n# Renewals\n"
        topics = {"renewals": {"items": []}, "invoices": {"items": []}}
        dex.write("state/taxonomy.json", json.dumps({"topics": topics, "entities": {}}))
        dex.write(PAGE, page)
        dex.write("wiki/topics/invoices.md", page.replace("renewals", "invoices"))
        dex.commit("two pages")

        def fetch(_unit):
            dex.write(PAGE, page + "\nBeing written.\n")
            return Content(meta={"title": "Pricing"}, body="What a renewal costs. " * 30)

        dex.driver = FakeDriver(fetch_fn=fetch)
        dex.capture("https://example.test/pricing\n")
        dex.run(asked_to_check=True)
        assert dex.subjects(1) == ["health check: page headers and ledger tidied"]
        assert PAGE not in dex.files_in()
        assert "wiki/topics/invoices.md" in dex.files_in()
        assert dex.dirty == f"M {PAGE}"


class TestCrash:
    @staticmethod
    def crashing(dex: World) -> Seams:
        """The seams of a pass whose fetching hits a defect, once the captures are in."""
        seams = dex.seams()

        def now() -> datetime.datetime:
            raise KeyError("a defect")

        return dataclasses.replace(
            seams, context=lambda: dataclasses.replace(seams.context(), now=now)
        )

    def test_it_is_filed_reported_and_what_was_done_is_committed(self, dex):
        dex.capture("https://example.test/pricing\n")
        result = dex.run(self.crashing(dex))
        assert result.exit_code == 1
        assert "- Fetching sources: KeyError: 'a defect'" in result.report
        [created] = dex.gh.of("create")
        title, body = created[created.index("--title") + 1], created[created.index("--body") + 1]
        assert title.startswith("[auto] KeyError in ")
        assert "- command: run\n" in body
        assert "a defect" not in body
        assert "- filed engine issue #7" in result.report
        assert dex.subjects(1) == ["run: take in 1 capture"]
        assert dex.files_in()[f"state/{MEMORY_FILE}"] == "A"
        assert dex.dirty == ""

    def test_the_next_pass_carries_on(self, dex):
        dex.capture("https://example.test/pricing\n")
        dex.run(self.crashing(dex))
        assert kinds(dex.run()) == [JobKind.WRITE_UP]
        assert dex.pushed()

    def test_reporting_turned_off_files_nothing(self, dex):
        dex.write("state/config.json", '{"report_issues": false}\n')
        dex.commit("no reports")
        dex.capture("https://example.test/pricing\n")
        dex.run(self.crashing(dex))
        assert dex.gh.calls == []

    @pytest.mark.parametrize("path", ["state/config.json", "state/enrichment-ledger.jsonl"])
    def test_a_state_file_that_will_not_read_is_named_and_never_filed(self, dex, path):
        dex.write(path, "{torn\n")
        dex.commit("a torn file")
        result = dex.run()
        assert result.exit_code == 1
        [said] = [line for line in result.report.splitlines() if "Fetching sources: " in line]
        assert path.removeprefix("state/") in said
        assert dex.gh.calls == []


class TestHealthCheck:
    @staticmethod
    def last_checked(dex: World, *, by_a_session: int, by_the_pass: int | None = None) -> None:
        """Date the last checks, each so many days ago."""
        day = TODAY - datetime.timedelta(days=by_a_session)
        dex.write("wiki/log.md", f"# Ops log\n\n## [{day}] lint | nothing to repair\n")
        dex.commit("log")
        if by_the_pass is not None:
            memory.write(
                dex.instance.cache_dir,
                memory.Memory(last_mechanical_check=TODAY - datetime.timedelta(days=by_the_pass)),
            )

    @staticmethod
    def ran(dex: World) -> bool:
        return "Checking the instance's health" in dex.said

    @staticmethod
    def add_item(dex: World) -> None:
        """An item written up today, with everything a check asks of it."""
        item = "2026-12-20-renewals-slip-ab12cd"
        dex.write(
            f"corpus/2026/{item}.md",
            f"---\nid: {item}\nsource: inbox\nchannel: inbox\nshared_by: Sarah Collins\n"
            "date: 2026-12-20\nkinds: [text]\nstatus: enriched\nenrichment: []\n---\nSlips.\n",
        )
        dex.write(
            "state/taxonomy.json",
            json.dumps({"topics": {"uncategorized-shares": {"items": [item]}}, "entities": {}}),
        )
        dex.record_seen(item)
        write_map(dex.instance)
        dex.commit("an item")

    @pytest.mark.parametrize(
        ("by_a_session", "by_the_pass", "due"),
        [(6, None, False), (7, None, True), (9, 6, False), (9, 7, True), (6, 9, False)],
    )
    def test_it_runs_seven_days_after_the_later_of_the_last_two(
        self, dex, by_a_session, by_the_pass, due
    ):
        self.last_checked(dex, by_a_session=by_a_session, by_the_pass=by_the_pass)
        dex.run()
        assert self.ran(dex) == due
        if due:
            assert memory.read(dex.instance.cache_dir).memory.last_mechanical_check == TODAY

    def test_clean_with_nothing_new_is_no_job_and_no_log_line(self, dex):
        self.last_checked(dex, by_a_session=8)
        log = (dex.root / "wiki/log.md").read_text()
        result = dex.run()
        assert result.jobs == ()
        assert "- ran the health check: nothing failing, and nothing new to judge" in result.report
        assert (dex.root / "wiki/log.md").read_text() == log

    def test_clean_with_an_item_added_since_is_a_job_with_its_report(self, dex):
        self.last_checked(dex, by_a_session=8)
        self.add_item(dex)
        result = dex.run()
        [job] = result.jobs
        assert job.kind is JobKind.CHECK
        assert "items were added since the last one a session judged (2026-12-14)" in result.report
        assert "## Health check" in result.report

    def test_an_item_the_session_that_checked_wrote_up_is_not_new(self, dex, monkeypatch):
        day = TODAY - datetime.timedelta(days=8)
        monkeypatch.setenv("GIT_COMMITTER_DATE", on(day))
        self.add_item(dex)
        self.last_checked(dex, by_a_session=8)
        assert dex.run().jobs == ()

    def test_a_failure_is_a_job(self, dex):
        self.last_checked(dex, by_a_session=8)
        dex.write("state/taxonomy.json", '{"topics": {}, "entities": {}}\n')
        dex.write(PAGE, "---\ntopic: renewals\n---\n\nSee `2026-12-20-gone-ab12cd`.\n")
        dex.commit("a page citing what is not there")
        result = dex.run()
        [job] = result.jobs
        assert job.kind is JobKind.CHECK
        assert "↳ 1 failure" in result.report
        assert result.exit_code == 0

    def test_asked_for_it_runs_and_is_a_job_whatever_it_finds(self, dex):
        result = dex.run(asked_to_check=True)
        assert kinds(result) == [JobKind.CHECK]
        assert "↳ asked for" in result.report

    def test_the_ledger_is_compacted_in_its_own_commit(self, dex):
        self.last_checked(dex, by_a_session=8)
        dex.capture("https://example.test/pricing\n")
        result = dex.run()
        assert dex.subjects(2) == [
            "health check: page headers and ledger tidied",
            "run: take in 1 capture",
        ]
        assert dex.files_in() == {"state/enrichment-ledger.jsonl": "M"}
        [line] = dex.instance.ledger_path.read_text().splitlines()
        assert json.loads(line)["status"] == Status.DONE
        assert JobKind.WRITE_UP in kinds(result)


class TestDescribingAndReading:
    def test_media_nobody_described_and_a_scan_no_extractor_reads_are_jobs(self, dex):
        dex.capabilities = Capabilities(transcribers=(), extractors=(), ocr_providers=())
        dex.driver = FakeDriver(
            fetch_fn=lambda _unit: NeedsCapability(need=Need.OCR, reason="a scan")
        )
        dex.write(REL, "a photo")
        dex.capture(f"---\nmedia: {REL}\n---\n\nhttps://example.test/scan\n")
        result = dex.run()
        assert kinds(result) == [JobKind.READ, JobKind.DESCRIBE]
        assert result.jobs[0].subject == "https://example.test/scan"
        assert "0 of 1 media file described" in result.report
