"""One instance and all that is outside it, for whole passes over real git.

``dex`` is an instance up to date with its origin, a bare repository beside
it, its health checked yesterday, so a pass over it as it stands finds
nothing. The git-lfs set up in it is a stand-in, which costs a pass nothing:
a test of what git-lfs holds takes ``lfs``, which has the real one.
``phone`` is another clone of the origin: whatever moves it.
"""

import dataclasses
import datetime
import functools
import json
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from dex_engine import new
from dex_engine.gitread import git_output
from dex_engine.instance_map import write_map
from dex_engine.migrations import AppliedMigration
from dex_engine.pipeline.digest import item_digest
from dex_engine.pipeline.placement import place
from dex_engine.pipeline.run import record_pass
from dex_engine.pipeline.types import Config, Instance, Refused
from dex_engine.run import memory
from dex_engine.run.git import Git
from dex_engine.run.jobs import JobKind, Missing
from dex_engine.run.run_pass import PassResult, Seams, run_pass
from dex_engine.sync import run_sync, write_pin
from tests.conftest import FakeDriver
from tests.pipeline.test_issues import FakeGh
from tests.pipeline.test_run import make_ctx
from tests.test_inbox import FakeGithub
from tests.test_sync import commit_for, listing_for, make_channel

if TYPE_CHECKING:
    from dex_engine.capabilities import Capabilities

TEMPLATE = Path(__file__).parents[2] / "instance"
GIT_LFS = shutil.which("git-lfs")
# Enough of git-lfs for a pass to find it set up. It keeps every file in git.
STAND_IN = """#!/bin/sh
case $1 in
version) echo git-lfs/0 ;;
clean) cat ;;
pre-push) cat >/dev/null ;;
*) exit 1 ;;
esac
"""
NOW = datetime.datetime(2026, 12, 22, 5, 41, tzinfo=datetime.UTC)
TODAY = NOW.date()
YESTERDAY = TODAY - datetime.timedelta(days=1)
VERSION = "0.3.0"
PIN = f"v{VERSION}"
QUIET = "Nothing left to do.\n"
# Parks its item at once, so a pass has no write-up to hold the health check up.
WALLED = Refused(evidence="a paywall", permanent=True)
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


def executable(path: Path, script: str) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(script)
    path.chmod(0o755)


class World:
    """The instance, and everything outside it a pass reaches, each part a test may change."""

    def __init__(self, root: Path, own_git: Callable[..., None]) -> None:
        self.instance = Instance(root=root)
        self.root = root
        self.own_git = own_git
        self.now = NOW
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
                today=self.today,
                now=self.clock,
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
                today=self.today,
                now=self.clock,
                gh=self.gh,
                capabilities=self.capabilities,
            ),
            now=self.clock,
            today=self.today,
            engine_version=VERSION,
            gh=self.gh,
            say=self.said.append,
            shipped=self.shipped,
            template=TEMPLATE,
        )

    def today(self) -> datetime.date:
        return self.now.date()

    def clock(self) -> datetime.datetime:
        """The time, a moment later at each look: the ledger orders its lines by it."""
        self.now += datetime.timedelta(seconds=1)
        return self.now

    def inbox_git(self, args: list[str]) -> tuple[int, str]:
        """The inbox's git: the instance's own, but for an origin it takes to be on GitHub."""
        if args[0] == "config":
            return self.github.git(args)
        done = subprocess.run(  # noqa: S603 — engine-built args, no shell
            ["git", "-C", str(self.root), *args],  # noqa: S607 — PATH resolution is the dependency contract
            check=False,
            capture_output=True,
        )
        return done.returncode, done.stdout.decode("utf-8", "replace")

    def install_git_lfs(self) -> None:
        """Put git-lfs on the machine, which sets it up in no clone."""
        if GIT_LFS is None:
            pytest.skip("git-lfs is not installed")
        self.uninstall_git_lfs()
        self.git_lfs.symlink_to(GIT_LFS)
        self.own_git(self.root, "config", "--local", "--remove-section", "filter.lfs")
        self.pre_push.unlink()
        # git-lfs copies its files straight to an origin on disk, where it is one by its URL.
        origin = self.root.parent / "origin.git"
        self.own_git(self.root, "remote", "set-url", "origin", origin.as_uri())

    def set_up_git_lfs(self) -> None:
        """Put git-lfs on the machine and set it up in the clone, as ``dex-new`` leaves one."""
        self.install_git_lfs()
        self.own_git(self.root, "lfs", "install", "--local")

    def uninstall_git_lfs(self) -> None:
        self.git_lfs.unlink()

    def stand_in_for_git_lfs(self) -> None:
        """Leave the clone as if git-lfs were on the machine and set up in it."""
        executable(self.git_lfs, STAND_IN)
        for key, value in (("clean", "git-lfs clean -- %f"), ("required", "true")):
            self.own_git(self.root, "config", "--local", f"filter.lfs.{key}", value)
        executable(self.pre_push, '#!/bin/sh\ngit lfs pre-push "$@"\n')

    @property
    def git_lfs(self) -> Path:
        return self.root.parent / "bin/git-lfs"

    @property
    def pre_push(self) -> Path:
        return self.root / ".git/hooks/pre-push"

    def stored(self, path: str, commit: str = "HEAD") -> str:
        """What ``commit`` holds at ``path``, which for a pointer is its first line."""
        return self.git("cat-file", "blob", f"{commit}:{path}").partition("\n")[0]

    def run(self, seams: Seams | None = None, **how) -> PassResult:
        result = run_pass(self.instance, seams or self.seams(), **how)
        assert result is not None
        return result

    def done(self, seams: Seams | None = None) -> PassResult:
        """The pass of a session that has worked its list."""
        return self.run(seams, back=True)

    def next_day(self, days: int = 1) -> None:
        """Move to a later day, on which nothing past ``NOW`` is to be fetched or marked.

        The ledger reads the machine's own clock, and passes over a line
        dated after it.
        """
        self.now += datetime.timedelta(days=days)

    # -- what a test looks at ------------------------------------------------

    def git(self, *args: str) -> str:
        printed = git_output(self.root, args)
        assert printed is not None, f"git {args} did not answer"
        return printed.strip()

    @property
    def kept(self) -> memory.Memory:
        return memory.read(self.instance.cache_dir).memory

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

    def capture_unpushed(self, text: str) -> None:
        self.write("inbox/20261222-050000.md", text)
        self.commit("capture", push=False)

    def capture_beside_it(self, text: str) -> str:
        """Have a capture arrive on the origin alone, with this tree left as it is."""
        path, elsewhere = "inbox/20261222-060000.md", self.root.parent / "elsewhere"
        self.own_git(self.root.parent, "clone", "-q", "origin.git", elsewhere.name)
        (elsewhere / "inbox").mkdir(exist_ok=True)
        (elsewhere / path).write_text(text)
        self.own_git(elsewhere, "add", "-A")
        self.own_git(elsewhere, "commit", "-q", "-m", "capture")
        self.own_git(elsewhere, "push", "-q")
        return path

    def write_up(self, item: str, *, without: Missing | None = None) -> None:
        """Leave ``item`` as a session does that wrote it up, all but one step of it."""
        steps = {
            Missing.HARVEST: self._harvest,
            Missing.DIGEST: self._digest,
            Missing.PLACE: self._place,
            Missing.WIKI: self._cite,
        }
        for step, take in steps.items():
            if step is not without:
                take(item)

    def _harvest(self, item: str) -> None:
        record_pass(self.seams().context(), item, "harvest")

    def _digest(self, item: str) -> None:
        payload = self.instance.cache_dir / "digest.json"
        payload.write_text(
            json.dumps({"id": item, "signal": "high", "topics": ["renewals"], "facts": ["Slips."]})
        )
        item_digest(payload, ctx=self.seams().context())

    def _place(self, item: str) -> None:
        topic = "uncategorized-shares"
        payload = self.instance.cache_dir / "placement.json"
        payload.write_text(
            json.dumps(
                {
                    "topics": [{"name": topic, "description": "Filed under no topic yet."}],
                    "place": [{"id": item, "topics": [topic]}],
                }
            )
        )
        place(payload, instance=self.instance)

    def _cite(self, item: str) -> None:
        record_pass(self.seams().context(), item, "wiki")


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
    world.stand_in_for_git_lfs()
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
def lfs(dex: World) -> World:
    """The instance on a machine with the real git-lfs, set up in the clone."""
    dex.set_up_git_lfs()
    return dex


@pytest.fixture
def phone(tmp_path: Path, dex: World, own_git: Callable[..., None]) -> Phone:
    own_git(tmp_path, "clone", "-q", "origin.git", "phone")
    return Phone(dex.root.parent / "phone", own_git)


def kinds(result: PassResult) -> list[JobKind]:
    return [job.kind for job in result.jobs]
